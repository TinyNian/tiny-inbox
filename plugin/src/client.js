/* Tiny Inbox 插件前端：注入 Antigravity 主窗口的那一部分。
   界面本身在 ui/core.js（和独立网页端共用），由 cdp.cjs 拼在这个文件前面一起注入。
   这里只管宿主里的事：左侧导航里的入口和未读红点、放弹窗的 Shadow DOM、
   和 Sidecar 之间的请求通道、跟随当前皮肤（Harness OS 用档案，Tiny Mochi 用麻薯）。 */
(function () {
  'use strict';

  const boot = window.__TINY_INBOX_BOOT__ || {};
  const BINDING = boot.binding || '__tinyInboxRpc';
  const CODE_HASH = boot.codeHash || 'v5';

  if (window.__tinyInbox && window.__tinyInbox.codeHash === CODE_HASH) {
    if (boot.initialCounts && typeof window.__tinyInbox.onCounts === 'function') {
      window.__tinyInbox.onCounts(boot.initialCounts);
    }
    return;
  }
  if (window.__tinyInbox && typeof window.__tinyInbox.stop === 'function') {
    try { window.__tinyInbox.stop(); } catch {}
  }

  const NAV_STYLE_ID = 'tiny-inbox-nav-style';
  const NAV_TEST_ID = 'sidebar-nav-item-tiny-inbox';
  const HOST_ID = 'tiny-inbox-popover-host';
  const LOOK_KEY = 'tiny-inbox-look';
  const NAV_ICON = '<svg class="tiny-inbox-nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>';

  let disposed = false;
  let reqSeq = 1;
  let counts = boot.initialCounts || {};
  let navBtn = null;
  let navBadge = null;
  let host = null;
  let inbox = null;
  let scanTimer = null;
  let navObserver = null;
  let skinObserver = null;
  const pendingRpc = new Map();

  /* ───────── 和 Sidecar 的请求通道 ───────── */
  function rpc(action, payload = {}) {
    return new Promise((resolve) => {
      const fn = window[BINDING];
      if (typeof fn !== 'function') {
        resolve({ ok: false, offline: true, error: '插件后台还没准备好，稍等几秒再试' });
        return;
      }
      const id = `r${reqSeq++}_${Date.now().toString(36)}`;
      const timer = setTimeout(() => {
        pendingRpc.delete(id);
        resolve({ ok: false, error: '请求超时' });
      }, 35000);
      pendingRpc.set(id, { resolve, timer });
      try {
        fn(JSON.stringify({ id, action, payload }));
      } catch (err) {
        clearTimeout(timer);
        pendingRpc.delete(id);
        resolve({ ok: false, error: String(err?.message || err) });
      }
    });
  }
  function resolveRpc(id, result) {
    const entry = pendingRpc.get(id);
    if (!entry) return;
    pendingRpc.delete(id);
    clearTimeout(entry.timer);
    entry.resolve(result || { ok: false, error: '空响应' });
  }

  /* ───────── 跟随宿主皮肤 ───────── */
  function isHostDark() {
    const html = document.documentElement;
    if (html.classList.contains('dark') || html.getAttribute('data-theme') === 'dark') return true;
    if (html.classList.contains('light') || html.getAttribute('data-theme') === 'light') return false;
    try {
      const fm = getComputedStyle(document.body).color.match(/[\d.]+/g);
      if (fm && fm.length >= 3) return 0.2126 * Number(fm[0]) + 0.7152 * Number(fm[1]) + 0.0722 * Number(fm[2]) > 145;
    } catch {}
    return window.matchMedia?.('(prefers-color-scheme: dark)')?.matches || false;
  }
  // Tiny Mochi 开着时 body 上有 data-mochi 和配色名；Harness OS 开着时有 data-hos。
  // 两个都没开就用上次在「邮箱与工作流」里选的外观。
  function hostSkin() {
    const b = document.body;
    const mode = (name) => { const v = b.getAttribute(name); return v === 'dark' || v === 'light' ? v : (isHostDark() ? 'dark' : 'light'); };
    if (b.hasAttribute('data-mochi')) return { look: 'mochi', pal: b.getAttribute('data-mochi-variant') || 'peach', theme: mode('data-mochi-theme'), fromHost: true };
    if (b.hasAttribute('data-hos')) return { look: 'harness', pal: 'cloud', theme: mode('data-hos-theme'), fromHost: true };
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(LOOK_KEY) || '{}') || {}; } catch {}
    return { look: saved.look === 'mochi' ? 'mochi' : 'harness', pal: saved.pal || 'cloud', theme: isHostDark() ? 'dark' : 'light', fromHost: false };
  }
  function syncSkin() {
    if (inbox) inbox.setSkin(hostSkin());
  }

  /* ───────── 左侧导航里的入口和未读红点 ───────── */
  function ensureNavStyle() {
    if (document.getElementById(NAV_STYLE_ID)) return;
    const parent = document.head || document.documentElement;
    if (!parent) return;
    const style = document.createElement('style');
    style.id = NAV_STYLE_ID;
    style.textContent = [
      '.tiny-inbox-nav-item{display:flex;align-items:center;gap:6px;width:100%;height:32px;padding:6px 8px;border:0;border-radius:7px;background:transparent;color:var(--secondary-foreground,inherit);font:inherit;font-size:14px;font-weight:400;line-height:20px;text-align:left;cursor:pointer;transition:background-color .12s ease,color .12s ease;}',
      '.tiny-inbox-nav-item:hover{background:var(--sidebar-muted,rgba(128,128,128,.12));color:var(--foreground,inherit);}',
      '.tiny-inbox-nav-item[data-active="true"]{background:var(--sidebar-muted,rgba(128,128,128,.18));color:var(--foreground,inherit);font-weight:500;}',
      '.tiny-inbox-nav-icon{width:16px;height:16px;flex:none;opacity:.85;}',
      '.tiny-inbox-nav-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}',
      '.tiny-inbox-nav-badge{margin-left:auto;min-width:17px;height:17px;padding:0 5px;border-radius:99px;background:#D9463E;color:#fff;font-size:11px;font-weight:600;line-height:17px;text-align:center;font-variant-numeric:tabular-nums;flex:none;}',
      '.tiny-inbox-nav-badge[hidden]{display:none !important;}',
    ].join('');
    parent.appendChild(style);
  }
  function updateNavBadge() {
    if (!navBadge) return;
    const n = Number(counts?.unread || 0);
    navBadge.textContent = n > 99 ? '99+' : String(n);
    navBadge.hidden = n <= 0;
  }
  function mountNavEntry() {
    if (disposed) return;
    ensureNavStyle();
    const customizations = document.querySelector('a[href="/customizations"]') || document.querySelector('[href="/customizations"]');
    const navContainer = customizations?.parentElement || document.querySelector('[data-testid="sidebar-navigation-items"]');
    if (!navContainer) return;

    const existing = document.querySelector(`[data-testid="${NAV_TEST_ID}"]`);
    if (existing && navContainer.contains(existing) && existing === navBtn) { updateNavBadge(); return; }
    if (existing) existing.remove();

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'tiny-inbox-nav-item';
    btn.setAttribute('data-testid', NAV_TEST_ID);
    btn.setAttribute('aria-label', '收件箱');
    btn.innerHTML = `${NAV_ICON}<span class="tiny-inbox-nav-label">收件箱</span><span class="tiny-inbox-nav-badge" hidden></span>`;
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      ensureInbox();
      if (inbox) { syncSkin(); inbox.toggle(); }
    });

    const pulseNav = navContainer.querySelector('[data-testid="sidebar-nav-item-antigravity-pulse"]');
    const anchor = pulseNav || customizations;
    if (anchor && anchor.parentElement === navContainer) anchor.insertAdjacentElement('afterend', btn);
    else navContainer.appendChild(btn);

    navBtn = btn;
    navBadge = btn.querySelector('.tiny-inbox-nav-badge');
    navBtn.setAttribute('data-active', inbox && inbox.isOpen() ? 'true' : 'false');
    updateNavBadge();
  }

  /* ───────── 弹窗 ───────── */
  function navigateConversation(convId) {
    if (!convId) return;
    if (inbox) inbox.close();
    try {
      window.history.pushState({}, '', `/c/${convId}`);
      window.dispatchEvent(new PopStateEvent('popstate'));
    } catch {}
  }
  async function startSession({ title, prompt, uids }) {
    const res = await rpc('start_conversation', { title, prompt, uids: uids || [] });
    if (!res.ok) return res;
    if (res.conversation_id) { navigateConversation(res.conversation_id); return { ok: true }; }
    return { ok: true, message: '已创建新会话' };
  }
  function ensureInbox() {
    if (inbox || disposed) return;
    const core = window.TinyInboxCore;
    if (!core || typeof core.mount !== 'function') return;
    document.getElementById(HOST_ID)?.remove();
    host = document.createElement('div');
    host.id = HOST_ID;
    host.style.cssText = 'position:fixed;inset:0;z-index:2147483000;pointer-events:none;';
    const shadow = host.attachShadow({ mode: 'open' });
    const style = document.createElement('style');
    style.textContent = `${boot.css || ''}\n.pop, .lightbox { pointer-events: auto; }`;
    shadow.appendChild(style);
    document.body.appendChild(host);

    const skin = hostSkin();
    inbox = core.mount(shadow, {
      api: rpc,
      mode: 'popover',
      skin,
      startSession,
      openSession: navigateConversation,
      // 第一次打开时贴着导航入口的右边
      anchor: () => {
        const r = navBtn?.getBoundingClientRect();
        return r ? { x: Math.round(r.right + 14), y: Math.round(Math.max(48, r.top - 96)) } : { x: 300, y: 120 };
      },
      isAnchor: (path) => !!navBtn && path.includes(navBtn),
      onOpenChange: (open) => navBtn?.setAttribute('data-active', open ? 'true' : 'false'),
      onCounts: (c) => { counts = c; updateNavBadge(); },
      // 没开任何一套皮肤时，才在设置里给外观选项
      onSkin: skin.fromHost ? null : (s) => { try { localStorage.setItem(LOOK_KEY, JSON.stringify({ look: s.look, pal: s.pal })); } catch {} },
    });
  }

  function scheduleMount() {
    if (disposed || scanTimer) return;
    scanTimer = setTimeout(() => { scanTimer = null; mountNavEntry(); }, 120);
  }
  let booted = false;
  function bootDom() {
    if (disposed || booted || !document.body) return;
    booted = true;
    navObserver = new MutationObserver(scheduleMount);
    skinObserver = new MutationObserver(syncSkin);
    navObserver.observe(document.body, { childList: true, subtree: true });
    const attributeFilter = ['class', 'data-theme', 'data-mochi', 'data-mochi-variant', 'data-mochi-theme', 'data-hos', 'data-hos-theme'];
    skinObserver.observe(document.body, { attributes: true, attributeFilter });
    skinObserver.observe(document.documentElement, { attributes: true, attributeFilter });
    mountNavEntry();
    rpc('health').then((r) => {
      if (r?.ok && r.counts) { counts = r.counts; updateNavBadge(); }
    });
  }
  if (document.body) {
    bootDom();
  } else {
    document.addEventListener('DOMContentLoaded', bootDom, { once: true });
    window.addEventListener('load', bootDom, { once: true });
  }

  window.__tinyInbox = {
    codeHash: CODE_HASH,
    _resolve: resolveRpc,
    open() { ensureInbox(); if (inbox) { syncSkin(); inbox.open(); } },
    close() { if (inbox) inbox.close(); },
    toggle() { ensureInbox(); if (inbox) { syncSkin(); inbox.toggle(); } },
    onCounts(next) {
      if (!next) return;
      counts = next;
      updateNavBadge();
      if (inbox) inbox.onCounts(next);
    },
    stop() {
      disposed = true;
      document.removeEventListener('DOMContentLoaded', bootDom);
      window.removeEventListener('load', bootDom);
      if (scanTimer) clearTimeout(scanTimer);
      navObserver?.disconnect();
      skinObserver?.disconnect();
      if (inbox) { try { inbox.destroy(); } catch {} inbox = null; }
      navBtn?.remove();
      host?.remove();
      document.getElementById(NAV_STYLE_ID)?.remove();
    },
  };
})();
