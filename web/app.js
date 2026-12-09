'use strict';

const select = (query) => document.querySelector(query);
const screen = select('#screen');
const statusLabel = select('#status');
const waiting = select('#waiting');
const catalog = select('#catalog');
const fileInput = select('#apk');
const textInput = select('#text');
const controlMessage = select('#control-message');
const appMessage = select('#app-message');
const keys = Array.from(document.querySelectorAll('[data-key]'));
const icons = { store: '↓', notes: '≡', calculator: '＋' };
let deployment;
let ready = false;
let apps = [];
let appBusy = false;
let frameNumber = '';
let frameUrl = '';
let pointerStart;

async function api(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', ...options });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw new Error(detail.error || 'Не удалось подключиться к телефону.');
  }
  return response;
}

function post(path, value, mime = 'application/json') {
  return api(path, {
    method: 'POST',
    headers: { 'X-Android-Request': '1', 'Content-Type': mime },
    body: mime === 'application/json' ? JSON.stringify(value) : value,
  });
}

function message(target, text = '', failed = false) {
  target.textContent = text;
  target.dataset.error = String(failed);
  target.hidden = !text;
}

function renderCatalog() {
  catalog.replaceChildren(...apps.map((app) => {
    const row = document.createElement('li');
    row.dataset.package = app.id;
    const icon = document.createElement('span');
    icon.className = 'app-icon';
    icon.dataset.icon = app.icon;
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = icons[app.icon] || '↓';
    const description = document.createElement('div');
    const name = document.createElement('span');
    name.className = 'app-name';
    name.textContent = app.name;
    const caption = document.createElement('small');
    caption.textContent = app.description;
    description.append(name, caption);
    const button = document.createElement('button');
    button.className = app.installed ? 'button' : 'button primary';
    button.type = 'button';
    button.disabled = !ready || appBusy;
    button.textContent = app.installed ? 'Открыть' : 'Установить';
    button.setAttribute('aria-label', `${button.textContent} ${app.name}`);
    button.addEventListener('click', () => appAction(app));
    row.append(icon, description, button);
    return row;
  }));
  fileInput.disabled = !ready || appBusy;
  select('#file-button').setAttribute('aria-disabled', String(fileInput.disabled));
}

async function refreshApps() {
  apps = await (await api('/api/apps')).json();
  renderCatalog();
}

function setReady(isReady, label, state) {
  const changed = ready !== isReady;
  ready = isReady;
  if (statusLabel.textContent !== label) statusLabel.textContent = label;
  statusLabel.dataset.state = state;
  if (!changed) return;
  for (const key of keys) key.disabled = !ready;
  textInput.disabled = !ready;
  select('#send').disabled = !ready;
  if (!ready) {
    screen.hidden = true;
    waiting.hidden = false;
    frameNumber = '';
  }
  renderCatalog();
}

async function checkStatus() {
  try {
    const state = await (await api('/api/status')).json();
    const previous = ready;
    if (deployment !== state.deployment) {
      deployment = state.deployment;
      frameNumber = '';
    }
    select('#storage').hidden = !state.persistent;
    const dimensions = select('#resolution');
    dimensions.hidden = !state.width;
    if (state.width) dimensions.textContent = `${state.width} × ${state.height}`;
    const blocked = Boolean(state.resourceProblems?.length);
    const notice = select('#resource-notice');
    notice.hidden = !blocked;
    select('#workspace').hidden = blocked;
    if (blocked) {
      select('#resource-problems').replaceChildren(...state.resourceProblems.map((problem) => {
        const line = document.createElement('li');
        line.textContent = problem;
        return line;
      }));
      const minutes = Math.max(1, Math.ceil(state.resourceSeconds / 60));
      select('#resource-footer').textContent = `Resources are checked again every 15 seconds. The deployment stops in about ${minutes} min if they are still insufficient. After adjusting resources, redeploy from Railway if the service has stopped.`;
    }
    const caption = state.ready ? 'Android в сети' : blocked ? 'Ожидание ресурсов' : 'Загрузка Android';
    setReady(state.ready, caption, state.ready ? 'ready' : blocked ? 'blocked' : 'boot');
    if (previous !== ready || !apps.length) await refreshApps().catch(() => {});
  } catch {
    setReady(false, 'Переподключение…', 'offline');
  } finally {
    window.setTimeout(checkStatus, 3500);
  }
}

