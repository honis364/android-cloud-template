import asyncio
import fcntl
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import shlex
import struct
import tempfile
import time

from PIL import Image

from resources import GRACE_SECONDS, preflight


APP = Path(__file__).parent
ADB_ENDPOINT = "127.0.0.1:15555"
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
DISPLAY_MODES = {"performance": (480, 854, 213), "sharp": (720, 1280, 320)}
VIEWER_TIMEOUT = 4
LOG = logging.getLogger("android")


class PhoneError(Exception):
    pass


async def command(*args, timeout=30, env=None):
    proc = await asyncio.create_subprocess_exec(
        *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        detail = (err or out).decode(errors="replace").strip()
        raise PhoneError(detail[-400:] or f"Exit code {proc.returncode}")
    return out


def encode_screenshot(raw):
    if len(raw) < 16:
        raise ValueError('Missing Android screenshot header')
    width, height, pixel_format, _dataspace = struct.unpack_from('<IIII', raw)
    modes = {1: 'RGBX', 2: 'RGBX', 3: 'RGB', 5: 'BGRX'}
    mode = modes.get(pixel_format)
    if not (1 <= width <= 4096 and 1 <= height <= 4096 and mode):
        raise ValueError('Unsupported Android screenshot format')
    if len(raw) != 16 + width * height * len(mode):
        raise ValueError('Incomplete Android screenshot')
    with Image.frombytes('RGB', (width, height), raw[16:], 'raw', mode) as frame:
        frame.thumbnail((854, 854), Image.Resampling.BILINEAR)
        output = BytesIO()
        frame.save(output, 'JPEG', quality=78)
    return output.getvalue(), width, height


class Phone:
    def __init__(self):
        mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
        self.storage = Path(os.environ.get("ANDROID_STORAGE", mount or "/storage"))
        self.disk = self.storage / "userdata.ext4"
        self.key = self.storage / ".android" / "adbkey"
        self.adb_env = {"PATH": os.defpath, "HOME": str(self.storage), "ADB_MDNS_AUTO_CONNECT": "0"}
        self.qemu = None
        self.lock_file = None
        self.tasks = []
        self.ready = asyncio.Event()
        self.stopping = asyncio.Event()
        self.requested_frame = 0.0
        self.capture_wakeup = asyncio.Event()
        self.interactive_until = 0.0
        self.frame = b""
        self.frame_number = 0
        self.width = self.height = 0
        self.actions = asyncio.Lock()
        self.installations = asyncio.Lock()
        self.run_dir = None
        self.resource_problems = []
        self.resource_deadline = None
        self.frame_changed = asyncio.Condition()
        self.frame_type = 'image/jpeg'
        self.capture_ms = 0
        self.capture_mode = 'raw-jpeg'
        self.fast_input = False

    async def adb(self, *args, timeout=30, global_command=False):
        target = () if global_command else ("-s", ADB_ENDPOINT)
        return await command("adb", *target, *args, timeout=timeout, env=self.adb_env)

    async def shell(self, *args, timeout=25):
        return await self.adb("shell", shlex.join(map(str, args)), timeout=timeout)

    async def wait_for_resources(self, stopping, grace=GRACE_SECONDS):
        previous = None
        while not stopping.is_set():
            problems, ram, cpus, disk_mib, limit = preflight(self.storage, self.disk)
            self.resource_problems = problems
            if not problems:
                self.resource_deadline = None
                LOG.info('Resource check passed: service memory=%s guest RAM=%s MiB guest CPUs=%s', limit, ram, cpus)
                return ram, cpus, disk_mib
            if self.resource_deadline is None:
                self.resource_deadline = time.monotonic() + grace
            if problems != previous:
                LOG.warning('Waiting for resources: %s', ' '.join(problems))
                previous = problems
            remaining = self.resource_deadline - time.monotonic()
            if remaining <= 0:
                LOG.warning('Stopping after the resource grace period. Adjust resources and redeploy.')
                return None
            try:
                await asyncio.wait_for(stopping.wait(), min(remaining, 15))
            except TimeoutError:
                continue
        return None

    async def input(self, *args):
        if self.fast_input:
            try:
                return await self.shell('cmd', 'input', *args, timeout=14)
            except PhoneError as error:
                if 'find service' not in str(error) and 'Unknown command' not in str(error):
                    raise
                self.fast_input = False
        return await self.shell('input', *args, timeout=14)

    async def prepare(self, disk_mib):
        self.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock_file = (self.storage / ".phone.lock").open("a")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("This volume is already in use by another phone process") from exc
        if not self.disk.exists():
            temporary = self.disk.with_suffix(".initializing")
            await command("/usr/sbin/mke2fs", "-q", "-t", "ext4", "-L", "android-data", "-F", str(temporary), f"{disk_mib}M", timeout=60)
            with temporary.open("rb") as handle:
                os.fsync(handle.fileno())
            temporary.replace(self.disk)
            fd = os.open(self.storage, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            LOG.info("Initialized the phone disk on its persistent volume")
        else:
            LOG.info("Reusing the phone disk from its persistent volume")
        self.key.parent.mkdir(mode=0o700, exist_ok=True)
        if not self.key.exists() or not self.key.with_suffix(".pub").exists():
            await self.adb("keygen", str(self.key), global_command=True)
        self.key.chmod(0o600)
        self.run_dir = tempfile.TemporaryDirectory(prefix="android-cloud-")
        self.qmp = Path(self.run_dir.name) / "qmp"
        self.system_disk = Path(self.run_dir.name) / "system.ext4"
        self.adb_env["ADB_SERVER_SOCKET"] = f"localfilesystem:{Path(self.run_dir.name) / 'adb.sock'}"
        await command('qemu-img', 'convert', '-q', '-f', 'qcow2', '-O', 'raw', '-S', '4k',
                      str(APP / 'android-base.qcow2'), str(self.system_disk), timeout=120)

    async def start(self, ram, cpus, disk_mib):
        await self.prepare(disk_mib)
        public_key = self.key.with_suffix(".pub").read_text().split()[0]
        display_mode = os.environ.get("ANDROID_DISPLAY_MODE", "performance")
        if display_mode not in DISPLAY_MODES:
            LOG.warning("Use performance or sharp for ANDROID_DISPLAY_MODE. Starting in performance mode.")
            display_mode = "performance"
        width, height, density = DISPLAY_MODES[display_mode]
        accel, cpu = "tcg,thread=multi", "max"
        if os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK):
            try:
                fd = os.open("/dev/kvm", os.O_RDWR)
                try:
                    if fcntl.ioctl(fd, 0xAE00) == 12:
                        vm = fcntl.ioctl(fd, 0xAE01, 0)
                        os.close(vm)
                        accel, cpu = "kvm", "host"
                finally:
                    os.close(fd)
            except OSError as exc:
                LOG.warning("KVM unavailable: %s", exc)
        LOG.info("Android accelerator: %s", accel)
        self.qemu = await asyncio.create_subprocess_exec(
            "qemu-system-x86_64", "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
            "-qmp", f"unix:{self.qmp},server=on,wait=off", "-no-reboot",
            "-machine", "q35", "-accel", accel, "-cpu", cpu, "-smp", str(cpus), "-m", str(ram),
            "-kernel", str(APP / "linux-android"), "-append",
            "root=/dev/vda rw init=/init console=ttyS0 printk.devkmsg=on "
            "ip=10.0.2.15::10.0.2.2:255.255.255.0:redroid:eth0:off "
            "androidboot.hardware=redroid androidboot.selinux=permissive androidboot.redroid_gpu_mode=guest "
            f"androidboot.redroid_width={width} androidboot.redroid_height={height} androidboot.redroid_dpi={density} "
            f"railway.adbkey={public_key}",
            "-drive", f"file={self.system_disk},format=raw,if=virtio,index=0,cache=writeback",
            "-drive", f"file={self.disk},format=raw,if=virtio,index=1,cache=writeback",
            "-device", "virtio-rng-pci",
            "-netdev", "user,id=phone,ipv6=off", "-device", "virtio-net-pci,netdev=phone",
            "-chardev", f"socket,id=control,host=127.0.0.1,port={ADB_ENDPOINT.split(':')[1]},server=on,wait=off,nodelay=on",
            "-device", "virtio-serial-pci,id=serial", "-device", "virtserialport,bus=serial.0,nr=1,chardev=control,name=railway.android.adb",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={"PATH": os.defpath},
        )
        self.tasks = [asyncio.create_task(task()) for task in (self.watch_guest, self.wait_for_android, self.capture_frames)]
        LOG.info("QEMU started with the %s display (%s × %s)", display_mode, width, height)

    async def watch_guest(self):
        async for line in self.qemu.stdout:
            message = line.decode(errors="replace").strip()
            if any(signal in message for signal in (
                "Railway Android", "Kernel panic", "qemu-system-x86_64:", "service 'railway_bridge'",
            )):
                LOG.info("%s", message[:300])

    async def wait_for_android(self):
        start = time.monotonic()
        last_report = 0
        failed_checks = 0
        while self.qemu.returncode is None:
            try:
                state = (await self.adb("get-state", timeout=4)).strip()
                if state != b"device":
                    raise PhoneError(state.decode(errors="replace"))
                failed_checks = 0
                if not self.ready.is_set() and (await self.shell("getprop", "sys.boot_completed", timeout=8)).strip() == b"1":
                    for args in (
                        ('settings', 'put', 'global', 'window_animation_scale', '0'),
                        ('settings', 'put', 'global', 'transition_animation_scale', '0'),
                        ('settings', 'put', 'global', 'animator_duration_scale', '0'),
                        ('svc', 'power', 'stayon', 'true'), ('cmd', 'input', 'keyevent', 'KEYCODE_WAKEUP'),
                        ('wm', 'dismiss-keyguard'),
                    ):
                        try:
                            await self.shell(*args, timeout=7)
                        except (PhoneError, TimeoutError):
                            LOG.warning('Android startup setting did not apply: %s', ' '.join(args[:3]))
                    for args in (
                        ('am', 'start', '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME'),
                        ('cmd', 'package', 'resolve-activity', '--brief', '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME'),
                        ('dumpsys', 'activity', 'activities'),
                    ):
                        try:
                            result = await self.shell(*args, timeout=20)
                            lines = result.decode(errors='replace').splitlines()
                            if args[0] == 'dumpsys':
                                lines = [line for line in lines if 'ResumedActivity' in line or 'topResumedActivity' in line]
                            LOG.info('Android launcher diagnostic: %s: %s', ' '.join(args[:3]), ' '.join(lines)[:600])
                        except (PhoneError, TimeoutError) as exc:
                            LOG.warning('Android launcher diagnostic failed: %s: %s', args[0], str(exc) or 'timeout')
                    self.ready.set()
                    LOG.info("Android ready in %.0fs", time.monotonic() - start)
            except (PhoneError, TimeoutError) as error:
                failed_checks += 1
                if self.ready.is_set():
                    if failed_checks == 1:
                        await asyncio.sleep(2)
                        continue
                    self.ready.clear()
                    async with self.frame_changed:
                        self.frame = b''
                        self.frame_changed.notify_all()
                if "offline" in str(error):
                    try:
                        await self.adb("disconnect", ADB_ENDPOINT, timeout=4, global_command=True)
                    except (PhoneError, TimeoutError):
                        pass
                try:
                    connection = (await self.adb("connect", ADB_ENDPOINT, timeout=8, global_command=True)).decode().strip()
                except (PhoneError, TimeoutError) as attempt:
                    connection = str(attempt) or "timeout"
                if time.monotonic() - last_report >= 30:
                    last_report = time.monotonic()
                    LOG.info("Waiting for Android control: %s (%s)", str(error) or "timeout", connection)
            await asyncio.sleep(8 if self.ready.is_set() else 4)

    async def publish_frame(self, frame, width, height, content_type):
        self.width, self.height = width, height
        if frame != self.frame or time.monotonic() < self.interactive_until:
            async with self.frame_changed:
                self.frame = frame
                self.frame_type = content_type
                self.frame_number += 1
                self.frame_changed.notify_all()

    def refresh_after_action(self):
        self.interactive_until = time.monotonic() + 5.0
        self.capture_wakeup.set()

    async def capture_frames(self):
        failures = 0
        last_change = 0.0
        while not self.stopping.is_set():
            await self.ready.wait()
            self.capture_wakeup.clear()
            now = time.monotonic()
            if now - self.requested_frame > VIEWER_TIMEOUT:
                await self.capture_wakeup.wait()
                continue
            if self.actions.locked():
                await asyncio.sleep(0.06)
                continue
            try:
                if self.capture_mode == 'raw-jpeg':
                    raw = await self.adb('exec-out', 'screencap', timeout=12)
                    frame, width, height = await asyncio.to_thread(encode_screenshot, raw)
                    content_type = 'image/jpeg'
                    failures = 0
                else:
                    frame = await self.adb('exec-out', 'screencap', '-p', timeout=15)
                    if not (frame.startswith(PNG_HEADER) and len(frame) >= 24 and frame[12:16] == b'IHDR'):
                        raise ValueError('Invalid PNG screenshot')
                    width, height = struct.unpack_from('>II', frame, 16)
                    content_type = 'image/png'
                self.capture_ms = round((time.monotonic() - now) * 1000)
                if frame != self.frame:
                    last_change = time.monotonic()
                await self.publish_frame(frame, width, height, content_type)
            except (PhoneError, TimeoutError, ValueError, OSError) as exc:
                if self.capture_mode == 'raw-jpeg':
                    failures += 1
                    if failures >= 3:
                        self.capture_mode = 'png'
                        LOG.warning('Raw screen capture is unavailable (%s). Using PNG frames.', str(exc) or 'timeout')
            interval = 0.125 if now < self.interactive_until or now - last_change < 1.5 else 0.75
            try:
                await asyncio.wait_for(self.capture_wakeup.wait(), max(0.02, interval - (time.monotonic() - now)))
            except TimeoutError:
                pass

    async def screen(self, previous, wait):
        now = time.monotonic()
        if now - self.requested_frame > VIEWER_TIMEOUT:
            self.capture_wakeup.set()
        self.requested_frame = now
        async with self.frame_changed:
            if wait and self.ready.is_set():
                try:
                    await asyncio.wait_for(self.frame_changed.wait_for(
                        lambda: self.frame and self.frame_number != previous or not self.ready.is_set()
                    ), timeout=2)
                except TimeoutError:
                    pass
            if not self.frame or self.frame_number == previous:
                return None
            return self.frame, self.frame_type, self.frame_number

    async def qmp_quit(self):
        reader, writer = await asyncio.open_unix_connection(self.qmp)
        try:
            await reader.readline()
            for name in ("qmp_capabilities", "quit"):
                writer.write(json.dumps({"execute": name}).encode() + b"\r\n")
                await writer.drain()
                while data := await reader.readline():
                    if "return" in json.loads(data):
                        break
        finally:
            writer.close()
            await writer.wait_closed()

    async def stop(self):
        self.stopping.set()
        for task in self.tasks[1:]:
            task.cancel()
        await asyncio.gather(*self.tasks[1:], return_exceptions=True)
        if self.qemu and self.qemu.returncode is None:
            try:
                if self.ready.is_set():
                    await self.shell("sync", timeout=6)
            except (PhoneError, TimeoutError):
                LOG.warning("Android sync did not finish before shutdown")
            try:
                await asyncio.wait_for(self.qmp_quit(), 5)
            except (OSError, TimeoutError):
                self.qemu.terminate()
            try:
                await asyncio.wait_for(self.qemu.wait(), 10)
            except TimeoutError:
                self.qemu.kill()
                await self.qemu.wait()
        if self.tasks:
            await asyncio.gather(self.tasks[0], return_exceptions=True)
        if self.run_dir:
            self.run_dir.cleanup()
        if self.lock_file:
            self.lock_file.close()
