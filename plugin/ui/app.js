/* Tiny Inbox 独立网页端。界面在 core.js，这里只做三件事：
   带口令向本机消息内核发请求、记住外观和「新会话开在哪里」、订阅实时推送。
   用 `agent_inbox.py open-ui` 打开，地址里的口令读到后放进 sessionStorage 并从地址栏抹掉。 */
(() => {
  'use strict';

  const qs = new URLSearchParams(window.location.search);
  const TOKEN = qs.get('token') || sessionStorage.getItem('tiny_inbox_token') || '';
  if (qs.get('token')) {
    sessionStorage.setItem('tiny_inbox_token', TOKEN);
    qs.delete('token');
    const rest = qs.toString();
    window.history.replaceState({}, '', window.location.pathname + (rest ? `?${rest}` : ''));
  }
  const root = document.getElementById('app');
  if (!TOKEN) {
    root.innerHTML = '<div class="gate"><p>这个页面需要带口令打开。<br>在终端里运行 <code>python3 core/agent_inbox.py open-ui</code>。</p></div>';
    return;
  }

  async function http(method, path, query, body) {
    const url = new URL(path, window.location.origin);
    Object.entries(query || {}).forEach(([k, v]) => { if (v !== '' && v != null) url.searchParams.set(k, v); });
    try {
      const res = await fetch(url, {
        method,
        headers: { 'X-Inbox-Token': TOKEN, ...(body ? { 'Content-Type': 'application/json' } : {}) },
        body: body ? JSON.stringify(body) : undefined,
      });
      const data = await res.json().catch(() => null);
      if (data) return data;
      return { ok: false, error: res.status === 401 ? '口令失效了，重新运行 open-ui 打开' : `消息内核返回了 ${res.status}` };
    } catch (err) {
      return { ok: false, offline: true, error: '连不上消息内核，确认 agent-inbox 后台在运行' };
    }
  }
  const enc = encodeURIComponent;
  // 动作名和插件 Sidecar 的 handleRpc 保持一致，core.js 两边通用
  const ROUTES = {
    health: () => ['GET', '/api/health'],
    threads: (p) => ['GET', '/api/threads', { q: p.q }],
    thread: (p) => ['GET', '/api/thread', { id: p.id, limit: p.limit, before: p.before, around: p.around }],
    today: (p) => ['GET', '/api/today', { period: p.period || 'today' }],
    thread_ack: (p) => ['POST', '/api/threads/ack', null, p],
    thread_archive: (p) => ['POST', '/api/threads/archive', null, p],
    todo_done: (p) => ['POST', '/api/todos/done', null, p],
    triage: (p) => ['POST', '/api/messages/triage', null, p],
    action_add: (p) => ['POST', '/api/actions', null, p],
    todo: (p) => ['POST', '/api/messages/todo', null, p],
    reply: (p) => ['POST', '/api/messages/reply', null, p],
    sync: () => ['POST', '/api/sync', null, {}],
    avatars: (p) => ['POST', '/api/avatars/batch', null, p],
    media_ensure: (p) => ['POST', '/api/media/ensure', null, p],
    media_b64: (p) => ['GET', `/api/media/lark-b64/${enc(p.message_id)}/${enc(p.file_key)}`, { channel: p.channel }],
    shortcuts: () => ['GET', '/api/shortcuts'],
    save_shortcuts: (p) => ['POST', '/api/shortcuts', null, p],
    feedback_list: (p) => ['GET', '/api/feedback', { status: p.status || 'open' }],
    feedback_add: (p) => ['POST', '/api/feedback', null, p],
    feedback_resolve: (p) => ['POST', '/api/feedback/resolve', null, p],
    watcher_config: () => ['GET', '/api/watcher/config'],
    save_watcher_config: (p) => ['POST', '/api/watcher/config', null, p],
    save_mail_account: (p) => ['POST', '/api/mail-accounts', null, p],
    test_mail_account: (p) => ['POST', '/api/mail-accounts/test', null, p],
    delete_mail_account: (p) => ['DELETE', `/api/mail-accounts/${enc(p.id)}`],
  };
  const api = (action, payload = {}) => (ROUTES[action] ? http(...ROUTES[action](payload)) : Promise.resolve({ ok: false, error: `未知操作：${action}` }));

  const load = (key, fallback) => { try { return JSON.parse(localStorage.getItem(key)) || fallback; } catch (err) { return fallback; } };
  const skin = { look: 'harness', pal: 'cloud', theme: window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light', ...load('tiny_inbox_skin', {}) };
  // 地址里带 ?look=mochi&pal=peach&theme=dark 可以直接指定皮肤（截图、演示时用）
  ['look', 'pal', 'theme'].forEach((k) => { if (qs.get(k)) skin[k] = qs.get(k); });
  function paintPage(s) {
    const h = document.documentElement;
    h.dataset.look = s.look; h.dataset.pal = s.pal; h.dataset.theme = s.theme;
  }
  paintPage(skin);

  const TARGETS = [{ id: 'claude', label: 'Claude Code' }, { id: 'codex', label: 'Codex' }, { id: 'agy', label: 'Antigravity' }, { id: 'copy', label: '只复制提示词' }];
  let target = localStorage.getItem('tiny_inbox_harness') || 'claude';
  if (!TARGETS.some((t) => t.id === target)) target = 'claude';

  async function startSession({ prompt }) {
    if (target === 'copy') {
      try { await navigator.clipboard.writeText(prompt); return { ok: true, message: '提示词已复制' }; }
      catch (err) { return { ok: false, error: '复制失败，浏览器没给剪贴板权限' }; }
    }
    const res = await http('POST', '/api/launch-harness', null, { target, prompt });
    const name = TARGETS.find((t) => t.id === target).label;
    return res.ok ? { ok: true, message: `已在终端里打开 ${name}` } : res;
  }

  const baseTitle = document.title;
  const inbox = window.TinyInboxCore.mount(root, {
    api,
    mode: 'page',
    skin,
    startSession,
    mediaUrl: (mid, key, channel) => `/api/media/lark/${enc(mid)}/${enc(key)}?channel=${enc(channel || '')}&token=${enc(TOKEN)}`,
    targets: TARGETS,
    getTarget: () => target,
    setTarget: (id) => { target = id; localStorage.setItem('tiny_inbox_harness', id); },
    onSkin: (s) => { localStorage.setItem('tiny_inbox_skin', JSON.stringify(s)); paintPage(s); },
    onCounts: (c) => { const n = Number(c.unread || 0); document.title = n ? `(${n}) ${baseTitle}` : baseTitle; },
  });

  function listen() {
    const es = new EventSource(`/api/events?token=${enc(TOKEN)}`);
    const onEvent = (e) => {
      let counts = null;
      try { counts = (JSON.parse(e.data) || {}).counts || null; } catch (err) { counts = null; }
      if (counts) inbox.onCounts(counts); else inbox.refresh();
    };
    ['ready', 'update', 'inbox'].forEach((name) => es.addEventListener(name, onEvent));
    es.onmessage = onEvent;
  }
  listen();
  window.addEventListener('focus', () => inbox.refresh());
  window.__tinyInboxPage = inbox;
})();