async function updateScreen() {
  let delay = 250;
  try {
    if (ready && !document.hidden) {
      const response = await api(`/api/screen?wait=1&since=${frameNumber}`);
      delay = 100;
      if (response.status !== 204) {
        const nextFrame = await response.blob();
        const previous = frameUrl;
        const nextNumber = response.headers.get('X-Frame') || '';
        frameUrl = URL.createObjectURL(nextFrame);
        screen.src = frameUrl;
        try { await screen.decode(); frameNumber = nextNumber; } catch { frameNumber = ''; }
        screen.hidden = false;
        waiting.hidden = true;
        if (previous) URL.revokeObjectURL(previous);
      }
    }
  } catch {
    // The status check handles connection failures during deployments.
  } finally {
    window.setTimeout(updateScreen, delay);
  }
}

async function input(action) {
  if (!ready) return false;
  try {
    await post('/api/input', action);
    frameNumber = '';
    message(controlMessage);
    return true;
  } catch (issue) {
    message(controlMessage, issue.message, true);
    return false;
  }
}

function screenPosition(event) {
  const bounds = screen.getBoundingClientRect();
  const clamp = (n) => Math.max(0, Math.min(1, n));
  return { x: clamp((event.clientX - bounds.left) / bounds.width), y: clamp((event.clientY - bounds.top) / bounds.height) };
}

screen.addEventListener('pointerdown', (event) => {
  if (!event.isPrimary || event.button !== 0 || !ready) return;
  event.preventDefault();
  try { screen.setPointerCapture(event.pointerId); } catch {}
  pointerStart = screenPosition(event);
});
screen.addEventListener('pointerup', (event) => {
  if (!event.isPrimary || !pointerStart) return;
  const end = screenPosition(event);
  const start = pointerStart;
  pointerStart = undefined;
  if (Math.hypot(end.x - start.x, end.y - start.y) > 0.035) {
    input({ action: 'swipe', ...start, toX: end.x, toY: end.y });
  } else {
    input({ action: 'tap', ...end });
  }
});
screen.addEventListener('pointercancel', () => { pointerStart = undefined; });
for (const key of keys) key.addEventListener('click', () => input({ action: 'key', key: key.dataset.key }));
select('#typing').addEventListener('submit', async (event) => {
  event.preventDefault();
  const text = textInput.value;
  if (text && await input({ action: 'text', text }) && textInput.value === text) textInput.value = '';
});

async function appAction(app) {
  if (appBusy) return;
  const path = `/api/apps/${encodeURIComponent(app.id)}`;
  if (app.installed) {
    try {
      await post(`${path}/open`);
      message(appMessage);
    } catch (issue) {
      message(appMessage, issue.message, true);
    }
    return;
  }
  await install(`${path}/install`, app.name);
}

async function install(path, name, file) {
  appBusy = true;
  renderCatalog();
  message(appMessage, file ? `Установка ${name}…` : `Загрузка ${name}…`);
  try {
    await post(path, file, file ? 'application/vnd.android.package-archive' : 'application/json');
    await refreshApps();
    message(appMessage, `${name} установлен.`);
  } catch (issue) {
    message(appMessage, issue.message, true);
  } finally {
    appBusy = false;
    renderCatalog();
  }
}

fileInput.addEventListener('change', async () => {
  const [file] = fileInput.files;
  if (!file || appBusy) return;
  if (file.size > 100 * 1024 * 1024 || !file.name.toLowerCase().endsWith('.apk')) {
    message(appMessage, 'Выберите APK до 100 МБ.', true);
  } else {
    await install('/api/apps/import', file.name, file);
  }
  fileInput.value = '';
});

checkStatus();
updateScreen();

const expand = select('#expand');
expand.addEventListener('click', () => { const active = document.body.classList.toggle('expanded'); expand.textContent = active ? 'Свернуть' : 'На весь экран'; });
window.addEventListener('pageshow', () => { frameNumber = ''; });
document.addEventListener('visibilitychange', () => { if (!document.hidden) frameNumber = ''; });
