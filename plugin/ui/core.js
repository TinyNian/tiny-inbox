/* Tiny Inbox 共享界面。
   插件轻弹窗（src/client.js 注入 Antigravity）和独立网页端（ui/app.js）都调用
   window.TinyInboxCore.mount(root, opts) 画同一套界面，区别只在 opts：
   - api(action, payload)：向消息内核发请求，返回 Promise
   - mode：'popover'（可拖动、可拉伸的弹窗）或 'page'（铺满窗口）
   - skin：{ look: 'harness' | 'mochi', pal, theme }
   - startSession({ title, prompt, uids })：把内容交给一个新的 agent 会话
   - 其余见 mount 开头的默认值 */
(() => {
  'use strict';

  /* ───────── 基础工具 ───────── */
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const ICONS = {
    search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.6-3.6"/>',
    more: '<circle cx="5" cy="12" r="1.2" class="f"/><circle cx="12" cy="12" r="1.2" class="f"/><circle cx="19" cy="12" r="1.2" class="f"/>',
    session: '<path d="M7 17 17 7"/><path d="M8 7h9v9"/>',
    todo: '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.2 2.4 2.4 4.6-5"/>',
    pick: '<rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><path d="m14 16.6 2 2 3.6-4"/>',
    archive: '<rect x="3" y="4" width="18" height="5" rx="1.2"/><path d="M5 9v9a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V9"/><path d="M10 13h4"/>',
    up: '<path d="M12 19V5"/><path d="m6 11 6-6 6 6"/>',
    back: '<path d="m15 18-6-6 6-6"/>',
    down: '<path d="m6 9 6 6 6-6"/>',
    x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
    mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/>',
    bolt: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
    sync: '<path d="M20 11a8 8 0 0 0-14.5-4.5L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.5 4.5L20 16"/><path d="M20 20v-4h-4"/>',
    pencil: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
    dot: '<circle cx="12" cy="12" r="4" class="f"/>',
    check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    plus: '<path d="M12 5v14"/><path d="M5 12h14"/>',
    look: '<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 0 0 18z" class="f"/>',
  };
  const icon = (name) => `<svg class="ic" viewBox="0 0 24 24" aria-hidden="true">${(ICONS[name] || '').replace(/class="f"/g, 'fill="currentColor" stroke="none"')}</svg>`;
  const PLAY = '<svg class="ic fill" viewBox="0 0 24 24" aria-hidden="true"><path d="M8.5 5.8v12.4a.6.6 0 0 0 .9.5l10-6.2a.6.6 0 0 0 0-1L9.4 5.3a.6.6 0 0 0-.9.5z"/></svg>';
  const TICK = '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path pathLength="1" d="m6.5 12.6 3.6 3.6 7.4-8.2"/></svg>';

  const pad = (n) => String(n).padStart(2, '0');
  const WEEK = '日一二三四五六';
  const nowTs = () => Date.now() / 1000;
  const dayKey = (ts) => { const d = new Date(ts * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
  const hhmm = (ts) => { const d = new Date(ts * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const dayDiff = (ts) => Math.round((new Date(dayKey(nowTs())) - new Date(dayKey(ts))) / 864e5);
  const relTime = (ts) => {
    const diff = dayDiff(ts);
    if (diff <= 0) return hhmm(ts);
    if (diff === 1) return '昨天';
    const d = new Date(ts * 1000);
    return `${d.getMonth() + 1}月${d.getDate()}日`;
  };
  const dayLabel = (ts) => {
    const diff = dayDiff(ts);
    const d = new Date(ts * 1000);
    const base = `${d.getMonth() + 1}月${d.getDate()}日`;
    return diff === 0 ? `今天 ${base}` : diff === 1 ? `昨天 ${base}` : `${base} 周${WEEK[d.getDay()]}`;
  };
  const mailTime = (ts) => { const d = new Date(ts * 1000); return `${d.getMonth() + 1}月${d.getDate()}日 ${hhmm(ts)}`; };
  const plain = (s) => String(s || '').replace(/[*`>#]/g, '').replace(/\s+/g, ' ').trim();

  /* ───────── 安全 Markdown：先转义，再只认粗体、行内代码、链接、列表、引用和代码块 ───────── */
  const shortUrl = (u) => { const s = u.replace(/^https?:\/\//, ''); return s.length > 46 ? `${s.slice(0, 44)}…` : s; };
  function inline(s) {
    return s
      .replace(/`([^`\n]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>')
      .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (m, t, u) => `<a href="${u}" target="_blank" rel="noreferrer">${t}</a>`)
      .replace(/(^|[\s（(：:，,「])(https?:\/\/[^\s<」）)]+)/g, (m, p, u) => `${p}<a href="${u}" target="_blank" rel="noreferrer">${shortUrl(u)}</a>`)
      .replace(/(^|[^A-Za-z0-9._%+-])@([A-Za-z0-9_一-龥]+)/g, (m, p, n) => `${p}<span class="at${n.toLowerCase().startsWith(NAMES.o.toLowerCase()) ? ' me' : ''}">@${n}</span>`);
  }
  function md(text) {
    const blocks = [];
    const src = String(text || '').replace(/```[^\n]*\n?([\s\S]*?)```/g, (m, c) => { blocks.push(c.replace(/\n$/, '')); return `\n\u0000${blocks.length - 1}\u0000\n`; });
    const out = [];
    let para = [];
    let list = null;
    const flushP = () => { if (para.length) { out.push(`<p>${para.join('<br>')}</p>`); para = []; } };
    const flushL = () => { if (list) { out.push(`<${list.tag}>${list.items.join('')}</${list.tag}>`); list = null; } };
    const push = (tag, html) => { flushP(); if (!list || list.tag !== tag) { flushL(); list = { tag, items: [] }; } list.items.push(html); };
    for (const raw of src.split('\n')) {
      const line = raw.trimEnd();
      let m;
      if ((m = line.match(/^\u0000(\d+)\u0000$/))) { flushP(); flushL(); out.push(`<pre><code>${esc(blocks[+m[1]])}</code></pre>`); }
      else if ((m = line.match(/^\s*[-*]\s+\[( |x|X)\]\s+(.*)$/))) push('ul', `<li class="chk${m[1] !== ' ' ? ' on' : ''}"><span>${inline(esc(m[2]))}</span></li>`);
      else if ((m = line.match(/^\s*[-*•]\s+(.*)$/))) push('ul', `<li>${inline(esc(m[1]))}</li>`);
      else if ((m = line.match(/^\s*\d+[.)、]\s+(.*)$/))) push('ol', `<li>${inline(esc(m[1]))}</li>`);
      else if ((m = line.match(/^#{1,4}\s+(.*)$/))) { flushP(); flushL(); out.push(`<p><b>${inline(esc(m[1]))}</b></p>`); }
      else if ((m = line.match(/^>\s?(.*)$/))) { flushP(); flushL(); out.push(`<blockquote>${inline(esc(m[1]))}</blockquote>`); }
      else if (!line.trim()) { flushP(); flushL(); }
      else { flushL(); para.push(inline(esc(line))); }
    }
    flushP(); flushL();
    return out.join('');
  }

  /* 助手记待办时写的是一整句转述（谁在哪说了什么，待主人做什么）。按句式分成「要做的事」和「来由」。 */
  const tidy = (s) => String(s || '').replace(/《([^》]*?)\.(mp4|mov|m4a|png|jpe?g|pdf|docx?|pptx?|xlsx?)》/gi, '《$1》').replace(/_/g, ' ');
  function splitTask(s) {
    const text = String(s || '').trim().replace(/[。.]$/, '');
    const m = text.match(new RegExp(`^(.*?)[，,；;]\\s*(?:待|供|需要?|请)\\s*${NAMES.o.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}[A-Za-z]*\\s*(.+)$`, 'i'));
    if (!m) return { ask: tidy(text), ctx: '' };
    // 拆出来的「要做的事」太短（比如只剩「跟进」）就看不懂了，这时整句都留着
    if ([...m[2]].length < 7) return { ask: tidy(text), ctx: '' };
    return { ask: tidy(m[2]), ctx: tidy(m[1].replace(/并@\S+$/, '')) };
  }
  function sysText(s) {
    let m;
    if ((m = String(s).match(/^(.+?) invited (.+?) to the group/))) return `${m[1]} 邀请 ${m[2]} 加入了群聊`;
    if ((m = String(s).match(/^(.+?) removed (.+?) from this chat/))) return `${m[1]} 将 ${m[2]} 移出了群聊`;
    return s;
  }

  // 助手和主人的名字，mount 里拿到后端的 profile 后会更新
  const NAMES = { a: '助手', o: '主人' };
  const KINDS0 = [{ id: 'group', label: '群聊' }, { id: 'dm', label: '私聊' }, { id: 'mail', label: '邮件' }];
  // 邮件和条目流（RSS 这类只读来源）按「一封一封」排，其余按对话气泡排
  const isDoc = (t) => !!t && (t.kind === 'mail' || t.kind === 'feed');
  const MORE_TABS = [['log', '经手'], ['watch', '值守'], ['setup', '邮箱与工作流']];
  const DID = { reply: '回复', task: '记待办', maybe: '拿不准', digest: '日结', collect: '采集', other: '其他' };
  const TRIAGE = { ignored: '助手略过了这条', auto_replied: '助手代回了这条', task_logged: '助手把这条记成了待办', replied_and_task_logged: '助手代回并记成了待办' };
  const FIX_KINDS = [['reply_quality', '回得不够好'], ['should_not_reply', '不该自动回'], ['missed_task', '漏记待办'], ['false_task', '误记待办']];
  const SESSION_LEAD = '请帮我处理下面这条从收件箱转过来的消息（先阅读并给出处理方案或回复草稿，涉及发消息或改文件前先确认）：';
  const THREAD_LEAD = '请帮我处理下面这段从收件箱转过来的对话（先读完并告诉我需要我处理什么，给出处理方案或回复草稿，涉及发消息或改文件前先确认）：';
  const GEOM_KEY = 'tiny-inbox-geom';
  const EASE = 'cubic-bezier(.2,.8,.2,1)';
  const EDGE_CURSOR = { n: 'ns-resize', s: 'ns-resize', e: 'ew-resize', w: 'ew-resize', ne: 'nesw-resize', sw: 'nesw-resize', nw: 'nwse-resize', se: 'nwse-resize' };

  function mount(root, opts = {}) {
    const api = opts.api;
    const mode = opts.mode === 'page' ? 'page' : 'popover';
    const doc = root.ownerDocument || document;
    const win = doc.defaultView || window;
    const pop = doc.createElement('div');
    pop.className = `pop${mode === 'page' ? ' full' : ''}`;
    pop.tabIndex = -1;
    pop.hidden = mode === 'popover';
    const lightbox = doc.createElement('div');
    lightbox.className = 'lightbox';
    lightbox.hidden = true;
    lightbox.innerHTML = '<img alt="" />';
    root.append(pop, lightbox);
    const $ = (sel, el = pop) => el.querySelector(sel);
    const $$ = (sel, el = pop) => [...el.querySelectorAll(sel)];
    const cssEsc = (s) => (win.CSS && win.CSS.escape ? win.CSS.escape(s) : String(s).replace(/["\\]/g, '\\$&'));
    const calm = () => win.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const state = {
      look: 'harness', pal: 'cloud', theme: 'light', act: 'hover',
      open: mode === 'page', tid: null, view: 'home', moreTab: 'watch', period: 'today',
      filter: 'all', query: '', searching: false, hits: null,
      who: 'me', picked: new Set(), taskIdx: -1,
      showDone: false, allBriefs: false, logKind: 'all', handed: {}, busy: {},
      w: 860, h: 580, x: 0, y: 0, placed: false,
      error: '', acct: null, flow: null,
    };
    const data = {
      threads: [], counts: {}, cache: new Map(), today: {},
      avatars: {}, media: {}, xn: '',
      health: null, shortcuts: null, feedback: null, rules: null, persona: '',
    };
    let menuEl = null;
    let stick = true;
    let disposed = false;
    let focus = null;

    /* ───────── 头像和图片：宿主页面不让直接加载外链，都向消息内核要 ───────── */
    const avQueue = new Map();
    let avTimer = 0;
    function wantAvatar(key, name) {
      if (!key || key in data.avatars || avQueue.has(key)) return;
      avQueue.set(key, name || '');
      clearTimeout(avTimer);
      avTimer = setTimeout(flushAvatars, 40);
    }
    async function flushAvatars() {
      const items = [...avQueue].map(([key, name]) => ({ key, name }));
      avQueue.clear();
      items.forEach((it) => { data.avatars[it.key] = ''; });
      const res = await api('avatars', { items }).catch(() => null);
      if (!res || !res.avatars || disposed) return;
      Object.entries(res.avatars).forEach(([key, src]) => {
        if (!src) return;
        data.avatars[key] = src;
        $$(`[data-av="${cssEsc(key)}"]`).forEach((el) => {
          if (el.classList.contains('brand')) { el.innerHTML = `<img src="${esc(src)}" alt="" />`; el.removeAttribute('data-av'); return; }
          const img = doc.createElement('img');
          img.className = el.className.replace(/\bfb\b/, '').trim();
          img.alt = ''; img.src = src;
          el.replaceWith(img);
        });
      });
    }
    const av = (key, name, cls = '') => {
      const src = key && data.avatars[key];
      if (src) return `<img class="av ${cls}" src="${esc(src)}" alt="" />`;
      wantAvatar(key, name);
      return `<span class="av fb ${cls}"${key ? ` data-av="${esc(key)}"` : ''}>${esc([...String(name || '·')][0])}</span>`;
    };
    const brand = (key) => {
      const src = key && data.avatars[key];
      if (src) return `<span class="av brand"><img src="${esc(src)}" alt="" /></span>`;
      wantAvatar(key, '');
      return `<span class="av brand"${key ? ` data-av="${esc(key)}"` : ''}>${icon('mail')}</span>`;
    };
    const XN = () => av(data.xn, AN().slice(-1));
    // 助手和主人的名字由后端的 profile 给，换一个人装就是他自己的名字
    const AN = () => (data.profile && data.profile.assistant_name) || '助手';
    const ON = () => (data.profile && data.profile.owner_name) || '主人';
    const threadAv = (t) => (isDoc(t) ? brand(t.avatar) : av(t.avatar, t.title, t.kind === 'group' ? 'sq' : ''));

    const mediaAttrs = (key, m) => `data-img="${esc(key)}" data-mid="${esc(m.message_id || '')}" data-ch="${esc(m.channel || '')}"`;
    let mediaBusy = 0;
    const mediaQueue = [];
    function paintMedia(key) {
      const src = data.media[key];
      $$(`[data-img="${cssEsc(key)}"]`).forEach((el) => {
        const img = el.tagName === 'IMG' ? el : $('img', el);
        if (!img) return;
        if (src && src !== 'fail') { if (img.getAttribute('src') !== src) img.src = src; el.classList.remove('wait'); }
        else if (src === 'fail') { el.classList.remove('wait'); el.classList.add('fail'); }
      });
    }
    async function pumpMedia() {
      while (mediaBusy < 3 && mediaQueue.length) {
        const job = mediaQueue.shift();
        mediaBusy += 1;
        api('media_b64', { message_id: job.mid, file_key: job.key, channel: job.ch })
          .then((r) => { data.media[job.key] = r && r.ok && r.data_url ? r.data_url : 'fail'; })
          .catch(() => { data.media[job.key] = 'fail'; })
          .finally(() => { mediaBusy -= 1; if (!disposed) { paintMedia(job.key); pumpMedia(); } });
      }
    }
    function loadMedia() {
      $$('[data-img]').forEach((el) => {
        const key = el.dataset.img;
        if (data.media[key]) { paintMedia(key); return; }
        if (opts.mediaUrl) { data.media[key] = opts.mediaUrl(el.dataset.mid, key, el.dataset.ch); paintMedia(key); return; }
        data.media[key] = 'pending';
        mediaQueue.push({ key, mid: el.dataset.mid, ch: el.dataset.ch });
      });
      pumpMedia();
    }
    const mediaSrc = (key) => { const s = data.media[key]; return s && s !== 'fail' && s !== 'pending' ? s : ''; };

    /* ───────── 数据 ───────── */
    const byId = (id) => data.threads.find((t) => t.id === id);
    const cur = () => byId(state.tid);
    const curData = () => (state.tid ? data.cache.get(state.tid) : null);
    const unreadTotal = () => Number(data.counts.unread || 0);
    const openTodoCount = () => Number(data.counts.todos_open || 0);
    function setCounts(counts) {
      if (!counts) return;
      data.counts = counts;
      if (opts.onCounts) opts.onCounts(counts);
    }
    async function call(action, payload) {
      try {
        const res = await api(action, payload || {});
        return res || { ok: false, error: '消息内核没有响应' };
      } catch (err) {
        return { ok: false, error: String((err && err.message) || err || '请求失败') };
      }
    }
    async function loadThreads() {
      const res = await call('threads', {});
      if (!res.ok) { state.error = res.error || '消息内核没有响应'; return false; }
      state.error = '';
      data.threads = res.threads || [];
      data.xn = res.assistant_avatar || data.xn;
      if (res.kinds && JSON.stringify(res.kinds) !== JSON.stringify(data.kinds || null)) {
        data.kinds = res.kinds;
        const bar = $('.filters'); if (bar) bar.innerHTML = filtersHtml();
      }
      if (res.profile) { data.profile = res.profile; NAMES.a = AN(); NAMES.o = ON(); }
      setCounts(res.counts);
      return true;
    }
    async function loadToday(period = state.period) {
      const res = await call('today', { period });
      if (!res.ok) return false;
      const same = JSON.stringify(data.today[period] && { ...data.today[period], now: 0, generated_at: '' }) === JSON.stringify({ ...res, now: 0, generated_at: '' });
      data.today[period] = res;
      data.xn = res.assistant_avatar || data.xn;
      if (res.profile) data.profile = res.profile;
      return !same;
    }
    async function loadThread(id, extra = {}) {
      const res = await call('thread', { id, ...extra });
      if (!res.ok || !res.thread) return null;
      return res.thread;
    }

    function rowText(t) {
      if (isDoc(t)) return { name: t.from_name || t.title, prev: t.title };
      if (t.last_kind === 'system') return { name: t.title, prev: sysText(t.preview) };
      const who = t.last_sender;
      const lead = who && (t.kind === 'group' || t.last_kind === 'me' || t.last_kind === 'assistant');
      return { name: t.title, prev: lead ? `${who}：${t.preview}` : t.preview };
    }
    function visibleThreads() {
      const q = state.query.trim().toLowerCase();
      return data.threads.filter((t) => {
        if (state.filter === 'unread' && !t.unread) return false;
        if (!['all', 'unread'].includes(state.filter) && t.kind !== state.filter) return false;
        if (!q) return true;
        if (state.hits && state.hits.has(t.id)) return true;
        const r = rowText(t);
        return `${t.title} ${r.name} ${r.prev} ${t.from_email || ''}`.toLowerCase().includes(q);
      });
    }
    let searchTimer = 0;
    function searchRemote() {
      clearTimeout(searchTimer);
      const q = state.query.trim();
      state.hits = null;
      if (q.length < 2) return;
      searchTimer = setTimeout(async () => {
        const res = await call('threads', { q });
        if (res.ok && state.query.trim() === q) { state.hits = new Set((res.threads || []).map((t) => t.id)); fillList(); }
      }, 220);
    }

    /* ───────── 左列 ───────── */
    function rowHtml(t) {
      const r = rowText(t);
      const count = t.unread
        ? `<span class="row-count n">${t.unread}</span>`
        : isDoc(t) && t.total > 1 ? `<span class="row-count m">${t.total} ${t.kind === 'feed' ? '条' : '封'}</span>` : '<span class="row-count"></span>';
      return `<button class="row k-${t.kind}${t.id === state.tid && state.view === 'inbox' ? ' sel' : ''}${t.unread ? ' unread' : ''}" data-id="${esc(t.id)}" title="${esc(r.name)}" type="button">
        <span class="row-av">${threadAv(t)}</span>
        <span class="row-name">${esc(r.name)}</span>
        <time>${relTime(t.last_ts)}</time>
        <span class="row-prev">${esc(r.prev)}</span>
        ${count}
      </button>`;
    }
    function listHtml() {
      if (state.error) return `<div class="list-empty"><p>${esc(state.error)}</p><button class="btn plain" data-do="reload" type="button">${icon('sync')}再试一次</button></div>`;
      if (!data.loaded) return '<div class="list-empty">正在取消息…</div>';
      const list = visibleThreads();
      if (!list.length) return `<div class="list-empty">${state.query ? `没有找到「${esc(state.query)}」` : state.filter === 'unread' ? '都看完了' : '这里还没有消息'}</div>`;
      return list.map(rowHtml).join('');
    }
    function todayHtml() {
      const n = openTodoCount();
      return `<button class="today${state.view === 'home' ? ' sel' : ''}" data-do="home" title="今天" type="button">
        <span class="row-av">${XN()}</span>
        <span class="row-name">今天</span>
        <span class="row-prev">${n ? `${AN()}待办` : '待办都处理完了'} · 简报</span>
        ${n ? `<span class="today-n">${n}</span>` : ''}
      </button>`;
    }
    function sideFootHtml() {
      if (state.look !== 'harness') return '';
      const s = (data.today.today || {}).stats || {};
      const ok = !state.error;
      return `<div class="side-foot"><p><b>$</b> assistant status<time>${hhmm(nowTs())}</time></p><p>${ok ? 'watching' : 'offline'} · replied ${s.bot_replied ?? '-'} · logged ${s.tasks ?? '-'}</p><p><i></i>${ok ? 'ready' : 'core not responding'}</p></div>`;
    }

    /* ───────── 主页「今天」 ───────── */
    function homeModel() {
      const d = data.today[state.period];
      if (!d) return null;
      const today = d.period === 'today';
      const now = new Date(nowTs() * 1000);
      const all = [...(d.carry || [])].reverse().concat(d.todos || []).map((t, i) => {
        const p = todoText(t);
        return { ...t, no: i + 1, ask: p.ask, ctx: p.ctx || `${t.sender.name} · ${t.thread_title}`, old: t.ts < d.since_ts };
      });
      const m = {
        d, today, period: d.period, s: d.stats, all,
        when: today ? '今天' : '本周',
        open: all.filter((t) => !t.done), done: all.filter((t) => t.done),
        replies: d.replies || [], sources: d.sources || [], maybe: d.maybe || [], acts: d.actions_total || 0,
        unread: unreadTotal(), handed: !!state.handed[d.period],
        date: `${now.getMonth() + 1}月${now.getDate()}日 周${WEEK[now.getDay()]}`,
        stamp: `${now.getFullYear()}.${pad(now.getMonth() + 1)}.${pad(now.getDate())}`,
        dow: ['SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT'][now.getDay()],
        range: (String(d.label || '').match(/(\d+\/\d+)\s*-\s*(\d+\/\d+)/) || []).slice(1).join(' – '),
      };
      if (d.bins) {
        const span = d.bins.end_min - d.bins.start_min;
        const pos = (ts) => { const t = new Date(ts * 1000); return ((t.getHours() * 60 + t.getMinutes() - d.bins.start_min) / span) * 100; };
        // 时间挨得近的几件待办合成一个标记，标上编号范围，窗口再窄也不会叠在一起
        m.marks = [];
        all.filter((t) => !t.old).forEach((t) => {
          const x = Math.max(0, Math.min(100, pos(t.ts)));
          const last = m.marks[m.marks.length - 1];
          if (last && x - last.x < 9) last.items.push(t);
          else m.marks.push({ x, items: [t] });
        });
      }
      return m;
    }
    function todoHtml(t) {
      const cover = t.cover ? `<img class="todo-thumb wait" ${mediaSrc(t.cover.key) ? `src="${esc(mediaSrc(t.cover.key))}"` : ''} ${mediaAttrs(t.cover.key, t.cover)} alt="" />` : '';
      return `<div class="todo${t.done ? ' done' : ''}" data-todo="${esc(t.uid)}">
        <span class="todo-no">${pad(t.no)}</span>
        <button class="todo-check" aria-pressed="${t.done}" title="${t.done ? '改回未完成' : '标为完成'}" type="button">${TICK}</button>
        <button class="todo-body" data-jump="${esc(t.uid)}" data-tid="${esc(t.thread_id)}" data-peek="todo" type="button">
          <span class="todo-ask">${esc(t.ask)}</span>
          <span class="todo-ctx">${av(t.sender.avatar, t.sender.name)}<span class="todo-ctx-t">${esc(t.ctx)}</span></span>
          <time>${relTime(t.ts)}</time>
        </button>
        ${cover}
      </div>`;
    }
    function todosHtml(m) {
      const list = [...m.open, ...(state.showDone ? m.done : [])];
      if (!list.length) return `<p class="todo-none">${m.all.length ? '记下的事都处理完了。' : `${m.when}还没有要你处理的事。`}</p>`;
      return list.map(todoHtml).join('');
    }
    const doneBtn = (m) => (m.done.length
      ? `<button class="done-btn" data-do="todo:done" aria-expanded="${state.showDone}" type="button">${state.showDone ? '收起已完成' : `已完成 ${m.done.length} 件`}</button>` : '');
    function replyHtml(m, x) {
      const d = new Date(x.ts * 1000);
      return `<button class="rp" data-jump="${esc(x.uid)}" data-tid="${esc(x.thread_id)}" title="回到原消息" type="button">
        <time>${m.today ? hhmm(x.ts) : `${d.getMonth() + 1}/${d.getDate()} ${hhmm(x.ts)}`}</time>
        <span class="rp-who">${av(x.sender.avatar, x.sender.name)}<b>${esc(x.sender.name)}</b><i>${esc(x.thread_title)}</i></span>
        <span class="rp-q">${esc(x.original)}</span>
        <span class="rp-a">${XN()}<span>${esc(x.reply)}</span></span>
      </button>`;
    }
    function repliesHtml(m, first) {
      if (!m.replies.length) return `<p class="todo-none">${m.when}${AN()}还没有替你回过消息。</p>`;
      const shown = state.allBriefs ? m.replies : m.replies.slice(0, first);
      const rest = m.replies.length - shown.length;
      return `<div class="rp-list${m.today ? '' : ' wk'}">${shown.map((x) => replyHtml(m, x)).join('')}</div>
        ${rest > 0 ? `<button class="more-btn" data-do="briefs:more" type="button">再看 ${rest} 条${icon('down')}</button>` : ''}`;
    }
    // 可能与你有关：助手拿不准的，转成待办或标成不用管
    function maybeHtml(m) {
      return m.maybe.map((x) => `<div class="mb" data-mb="${esc(x.uid)}">
        <button class="mb-body" data-jump="${esc(x.uid)}" data-tid="${esc(x.thread_id)}" data-peek="maybe" type="button">
          <span class="mb-t">${esc(x.text)}</span>
          <span class="mb-ctx">${av(x.sender.avatar, x.sender.name)}<span>${esc([x.sender.name, x.thread_title].filter((v, i, a) => v && a.indexOf(v) === i).join(' · '))}${x.why ? `　${esc(x.why)}` : ''}</span></span>
        </button>
        <button class="btn plain" data-do="mb:todo:${esc(x.uid)}" type="button">转成待办</button>
        <button class="btn plain" data-do="mb:no:${esc(x.uid)}" type="button">不用管</button>
      </div>`).join('');
    }
    const logBtn = (m) => `<button class="log-btn" data-do="more:log" title="${esc(AN())}${m.when}回了谁、记了什么、办了什么" type="button">${XN()}${esc(AN())}经手<b>${m.acts}</b></button>`;
    function sourcesHtml(m) {
      const max = Math.max(...m.sources.map((c) => c.count), 1);
      return `<div class="src-list">${m.sources.map((c) => `<span class="src"><span class="src-n">${esc(c.name)}</span><i style="--p:${Math.max(1.5, (c.count / max) * 100).toFixed(1)}%"></i><b>${c.count}</b></span>`).join('')}</div>`;
    }
    // 今天的时间条：柱高是这 20 分钟里的消息数，带编号的标记是记下待办的时刻
    function pulseHtml(m) {
      const b = m.d.bins;
      if (!b) return '';
      const max = Math.max(...b.counts, 1);
      const bars = b.counts.map((n, i) => `<i style="--v:${n ? (0.16 + 0.84 * Math.sqrt(n / max)).toFixed(3) : 0};--i:${i}"></i>`).join('');
      const marks = (m.marks || []).map((k) => {
        const first = k.items[0]; const last = k.items[k.items.length - 1];
        const target = k.items.find((t) => !t.done) || first;
        const label = k.items.length > 1 ? `${first.no}–${last.no}` : `${first.no}`;
        const tip = k.items.length > 1 ? `${hhmm(first.ts)} 到 ${hhmm(last.ts)} 记下 ${k.items.length} 件待办` : `${hhmm(first.ts)} ${first.ask}`;
        return `<button class="mk${k.items.length > 1 ? ' grp' : ''}${k.items.every((t) => t.done) ? ' done' : ''}" style="--x:${k.x.toFixed(2)}%" data-jump="${esc(target.uid)}" data-tid="${esc(target.thread_id)}" title="${esc(tip)}" type="button"><b>${label}</b></button>`;
      }).join('');
      const span = b.end_min - b.start_min;
      const step = span > 14 * 60 ? 240 : 180;
      const hours = [];
      for (let t = b.start_min; t <= b.end_min; t += step) hours.push(t);
      if (b.end_min - hours[hours.length - 1] >= step * 0.6) hours.push(b.end_min);
      const axis = hours.map((t) => `<span style="--x:${((t - b.start_min) / span) * 100}%">${pad(Math.floor(t / 60))}:00</span>`).join('');
      return `<div class="pulse" aria-label="今天的消息分布"><div class="pulse-bars">${bars}</div><div class="pulse-marks">${marks}</div><div class="pulse-axis">${axis}</div></div>`;
    }
    const segHtml = (m) => `<span class="seg">${[['today', '今天'], ['week', '本周']].map(([k, label]) => `<button data-period="${k}" aria-pressed="${m.period === k}" type="button">${label}</button>`).join('')}</span>`;
    // 顶栏按钮：把这一天或这一周交给助手写成日结、周结
    const handHtml = (m) => (m.handed
      ? `<span class="hand done" title="${AN()}在新会话里整理">${icon('check')}已交给${AN()}</span>`
      : `<button class="hand" data-do="digest:hand" ${state.busy.hand ? 'disabled' : ''} type="button">交给${AN()}整理成${m.today ? '日结' : '周结'}</button>`);
    const tail = (m) => (m.unread ? `还有 ${m.unread} 条没读` : '消息都看过了');

    function harnessHome(m) {
      const n = m.open.length;
      return `<div class="home hx">
        <i class="hx-c tl"></i><i class="hx-c tr"></i><i class="hx-c bl"></i><i class="hx-c br"></i>
        <header class="home-bar" data-drag><span class="hx-tag">${m.today ? 'TODAY' : 'THIS WEEK'}</span><span class="hx-stamp">${m.today ? `${m.stamp} ${m.dow}` : esc(m.range.replace(/\//g, '.'))}</span><span class="sp"></span>${logBtn(m)}${handHtml(m)}${segHtml(m)}</header>
        <div class="home-body" id="stream">
          <section class="hx-hero">
            <h2>${n ? `<b data-todo-n>${n}</b> 件事等你处理` : '没有等你处理的事'}</h2>
            <p class="hx-line"><span>RECEIVED <b>${m.s.total}</b></span><span>LARK <b>${m.s.lark}</b></span><span>MAIL <b>${m.s.mail}</b></span><span>REPLIED <b>${m.s.bot_replied}</b></span><span>UNREAD <b>${m.unread}</b></span></p>
            ${pulseHtml(m)}
          </section>
          <div class="cols"><div>
            <section class="hx-sec"><h3><span>等你处理</span><b>${pad(n)}</b><span class="sp"></span>${doneBtn(m)}</h3><div class="todo-list">${todosHtml(m)}</div></section>
          </div><div>
            ${m.maybe.length ? `<section class="hx-sec s-mb"><h3><span>可能与你有关</span><b>${pad(m.maybe.length)}</b></h3>${maybeHtml(m)}</section>` : ''}
            <section class="hx-sec s-src"><h3><span>来源</span><b>${m.s.total}</b></h3>${sourcesHtml(m)}</section>
          </div></div>
        </div>
      </div>`;
    }
    function mochiHome(m) {
      const n = m.open.length;
      return `<div class="home mx">
        <header class="home-bar" data-drag><span class="mx-date">${m.today ? m.date : `本周 ${esc(m.range)}`}</span><span class="sp"></span>${logBtn(m)}${handHtml(m)}${segHtml(m)}</header>
        <div class="home-body" id="stream">
          <section class="mx-hello">
            <span class="mx-face">${XN()}</span>
            <div><h2>${n ? `有 <b data-todo-n>${n}</b> 件事等你看` : '记下的事都处理完啦'}</h2>
            <p>${m.when}收到 ${m.s.total} 条，我替你回了 ${m.s.bot_replied} 条，${tail(m)}。</p></div>
          </section>
          <div class="cols"><div>
            <div class="todo-list">${todosHtml(m)}</div>
            ${doneBtn(m)}
          </div><div>
            ${m.maybe.length ? `<section class="mx-card s-mb"><h3>可能与你有关<b>${m.maybe.length}</b></h3>${maybeHtml(m)}</section>` : ''}
            <section class="mx-card s-src"><h3>消息从哪来<b>${m.s.total}</b></h3>${pulseHtml(m)}${sourcesHtml(m)}</section>
          </div></div>
        </div>
      </div>`;
    }
    function homeHtml() {
      const m = homeModel();
      if (!m) {
        return `<div class="home ${state.look === 'mochi' ? 'mx' : 'hx'}"><header class="home-bar" data-drag><span class="sp"></span></header>
          <div class="home-body" id="stream"><p class="blank">${state.error ? esc(state.error) : '正在整理今天的消息…'}</p></div></div>`;
      }
      return state.look === 'mochi' ? mochiHome(m) : harnessHome(m);
    }

    /* ───────── 对话流 ───────── */
    // 气泡右上角的小工具条：常用动作只放图标，「更多」点开的菜单里每一项都带文字
    function toolsHtml() {
      return `<div class="tools">
        <button class="ibtn" data-do="m:todo" title="转待办" type="button">${icon('todo')}</button>
        <button class="ibtn" data-do="m:session" title="针对这条开新会话" type="button">${icon('session')}</button>
        <button class="ibtn" data-do="m:pick" title="多选，一起处理" type="button">${icon('pick')}</button>
        <button class="ibtn" data-menu="msg" title="更多" type="button">${icon('more')}</button>
      </div>`;
    }
    function partsHtml(m) {
      const p = [];
      if (m.text) p.push(`<div class="bubble md">${md(m.text)}</div>`);
      for (const k of m.images || []) p.push(`<button class="shot wait" ${mediaAttrs(k, m)} type="button"><img ${mediaSrc(k) ? `src="${esc(mediaSrc(k))}"` : ''} alt="图片" /></button>`);
      if (m.video) {
        const k = m.video.cover;
        p.push(`<span class="video"${k ? ` ${mediaAttrs(k, m)}` : ''}>${k ? `<img ${mediaSrc(k) ? `src="${esc(mediaSrc(k))}"` : ''} alt="" />` : ''}<span class="video-play">${PLAY}</span>${m.video.duration ? `<span class="video-dur">${esc(m.video.duration)}</span>` : ''}</span><span class="cap">${esc(m.video.name)}</span>`);
      }
      if (m.file) p.push(`<span class="file">${icon('file')}<span>${esc(m.file.name)}</span></span>`);
      if (m.card) p.push(`<div class="card"><b>${esc(m.card.title)}</b><div>${esc(m.card.body)}</div></div>`);
      return p.join('');
    }
    function noteHtml(m) {
      const bits = [];
      if (m.todo) {
        const done = m.todoDone;
        bits.push(m.task
          ? `<div class="note${done ? ' done' : ''}" title="${esc(m.task)}"><i></i><span><em>${done ? '待办已完成' : `${AN()}记成了待办`}</em>${esc(splitTask(m.task).ask)}</span></div>`
          : `<div class="note${m.justAdded ? ' new' : ''}${done ? ' done' : ''}"><i></i><span><em>${done ? '待办已完成' : '已记入待办'}</em></span></div>`);
      }
      if (m.linked && opts.openSession) bits.push(`<button class="note link" data-do="m:open" type="button">${icon('session')}<span>已经开过会话，点这里回去</span></button>`);
      return bits.join('');
    }
    function msgHtml(m, side, cont) {
      const f = m.from || {};
      const meta = side === 'in'
        ? `<b>${esc(f.name)}</b><time>${hhmm(m.ts)}</time>`
        : side === 'xn' ? `${XN()}<b>${m.reply ? `${AN()}代回` : `${AN()}`}</b><time>${hhmm(m.ts)}</time>`
        : `<time>${hhmm(m.ts)}</time>`;
      const avatar = side === 'in' ? av(f.avatar, f.name, f.kind === 'bot' ? 'sq' : '') : '';
      const cls = ['msg', side, cont ? 'cont' : '', state.picked.has(m.uid) ? 'picked' : '', m.landing ? 'land' : ''].filter(Boolean).join(' ');
      return `<div class="${cls}" data-uid="${esc(m.uid)}">
        <span class="msg-av">${avatar}</span>
        <div class="msg-col"><div class="msg-meta">${meta}</div>${partsHtml(m)}${noteHtml(m)}${side === 'in' ? toolsHtml() : ''}</div>
      </div>`;
    }
    function streamHtml(t) {
      let h = '<div class="stream" id="stream"><div class="stream-inner">';
      if (t.older > 0) h += `<div class="older"><button data-do="older" type="button">更早的 ${t.older} 条</button></div>`;
      let day = '';
      let prev = null;
      for (const m of t.messages) {
        const d = dayKey(m.ts);
        if (d !== day) { h += `<div class="day"><span>${dayLabel(m.ts)}</span></div>`; day = d; prev = null; }
        if (m.from.kind === 'system') { h += `<div class="sys">${esc(sysText(m.text))}</div>`; prev = null; continue; }
        const side = m.from.kind === 'assistant' ? 'xn' : 'in';
        const cont = !!prev && prev.side === side && prev.id === m.from.id && m.ts - prev.ts < 300;
        h += msgHtml(m, side, cont);
        prev = { side, id: m.from.id, ts: m.ts };
        if (m.botReply) { h += msgHtml({ uid: `${m.uid}:bot`, ts: m.botReply.ts, text: m.botReply.text, reply: true, landing: m.landing }, 'xn', false); prev = null; }
        for (const r of m.myReplies || []) { h += msgHtml({ uid: `${m.uid}:me:${r.ts}`, ts: r.ts, text: r.text, landing: r.landing }, 'out', false); prev = null; }
      }
      if (t.newer > 0) h += `<div class="older"><button data-do="latest" type="button">回到最新的消息</button></div>`;
      return `${h}</div></div>`;
    }
    function mailHtml(t) {
      const last = t.messages.length - 1;
      const items = t.messages.map((m, i) => {
        const folded = i < last && !m.opened;
        const atts = (m.attachments || []).map((a) => `<span class="att">${icon('file')}<span>${esc(a)}</span></span>`).join('');
        const sent = (m.myReplies || []).map((r) => `<div class="mail-sent"><b>你回复了</b><time>${mailTime(r.ts)}</time><div class="md">${md(r.text)}</div></div>`).join('');
        return `<article class="msg in mail-item${folded ? ' folded' : ''}${state.picked.has(m.uid) ? ' picked' : ''}${m.landing ? ' land' : ''}" data-uid="${esc(m.uid)}">
          <div class="mail-head">${brand(m.from.avatar)}
            <div class="mail-from"><b>${esc(m.from.name)}</b><span>${folded ? esc(t.kind === 'feed' && m.subject ? m.subject : plain(m.text).slice(0, 80)) : esc(m.from.id)}</span></div>
            <time>${mailTime(m.ts)}</time>
          </div>
          ${t.kind === 'feed' && m.subject && !folded ? `<h3 class="feed-t">${esc(m.subject)}</h3>` : ''}
          <div class="mail-body md">${md(m.text)}</div>
          ${atts ? `<div class="atts">${atts}</div>` : ''}
          ${noteHtml(m)}${sent}${toolsHtml()}
        </article>`;
      }).join('');
      return `<div class="mail" id="stream">${t.kind === 'feed' ? '' : `<h2 class="mail-subj">${esc(t.title)}</h2>`}${items}</div>`;
    }
    const bodyHtml = (t) => (isDoc(t) ? mailHtml(t) : streamHtml(t));

    /* ───────── 头部、输入区 ───────── */
    function subHtml(t) {
      const bits = [];
      if (t.kind === 'group') bits.push(`群聊 · ${t.total} 条`);
      else if (t.kind === 'dm') bits.push(t.with_bot ? `和${AN()}的私聊` : '私聊');
      else bits.push(t.provider === t.account ? esc(t.account) : `${esc(t.provider)} · ${esc(t.account)}`, ...(t.total > 1 ? [`${t.total} 封`] : []));
      if (t.tasks) {
        const label = state.taskIdx < 0 ? `${t.tasks} 件待办` : `第 ${state.taskIdx + 1} 件${t.tasks > 1 ? '，看下一件' : ''}`;
        bits.push(`<button class="tasks-link" data-do="tasks" title="跳到记成待办的消息" type="button"><i></i><span>${label}</span></button>`);
      }
      return bits.join('<s>·</s>');
    }
    function headHtml(t) {
      return `<div class="head" data-drag><div class="head-t"><div class="head-name">${esc(isDoc(t) ? t.from_name : t.title)}</div><div class="head-sub">${subHtml(t)}</div></div></div>`;
    }
    function pickbarInner() {
      const n = state.picked.size;
      return `<span class="pickbar-n"><b>${n}</b>已选 ${n} 条<i>点其他消息继续选</i></span>
        <span class="sp"></span>
        <button class="btn pk main" data-do="p:session" type="button">${icon('session')}开新会话</button>
        <button class="btn pk" data-do="p:todo" type="button">${icon('todo')}转待办</button>
        <button class="btn pk" data-menu="pflow" type="button">${icon('bolt')}快捷工作流</button>
        ${n === 1 ? `<button class="btn pk" data-menu="pfix" type="button">${icon('pencil')}${AN()}处置</button>` : ''}
        <button class="btn pk x" data-do="p:clear" title="取消多选  Esc" type="button">${icon('x')}</button>`;
    }
    const noReply = (t) => t.kind === 'feed' || (isDoc(t) && /no-?reply|notifications?@|server@/i.test(t.from_email || ''));
    function cboxHtml(t) {
      const who = t.kind === 'group'
        ? `<button class="who" data-menu="who" title="切换发送身份" type="button">${state.who === 'xn' ? `${XN()}${AN()}` : ON()}${icon('down')}</button>` : '';
      const name = isDoc(t) ? t.from_name : t.title;
      return `<div class="cbox">${who}
        <textarea rows="1" placeholder="${t.with_bot ? `以${AN()}的身份回复 ${esc(name)}` : `回复 ${esc(name)}`}"></textarea>
        <button class="send" data-do="send" title="发送  ↵" type="button">${icon('up')}</button></div>`;
    }
    function composerHtml(t) {
      const bar = state.picked.size ? `<div class="pickbar">${pickbarInner()}</div>` : '';
      if (noReply(t)) return bar ? `<div class="composer">${bar}</div>` : '';
      return `<div class="composer">${bar}${cboxHtml(t)}<p class="send-err" hidden></p></div>`;
    }

    /* ───────── 二级视图：助手值守、邮箱与工作流 ───────── */
    const flows = () => data.shortcuts || [];
    const prefilter = () => (data.rules && data.rules.prefilter_rules) || [];
    function watchHtml() {
      const s = (data.today.today || {}).stats || {};
      const w = (data.health || {}).watcher || {};
      const rules = prefilter().map((r, i) => `<div class="rule"><div class="rule-t"><p>${esc(r.name || r.id)}<span class="rule-act">${r.action === 'auto_todo' ? '直接记成待办' : '直接略过'}</span></p>
        <div class="chips">${(r.match_keywords || []).map((k) => `<span>${esc(k)}</span>`).join('')}</div></div>
        <button class="ibtn" data-do="rule:del:${i}" title="删掉这条规则" type="button">${icon('x')}</button>
        <button class="switch" role="switch" aria-checked="${r.enabled !== false}" data-do="rule:toggle:${i}" title="启用这条规则" type="button"></button></div>`).join('');
      const fbs = data.feedback || [];
      const fixes = fbs.length
        ? fbs.map((f) => `<div class="item">${XN()}<div class="item-t"><p>${esc(f.expected)}</p><p class="item-meta">${esc(f.sender_name)}：${esc(String(f.original_text || '').slice(0, 60))}</p></div>
          <button class="btn plain" data-do="fb:ok:${f.id}" title="规则已经改好，这条通过" type="button">已通过</button></div>`).join('')
        : `<p class="blank">还没有等着改规则的纠偏。哪次处置不对，在那条消息的「${AN()}处置与纠偏」里告诉它。</p>`;
      return `<div class="duty">${XN()}<div><p class="duty-t">${state.error ? '消息内核没有响应' : `${AN()}值守中`}</p>
          <p class="duty-s">今天看了 ${s.total ?? 0} 条，代回 ${s.bot_replied ?? 0} 条，记下 ${s.tasks ?? 0} 件待办${w.model ? `。模型 ${esc(w.model)}，今天第 ${(w.state || {}).turn_count || 0} 轮` : ''}。</p></div></div>
        <section class="sec"><h3 class="sec-h">纠偏记录${fbs.length ? `<b class="sec-n">${fbs.length}</b>` : ''}<span class="sp"></span>${fbs.length ? `<button class="btn plain" data-do="fb:session" type="button">${icon('session')}改规则并重测</button>` : ''}</h3>${fixes}</section>
        <section class="sec"><h3 class="sec-h">不经过模型直接处理的消息</h3>${data.rules ? rules || '<p class="blank">还没有规则。</p>' : '<p class="blank">正在读取…</p>'}
          <form class="inline-form" data-form="rule"><input name="kw" placeholder="关键词，用逗号隔开，比如：收到,好的" autocomplete="off" />
            <select name="action"><option value="auto_ignore">直接略过</option><option value="auto_todo">直接记成待办</option></select>
            <button class="btn solid" type="submit">加一条</button></form></section>
        <section class="sec"><h3 class="sec-h">飞书里的人格<span class="sp"></span><button class="btn plain" data-do="persona:save" type="button">保存</button></h3>
          <textarea class="persona" spellcheck="false">${esc(data.persona || '')}</textarea></section>`;
    }
    // 经手：助手这段时间回了谁、记了哪件待办、哪条拿不准，以及它自己登记的别的事
    function logHtml() {
      const d = data.today[state.period];
      if (!d) return '<p class="blank">正在读取…</p>';
      const today = d.period === 'today';
      const acts = d.actions || [];
      const n = (k) => acts.filter((a) => a.did.includes(k)).length;
      const others = acts.filter((a) => a.kind === 'other').length;
      const kinds = [['all', '全部', acts.length], ['reply', '回复', n('reply')], ['task', '记待办', n('task')], ['maybe', '拿不准', n('maybe')], ['other', '其他', others]].filter((k) => k[0] === 'all' || k[2]);
      const f = kinds.some((k) => k[0] === state.logKind) ? state.logKind : 'all';
      const shown = acts.filter((a) => f === 'all' || (f === 'other' ? a.kind === 'other' : a.did.includes(f)));
      const stamp = (ts) => { const t = new Date(ts * 1000); return today ? hhmm(ts) : `${t.getMonth() + 1}/${t.getDate()} ${hhmm(ts)}`; };
      const rows = shown.map((a) => {
        const tags = a.did.map((k) => `<i class="lg-tag k-${esc(k)}">${esc(DID[k] || k)}</i>`).join('');
        if (a.kind === 'other') {
          return `<div class="lg"><time>${stamp(a.ts)}</time><div class="lg-t"><p class="lg-h">${tags}<b>${esc(a.title)}</b>${a.thread_title ? `<span>${esc(a.thread_title)}</span>` : ''}</p>${a.detail ? `<p class="lg-q">${esc(a.detail)}</p>` : ''}</div></div>`;
        }
        return `<button class="lg" data-jump="${esc(a.uid)}" data-tid="${esc(a.thread_id)}" title="回到原消息" type="button"><time>${stamp(a.ts)}</time><div class="lg-t">
          <p class="lg-h">${tags}${av(a.sender.avatar, a.sender.name)}<b>${esc(a.sender.name)}</b><span>${esc(a.thread_title)}</span></p>
          <p class="lg-q">${esc(a.original)}</p>
          ${a.reply ? `<p class="lg-a">${XN()}<span>${esc(a.reply)}</span></p>` : ''}
          ${a.task ? `<p class="lg-k">记下：${esc(a.task)}</p>` : ''}
          ${a.did.includes('maybe') && a.why ? `<p class="lg-k">拿不准：${esc(a.why)}</p>` : ''}
        </div></button>`;
      }).join('');
      const skipped = (d.skipped || []).map((k) => `<span>${esc(k.label)} ${k.count}</span>`).join('');
      return `<div class="duty">${XN()}<div><p class="duty-t">${esc(AN())}${today ? '今天' : '本周'}经手 ${acts.length} 件</p>
          <p class="duty-s">回了 ${n('reply')} 条，记下 ${n('task')} 件待办${n('maybe') ? `，${n('maybe')} 条拿不准` : ''}${others ? `，另外办了 ${others} 件事` : ''}。</p></div>
          <span class="sp"></span>${segHtml({ period: d.period })}</div>
        <div class="lg-filters">${kinds.map(([k, label, c]) => `<button class="pill" data-logkind="${k}" aria-pressed="${f === k}" type="button">${label}${k === 'all' ? '' : ` ${c}`}</button>`).join('')}</div>
        <div class="lg-list">${rows || `<p class="blank">${today ? '今天' : '本周'}还没有经手的事。</p>`}</div>
        ${skipped ? `<section class="sec"><h3 class="sec-h">没有逐条处理的</h3><div class="chips">${skipped}</div></section>` : ''}`;
    }
    function acctFormHtml(a) {
      const providers = (data.health || {}).providers || {};
      const ids = ['gmail', 'qq', '163', 'exmail', 'outlook', 'custom'].filter((p) => providers[p] || p === 'custom');
      return `<form class="form" data-form="acct">
        <div class="f-row"><label class="f"><span>邮箱类型</span><select name="provider">${ids.map((p) => `<option value="${p}"${a.provider === p ? ' selected' : ''}>${esc((providers[p] || {}).label || p)}</option>`).join('')}</select></label>
          <label class="f"><span>显示名</span><input name="label" value="${esc(a.label || '')}" autocomplete="off" /></label></div>
        <label class="f"><span>邮箱地址</span><input name="email" type="email" value="${esc(a.email || '')}" required autocomplete="off" /></label>
        <label class="f"><span>应用专用密码或授权码，只存在本机</span><input name="password" type="password" placeholder="${a.has_password ? '留空表示不改' : ''}" autocomplete="new-password" /></label>
        <div class="f-row"><label class="f"><span>IMAP 主机</span><input name="imap_host" value="${esc(a.imap_host || '')}" autocomplete="off" /></label>
          <label class="f"><span>SMTP 主机</span><input name="smtp_host" value="${esc(a.smtp_host || '')}" autocomplete="off" /></label></div>
        <p class="f-msg" hidden></p>
        <div class="f-foot">${a.id ? '<button class="btn plain danger" data-do="acct:del" type="button">删除这个邮箱</button>' : ''}<span class="sp"></span>
          <button class="btn plain" data-do="acct:test" type="button">测试连接</button><button class="btn plain" data-do="acct:cancel" type="button">取消</button><button class="btn solid" type="submit">保存</button></div>
      </form>`;
    }
    function flowFormHtml(f) {
      return `<form class="form" data-form="flow">
        <label class="f"><span>名字</span><input name="label" value="${esc(f.label || '')}" maxlength="24" required autocomplete="off" /></label>
        <label class="f"><span>新会话开头的提示词，后面会接上选中的消息</span><textarea name="prompt" rows="4" maxlength="600" required>${esc(f.prompt || '')}</textarea></label>
        <label class="f"><span>用到的技能（可不填）</span><input name="skill" value="${esc(f.skill || '')}" maxlength="40" autocomplete="off" /></label>
        <div class="f-foot">${f.id ? '<button class="btn plain danger" data-do="flow:del" type="button">删除</button>' : ''}<span class="sp"></span>
          <button class="btn plain" data-do="flow:cancel" type="button">取消</button><button class="btn solid" type="submit">保存</button></div>
      </form>`;
    }
    function setupHtml() {
      const h = data.health;
      const ch = (h && h.channels) || {};
      const state1 = (key, label) => {
        const info = ch[key];
        const ok = info && info.ok !== false;
        const text = !info ? '没有记录' : !info.ok ? (info.detail || '异常')
          : key === 'imap_mail' && String(info.detail || '').includes('no enabled') ? '还没填应用密码' : '正常';
        return `<span class="kv${info && !ok ? ' bad' : ''}"><i></i>${label}<b>${esc(text)}</b></span>`;
      };
      const accts = ((h && h.mail_accounts) || []).map((a) => (state.acct && state.acct.id === a.id ? acctFormHtml(state.acct)
        : `<div class="acct">${brand(`mail:${a.email}`)}<div class="acct-t">${esc(a.label || a.provider)}<span>${esc(a.email)}</span></div>
          <span class="${a.has_password && a.enabled ? 'ok' : 'idle'}">${a.has_password ? (a.enabled ? '后台轮询中' : '已暂停') : '还没填密码'}</span>
          <button class="btn plain" data-do="acct:edit:${esc(a.id)}" type="button">${a.has_password ? '编辑' : '配置'}</button></div>`)).join('');
      const flowRows = flows().map((f) => (state.flow && state.flow.id === f.id ? flowFormHtml(state.flow)
        : `<div class="acct"><span class="flow-ic">${icon('bolt')}</span><div class="acct-t">${esc(f.label)}<span>${esc(f.prompt)}</span></div><button class="btn plain" data-do="flow:edit:${esc(f.id)}" type="button">改提示词</button></div>`)).join('');
      const targets = opts.targets ? `<section class="sec"><h3 class="sec-h">新会话开在哪里</h3><span class="seg">${opts.targets.map((t) => `<button data-target="${esc(t.id)}" aria-pressed="${opts.getTarget() === t.id}" type="button">${esc(t.label)}</button>`).join('')}</span></section>` : '';
      const looks = opts.onSkin ? `<section class="sec"><h3 class="sec-h">外观</h3><div class="skin-row">
          <span class="seg">${[['harness', '档案'], ['mochi', '麻薯']].map(([k, l]) => `<button data-skin="look:${k}" aria-pressed="${state.look === k}" type="button">${l}</button>`).join('')}</span>
          ${state.look === 'mochi' ? `<span class="seg">${[['cloud', '晴空云朵'], ['peach', '白桃奶冻'], ['sesame', '黑白芝麻']].map(([k, l]) => `<button data-skin="pal:${k}" aria-pressed="${state.pal === k}" type="button">${l}</button>`).join('')}</span>` : ''}
          <span class="seg">${[['light', '浅色'], ['dark', '深色']].map(([k, l]) => `<button data-skin="theme:${k}" aria-pressed="${state.theme === k}" type="button">${l}</button>`).join('')}</span>
        </div></section>` : '';
      return `<section class="sec" style="margin-top:0"><h3 class="sec-h">通道<span class="sp"></span><button class="btn plain" data-do="sync" type="button">${icon('sync')}立即同步</button></h3>
          <div class="kvs">${h ? state1('lark_ws', '飞书长连接') + state1('lark', '飞书轮询') + state1('agently_mail', 'agent.qq 邮箱') + state1('imap_mail', '通用邮箱') : '<p class="blank">正在读取…</p>'}</div></section>
        <section class="sec"><h3 class="sec-h">邮箱<span class="sp"></span><button class="btn plain" data-do="gmail:sync" title="开一个会话，让 agent 把 Gmail 最新邮件同步进来" type="button">${icon('sync')}同步 Gmail</button><button class="btn plain" data-do="acct:add" type="button">${icon('plus')}添加邮箱</button></h3>
          ${accts || (state.acct ? '' : '<p class="blank">还没有通过 IMAP 接入的邮箱。</p>')}${state.acct && !state.acct.id ? acctFormHtml(state.acct) : ''}</section>
        <section class="sec"><h3 class="sec-h">快捷工作流<span class="sp"></span><button class="btn plain" data-do="flow:add" type="button">${icon('plus')}加一个</button></h3>
          ${data.shortcuts ? flowRows : '<p class="blank">正在读取…</p>'}${state.flow && !state.flow.id ? flowFormHtml(state.flow) : ''}</section>
        ${targets}${looks}`;
    }
    function moreHtml() {
      const tabs = MORE_TABS.map(([id, label]) => [id, id === 'setup' ? label : `${AN()}${label}`]).map(([id, label]) => `<button class="pill" data-tab="${id}" aria-pressed="${state.moreTab === id}" type="button">${label}</button>`).join('');
      return `<div class="more"><div class="pv-head" data-drag><button class="pill round" data-do="back" title="回到今天  Esc" type="button">${icon('back')}</button><span class="sp"></span>${tabs}</div>
        <div class="more-body" id="stream"><div>${state.moreTab === 'log' ? logHtml() : state.moreTab === 'watch' ? watchHtml() : setupHtml()}</div></div></div>`;
    }

    /* ───────── 外层结构与渲染 ───────── */
    function filtersHtml() {
      const n = unreadTotal();
      return [['all', '全部'], ['unread', '未读'], ...(data.kinds || KINDS0).map((k) => [k.id, k.label])].map(([k, label]) => `<button data-filter="${k}" aria-pressed="${state.filter === k}" type="button">${label}${k === 'unread' && n ? ` ${n}` : ''}</button>`).join('');
    }
    function shellHtml() {
      const head = state.searching
        ? `<label class="search">${icon('search')}<input id="q" type="text" placeholder="搜索会话和消息" value="${esc(state.query)}" autocomplete="off" spellcheck="false" /></label><button class="ibtn" data-do="search:off" title="关闭搜索" type="button">${icon('x')}</button>`
        : `<span class="side-title">收件箱</span><button class="ibtn" data-do="search:on" title="搜索  /" type="button">${icon('search')}</button><button class="ibtn" data-menu="inbox" title="${AN()}值守、邮箱与工作流" type="button">${icon('more')}</button>`;
      const filters = filtersHtml();
      const grips = mode === 'popover' ? ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'].map((d) => `<i class="rz rz-${d}" data-rz="${d}"></i>`).join('') : '';
      return `<aside class="side">
          <div class="side-head" data-drag>${head}</div>
          <div id="today"></div>
          <div class="filters">${filters}</div>
          <div class="list" id="list"></div><div id="foot"></div>
        </aside><div class="main" id="main"></div>${grips}`;
    }
    const mainEl = () => $('#main');
    const streamEl = () => $('#stream');
    // 列表重绘后选中的还是同一行时标上 still，选中态的擦入动画只在换了选中行时播
    const selSeen = {};
    function keepSel(el, key) {
      const sel = $('.sel', el);
      const id = sel ? sel.dataset.id || 'today' : '';
      if (sel && selSeen[key] === id) sel.classList.add('still');
      selSeen[key] = id;
    }
    function fillList() { const el = $('#list'); if (el) { el.innerHTML = listHtml(); keepSel(el, 'list'); } }
    function fillToday(bump) {
      const el = $('#today');
      if (!el) return;
      el.innerHTML = todayHtml();
      keepSel(el, 'today');
      const n = $('.today-n', el);
      if (bump && n) n.classList.add('bump');
      const foot = $('#foot'); if (foot) foot.innerHTML = sideFootHtml();
      const u = unreadTotal();
      $$('[data-filter="unread"]').forEach((b) => { b.textContent = `未读${u ? ` ${u}` : ''}`; });
    }
    function watchScroll() {
      const s = streamEl();
      if (s) s.addEventListener('scroll', () => { stick = s.scrollHeight - s.scrollTop - s.clientHeight < 40; }, { passive: true });
    }
    function fillMain({ swap = false, keepScroll = false } = {}) {
      const el = mainEl();
      if (!el) return;
      const old = streamEl();
      const top = old ? old.scrollTop : 0;
      const ta = $('.cbox textarea');
      const draft = ta && el.dataset.tid === (state.tid || '') ? { v: ta.value, on: root.activeElement === ta || doc.activeElement === ta } : null;
      const t = cur();
      const td = curData();
      el.dataset.view = state.view;
      el.dataset.tid = state.tid || '';
      if (state.view === 'home') el.innerHTML = homeHtml();
      else if (state.view === 'more') el.innerHTML = moreHtml();
      else if (!t) el.innerHTML = '';
      else el.innerHTML = `${headHtml(t)}${td ? bodyHtml(td) : '<div class="stream" id="stream"><p class="blank center">正在取这段对话…</p></div>'}${composerHtml(t)}`;
      if (swap) { el.classList.remove('swap'); void el.offsetWidth; el.classList.add('swap'); }
      const s = streamEl();
      if (s) {
        if (keepScroll) s.scrollTop = top;
        else if (state.view !== 'inbox' || (t && isDoc(t))) s.scrollTop = 0;
        else { stick = true; s.scrollTop = s.scrollHeight; }
        watchScroll();
      }
      if (draft && draft.v) {
        const next = $('.cbox textarea');
        if (next) { next.value = draft.v; grow(next); if (draft.on) next.focus(); }
      }
      if (td) td.messages.forEach((m) => { delete m.landing; delete m.justAdded; (m.myReplies || []).forEach((r) => { delete r.landing; }); });
      loadMedia();
    }
    // 只换对话内容，不动输入区，正在打的字不会丢
    function fillStream(keep) {
      const s = streamEl();
      const td = curData();
      if (!s || !td || state.view !== 'inbox') return fillMain({ keepScroll: keep });
      const top = s.scrollTop;
      const tmp = doc.createElement('div');
      tmp.innerHTML = bodyHtml(td);
      const next = tmp.firstElementChild;
      s.replaceWith(next);
      if (keep) next.scrollTop = top; else if (!isDoc(td)) next.scrollTop = next.scrollHeight;
      watchScroll();
      const head = $('.head-sub'); const t = cur();
      if (head && t) head.innerHTML = subHtml(t);
      td.messages.forEach((m) => { delete m.landing; delete m.justAdded; (m.myReplies || []).forEach((r) => { delete r.landing; }); });
      loadMedia();
      return undefined;
    }
    function applySkin() {
      pop.dataset.look = state.look; pop.dataset.pal = state.pal; pop.dataset.theme = state.theme; pop.dataset.act = state.act;
    }
    function render() {
      closeMenu();
      applySkin(); applyGeom();
      pop.innerHTML = shellHtml();
      fillToday(); fillList(); fillMain();
    }
    function flip(mutate) {
      const first = new Map($$('.row').map((r) => [r.dataset.id, r.getBoundingClientRect().top]));
      mutate();
      if (calm()) return;
      $$('.row').forEach((r) => {
        const f = first.get(r.dataset.id);
        if (f == null) { r.animate([{ opacity: 0, transform: 'translateY(-6px)' }, { opacity: 1, transform: 'none' }], { duration: 220, easing: 'ease-out' }); return; }
        const dy = f - r.getBoundingClientRect().top;
        if (Math.abs(dy) > 1) r.animate([{ transform: `translateY(${dy}px)` }, { transform: 'none' }], { duration: 300, easing: EASE });
      });
    }
    function toast(text, kind = 'ok') {
      $$('.toast').forEach((el) => el.remove());
      const el = doc.createElement('div');
      el.className = `toast ${kind}`; el.innerHTML = `${icon(kind === 'err' ? 'x' : 'check')}<span>${esc(text)}</span>`;
      pop.appendChild(el);
      setTimeout(() => el.classList.add('bye'), kind === 'err' ? 3600 : 1900);
      setTimeout(() => el.remove(), kind === 'err' ? 3900 : 2200);
    }
    const grow = (ta) => { ta.closest('.cbox').classList.toggle('has', !!ta.value.trim()); ta.style.height = '28px'; ta.style.height = `${Math.min(96, ta.scrollHeight)}px`; };

    /* ───────── 状态变更 ───────── */
    function markReadLocal(t) {
      if (!t || !t.unread) return false;
      data.counts = { ...data.counts, unread: Math.max(0, unreadTotal() - t.unread) };
      t.unread = 0;
      const td = data.cache.get(t.id);
      if (td) td.messages.forEach((m) => { m.unread = false; });
      if (opts.onCounts) opts.onCounts(data.counts);
      return true;
    }
    async function openThread(id, { around = '', read = true } = {}) {
      const t = byId(id);
      if (!t) return false;
      state.tid = id; state.view = 'inbox'; state.picked.clear(); state.taskIdx = -1;
      if (state.who === 'xn' && t.kind !== 'group') state.who = 'me';
      const had = data.cache.has(id);
      const wasUnread = read && markReadLocal(t);
      fillToday(); fillList();
      fillMain({ swap: true });
      const row = $('.row.sel'); if (row) row.scrollIntoView({ block: 'nearest' });
      if (wasUnread) call('thread_ack', { id }).then((r) => { if (r.ok) setCounts(r.counts); });
      const fresh = await loadThread(id, around ? { around } : {});
      if (state.tid !== id || disposed) return true;
      if (!fresh) { if (!had) { const s = streamEl(); if (s) s.innerHTML = '<p class="blank center">这段对话取不到了，可能已经归档。</p>'; } return false; }
      const before = had ? JSON.stringify(data.cache.get(id).messages) : '';
      if (wasUnread) fresh.messages.forEach((m) => { m.unread = false; });
      data.cache.set(id, fresh);
      if (JSON.stringify(fresh.messages) !== before) fillStream(false);
      return true;
    }
    async function goHome({ swap = true } = {}) {
      state.view = 'home'; state.tid = null; state.picked.clear();
      fillToday(); fillList();
      fillMain({ swap });
      if (await loadToday()) { if (state.view === 'home') fillMain({ keepScroll: true }); fillToday(); }
    }
    async function showMore(tab) {
      state.view = 'more'; state.moreTab = tab || state.moreTab; state.tid = null; state.picked.clear();
      state.acct = null; state.flow = null;
      fillToday(); fillList();
      fillMain({ swap: true });
      const jobs = state.moreTab === 'log' ? [loadToday()] : state.moreTab === 'watch'
        ? [call('watcher_config').then((r) => { if (r.ok) { data.rules = r.rules || {}; data.persona = r.persona || ''; } }),
          call('feedback_list', { status: 'open' }).then((r) => { if (r.ok) data.feedback = r.items || []; }),
          call('health').then((r) => { if (r.ok) data.health = r; }), loadToday('today')]
        : [call('health').then((r) => { if (r.ok) data.health = r; }), call('shortcuts').then((r) => { if (r.ok) data.shortcuts = r.shortcuts || []; })];
      const tabNow = state.moreTab;
      await Promise.all(jobs);
      if (state.view === 'more' && state.moreTab === tabNow && !disposed) fillMain({ keepScroll: true });
    }
    function moveCursor(step) {
      const list = visibleThreads();
      if (!list.length) return;
      const at = state.view === 'inbox' ? list.findIndex((t) => t.id === state.tid) : -1;
      const next = at + step;
      if (next < 0) { if (state.view !== 'home') goHome(); return; }
      openThread(list[Math.min(list.length - 1, next)].id);
    }

    /* 有新消息、别处改了状态时的静默刷新：内容没变就不重画 */
    let refreshTimer = 0;
    let refreshing = false;
    function scheduleRefresh(delay = 350) {
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(refresh, delay);
    }
    async function refresh() {
      if (disposed || !state.open) { data.stale = true; return; }
      if (refreshing) { scheduleRefresh(500); return; }
      refreshing = true;
      try {
        const before = JSON.stringify(data.threads);
        const wasLoaded = data.loaded;
        const ok = await loadThreads();
        data.loaded = true; data.stale = false;
        if (!ok || !wasLoaded || JSON.stringify(data.threads) !== before) {
          if ($('#list')) { if (wasLoaded && ok) flip(() => fillList()); else fillList(); }
        }
        fillToday();
        if (state.view === 'home') {
          if (await loadToday()) { if (state.view === 'home') fillMain({ keepScroll: true }); fillToday(); }
        } else if (state.view === 'inbox' && state.tid) {
          const id = state.tid;
          const old = data.cache.get(id);
          const t = byId(id);
          if (!t) { goHome(); return; }
          const limit = old ? Math.max(60, old.messages.length) : 60;
          const fresh = old && old.newer > 0 ? null : await loadThread(id, { limit });
          if (fresh && state.tid === id && state.view === 'inbox') {
            const seen = new Set((old ? old.messages : []).map((m) => m.uid));
            const oldMap = new Map((old ? old.messages : []).map((m) => [m.uid, m]));
            let arrived = false;
            fresh.messages.forEach((m) => {
              const o = oldMap.get(m.uid);
              if (o && o.opened) m.opened = true;
              if (old && !seen.has(m.uid)) { m.landing = true; arrived = true; }
              else if (o && m.botReply && !o.botReply) arrived = true;
            });
            // 正开着这段对话，新到的消息算已读
            if (t.unread) { fresh.messages.forEach((m) => { m.unread = false; }); markReadLocal(t); fillList(); call('thread_ack', { id }).then((r) => { if (r.ok) setCounts(r.counts); }); }
            const strip = (list) => JSON.stringify(list, (k, v) => (k === 'landing' || k === 'opened' || k === 'justAdded' ? undefined : v));
            const changed = !old || strip(fresh.messages) !== strip(old.messages);
            data.cache.set(id, fresh);
            if (changed) fillStream(!(arrived && stick));
          }
        }
      } finally { refreshing = false; }
    }

    /* ───────── 待办 ───────── */
    function todoEverywhere(uid, fn) {
      Object.values(data.today).forEach((d) => [...(d.todos || []), ...(d.carry || [])].forEach((t) => { if (t.uid === uid) fn(t); }));
      data.cache.forEach((td) => td.messages.forEach((m) => { if (m.uid === uid) fn(m, true); }));
    }
    function refreshHome() { if (state.view === 'home') fillMain({ keepScroll: true }); fillToday(); }
    async function checkTodo(uid) {
      const m = homeModel();
      const td = m && m.all.find((t) => t.uid === uid);
      if (!td) return;
      const done = !td.done;
      todoEverywhere(uid, (x, isMsg) => { if (isMsg) x.todoDone = done; else { x.done = done; x.done_ts = done ? nowTs() : 0; } });
      data.counts = { ...data.counts, todos_open: Math.max(0, openTodoCount() + (done ? -1 : 1)) };
      data.threads.forEach((t) => { if (t.id === td.thread_id) t.tasks = Math.max(0, (t.tasks || 0) + (done ? -1 : 1)); });
      const el = $(`.todo[data-todo="${cssEsc(uid)}"]`);
      call('todo_done', { uids: [uid], done }).then((r) => { if (r.ok) setCounts(r.counts); else { toast(r.error || '没存上，稍后再试', 'err'); scheduleRefresh(0); } });
      if (!done || !el || calm()) { refreshHome(); return; }
      el.classList.add('done', 'going');
      const n = $('[data-todo-n]');
      if (n) { n.textContent = Math.max(0, m.open.length - 1); n.classList.add('bump'); }
      fillToday(true);
      setTimeout(() => {
        if (!el.isConnected) return;
        if (state.showDone) { refreshHome(); return; }
        el.style.overflow = 'hidden';
        const h = el.offsetHeight;
        el.animate([{ height: `${h}px`, opacity: 1 }, { height: '0px', opacity: 0, paddingTop: 0, paddingBottom: 0, marginTop: 0, marginBottom: 0 }], { duration: 260, easing: 'cubic-bezier(.4,0,.2,1)', fill: 'forwards' }).onfinish = () => refreshHome();
      }, 520);
    }
    async function addTodo(msgs, note = '') {
      const fresh = msgs.filter((m) => !m.todo);
      if (!fresh.length) { toast('这条已经在待办里了'); return; }
      const res = await call('todo', { uids: fresh.map((m) => m.uid), ...(note ? { note } : {}) });
      if (!res.ok) { toast(res.error || '没记上，稍后再试', 'err'); return; }
      fresh.forEach((m) => { m.todo = true; m.todoDone = false; m.justAdded = true; });
      const t = cur(); if (t) t.tasks = (t.tasks || 0) + fresh.length;
      setCounts(res.counts);
      data.today = {};
      fillStream(true);
      fillToday(true);
      toast(note ? '整段对话已记入待办，在「今天」里' : fresh.length > 1 ? `${fresh.length} 条已记入待办，在「今天」里` : '已记入待办，在「今天」里');
    }

    /* ───────── 新会话 ───────── */
    function msgBlock(t, m, files) {
      const body = m.text || (m.card ? `${m.card.title}\n${m.card.body}` : '') || (m.file ? `[文件] ${m.file.name}` : '') || (m.video ? `[视频] ${m.video.name}` : '') || ((m.images || []).length ? '[图片]' : '');
      return [
        `- 来源：${m.channel || t.title}`,
        `- 发件人：${m.from.name}${isDoc(t) && m.from.id ? ` <${m.from.id}>` : ''}`,
        `- 时间：${mailTime(m.ts)}`,
        `- UID：${m.uid}`,
        ...(m.subject ? [`- 主题：${m.subject}`] : []),
        ...(m.botReply ? [`- ${AN()}此前自动回复：${m.botReply.text}`] : []),
        '', '正文：', String(body).slice(0, 3000),
        ...((m.images || []).length ? ['', ...(files && files.length
          ? [`图片（已存到本机，共 ${files.length} 张，用读文件的工具直接打开看）：`, ...files.map((f) => `- ${f}`)]
          : [`这条消息带 ${(m.images || []).length} 张图片，没能下载到本机，处理时请说明看不到图片。`])] : []),
      ].join('\n');
    }
    async function startSession({ title, prompt, uids }) {
      if (!opts.startSession) { toast('这里开不了新会话', 'err'); return { ok: false }; }
      toast('正在新建会话…');
      const res = await opts.startSession({ title, prompt, uids: uids || [] }).catch((err) => ({ ok: false, error: String(err && err.message || err) }));
      if (res && res.ok) { if (res.message) toast(res.message); scheduleRefresh(600); }
      else toast((res && res.error) || '新建会话失败', 'err');
      return res || { ok: false };
    }
    async function sessionForMsgs(msgs, flow, t = curData()) {
      if (!t || !msgs.length) return undefined;
      let files = {};
      if (msgs.some((m) => (m.images || []).length)) {
        toast('正在把图片存到本机…');
        const res = await call('media_ensure', { uids: msgs.map((m) => m.uid) }).catch(() => null);
        if (res && res.ok) files = res.files || {};
      }
      const lead = flow ? flow.prompt : (msgs.length > 1 ? SESSION_LEAD.replace('这条', `这 ${msgs.length} 条`) : SESSION_LEAD);
      const who = msgs[0].from.name;
      const title = flow ? `${flow.label}：${who}` : `处理消息：${who}${msgs[0].subject ? ` · ${msgs[0].subject.slice(0, 16)}` : ''}`;
      return startSession({ title, prompt: [lead, '', msgs.map((m) => msgBlock(t, m, files[m.uid])).join('\n\n---\n\n')].join('\n'), uids: msgs.map((m) => m.uid) });
    }
    function sessionForThread(flow) {
      const t = curData();
      if (!t) return undefined;
      const real = t.messages.filter((m) => m.from.kind !== 'system');
      if (isDoc(t) || real.length === 1) return sessionForMsgs(real.slice(-6), flow);
      const lines = [];
      let size = 0;
      for (const m of real.slice(-40).reverse()) {
        const body = plain(m.text) || (m.card ? `[卡片] ${m.card.title}` : m.file ? `[文件] ${m.file.name}` : m.video ? `[视频] ${m.video.name}` : '[图片]');
        const line = `[${mailTime(m.ts)}] ${m.from.kind === 'assistant' ? `${AN()}` : m.from.name}：${body.slice(0, 600)}`;
        const extra = [m.botReply ? `    ${AN()}代回：${plain(m.botReply.text).slice(0, 300)}` : '', ...(m.myReplies || []).map((r) => `    我回复：${plain(r.text).slice(0, 300)}`)].filter(Boolean);
        size += line.length + extra.join('').length;
        if (size > 6000 && lines.length) break;
        lines.unshift(line, ...extra);
      }
      const last = real[real.length - 1];
      const prompt = [flow ? flow.prompt : THREAD_LEAD, '', `- 来源：${t.kind === 'group' ? `飞书群「${t.title}」` : `和 ${t.title} 的飞书私聊`}`, `- 最新一条的 UID：${last.uid}`, '', '最近的对话：', ...lines].join('\n');
      return startSession({ title: flow ? `${flow.label}：${t.title}` : `处理对话：${t.title}`, prompt, uids: [last.uid] });
    }

    // 待办条目显示的事项和说明：助手起的标题优先，其次拆它记下的那句话，手动加的用备注或原文开头
    const todoText = (t) => (t.title ? { ask: t.title, ctx: t.task } : t.by === 'xn' ? splitTask(t.task) : { ask: t.note || plain(t.text).slice(0, 40) || '处理这条消息', ctx: '' });

    /* ───────── 悬停看全文 ─────────
       总览页的条目为了省地方只显示一行。鼠标停在条目上一会儿，旁边浮出完整内容：
       事项全文、助手的说明、原消息。它不挡鼠标，移开、点击、滚动就收起。 */
    let peekEl = null; let peekTimer = 0; let peekFor = null;
    function closePeek() {
      clearTimeout(peekTimer); peekTimer = 0; peekFor = null;
      if (peekEl) { peekEl.remove(); peekEl = null; }
    }
    function peekHtml(kind, uid) {
      let title = ''; let note = ''; let full = ''; let who = ''; let ts = 0;
      if (kind === 'todo') {
        const t = todoByUid(uid); if (!t) return '';
        const p = todoText(t); title = p.ask || ''; note = p.ctx || ''; full = t.full || ''; ts = t.ts;
        who = [t.sender && t.sender.name, t.thread_title].filter((v, i, a) => v && a.indexOf(v) === i).join(' · ');
      } else {
        let x = null; Object.values(data.today).forEach((d) => (d.maybe || []).forEach((m) => { if (m.uid === uid) x = m; }));
        if (!x) return '';
        title = x.text || ''; note = x.why || ''; full = x.full || ''; ts = x.ts;
        who = [x.sender && x.sender.name, x.thread_title].filter((v, i, a) => v && a.indexOf(v) === i).join(' · ');
      }
      const same = (a, b) => plain(a).replace(/\s+/g, '') === plain(b).replace(/\s+/g, '');
      return `<div class="peek-t">${esc(title)}</div>
        <div class="peek-who">${esc(who)}${ts ? `<time>${mailTime(ts)}</time>` : ''}</div>
        ${note && !same(note, title) ? `<div class="peek-sec"><b>${esc(AN())}的说明</b><p>${esc(note)}</p></div>` : ''}
        ${full && !same(full, title) ? `<div class="peek-sec"><b>原消息</b><p>${esc(plain(full))}${full.length >= 1200 ? '…' : ''}</p></div>` : ''}
        <div class="peek-foot">点击回到原消息 · 右键更多操作</div>`;
    }
    function openPeek(target) {
      const html = peekHtml(target.dataset.peek, target.dataset.jump);
      if (!html || menuEl) return;
      if (peekEl) peekEl.remove();
      peekEl = doc.createElement('div');
      peekEl.className = 'peek';
      peekEl.innerHTML = html;
      pop.appendChild(peekEl);
      // 右边放得下就贴在条目右边，放不下看左边，再不行放到条目下方或上方
      const pr = pop.getBoundingClientRect(); const r = target.closest('.todo, .mb').getBoundingClientRect();
      const w = peekEl.offsetWidth; const h = peekEl.offsetHeight; const W = pop.clientWidth; const H = pop.clientHeight;
      let x; let y;
      if (r.right - pr.left + 10 + w <= W - 8) { x = r.right - pr.left + 10; y = r.top - pr.top; }
      else if (r.left - pr.left - 10 - w >= 8) { x = r.left - pr.left - 10 - w; y = r.top - pr.top; }
      else { x = r.left - pr.left + 44; y = r.bottom - pr.top + 6; if (y + h > H - 8) y = r.top - pr.top - h - 6; }
      peekEl.style.left = `${Math.max(8, Math.min(W - w - 8, x))}px`;
      peekEl.style.top = `${Math.max(8, Math.min(H - h - 8, y))}px`;
    }
    pop.addEventListener('mouseover', (e) => {
      const target = e.target.closest && e.target.closest('[data-peek]');
      if (target === peekFor) return;
      closePeek();
      if (!target) return;
      peekFor = target;
      peekTimer = setTimeout(() => { if (peekFor === target && target.isConnected) openPeek(target); }, 380);
    });
    pop.addEventListener('mouseleave', closePeek);
    pop.addEventListener('mousedown', closePeek, true);
    pop.addEventListener('wheel', closePeek, { passive: true, capture: true });

    /* ───────── 菜单 ───────── */
    function closeMenu() {
      if (!menuEl) return;
      menuEl.remove(); menuEl = null;
      $$('.menu-on').forEach((el) => el.classList.remove('menu-on'));
      $$('[aria-expanded="true"]').forEach((el) => { if (!el.classList.contains('done-btn')) el.setAttribute('aria-expanded', 'false'); });
    }
    function place(el, at, prefer = 'below') {
      pop.appendChild(el);
      const pr = pop.getBoundingClientRect();
      const w = el.offsetWidth; const h = el.offsetHeight;
      const W = pop.clientWidth; const H = pop.clientHeight;
      let x; let y;
      if (at instanceof win.Element) {
        const r = at.getBoundingClientRect();
        x = prefer === 'left' ? r.right - pr.left - w : r.left - pr.left;
        y = r.bottom - pr.top + 4;
        if (y + h > H - 8) y = r.top - pr.top - h - 4;
      } else { x = at.x - pr.left; y = at.y - pr.top; if (y + h > H - 8) y -= h; }
      el.style.left = `${Math.max(8, Math.min(W - w - 8, x))}px`; el.style.top = `${Math.max(8, Math.min(H - h - 8, y))}px`;
    }
    function itemsHtml(items) {
      return items.map((it) => (it.sep ? '<div class="menu-sep"></div>' : it.cap ? `<div class="menu-cap">${it.cap}</div>`
        : `<button data-do="${esc(it.do)}" type="button">${it.av || (it.icon ? icon(it.icon) : '')}<span>${esc(it.label)}</span>${it.tick ? `<span class="tick">${icon('check')}</span>` : ''}${it.kbd ? `<kbd>${it.kbd}</kbd>` : ''}</button>`)).join('');
    }
    function openMenu(items, at, { prefer, ctx, cls = '', html } = {}) {
      closeMenu();
      menuEl = doc.createElement('div');
      menuEl.className = `menu ${cls}`;
      menuEl.innerHTML = html || itemsHtml(items);
      menuEl.ctx = ctx || {};
      place(menuEl, at, prefer);
      if (at instanceof win.Element) at.setAttribute('aria-expanded', 'true');
    }
    function ensureFlows() {
      if (data.shortcuts) return;
      data.shortcuts = [];
      call('shortcuts').then((r) => { if (r.ok) data.shortcuts = r.shortcuts || []; });
    }
    const flowItems = (scope) => (flows().length ? [{ cap: '快捷工作流' }, ...flows().map((f) => ({ label: f.label, icon: 'bolt', do: `${scope}:flow:${f.id}` }))] : []);
    const msgMenu = () => [
      { label: '转待办', icon: 'todo', do: 'm:todo' }, { label: '针对这条开新会话', icon: 'session', do: 'm:session' }, { label: '多选，一起处理', icon: 'pick', do: 'm:pick' }, { sep: 1 },
      ...flowItems('m'), ...(flows().length ? [{ sep: 1 }] : []), { label: `${AN()}处置与纠偏`, icon: 'pencil', do: 'm:fix' },
    ];
    const threadMenu = () => [
      { label: '归档', icon: 'archive', do: 't:archive', kbd: 'E' }, { label: '标为未读', icon: 'dot', do: 't:unread' },
    ];
    const todoMenu = (td) => [
      { label: '开新会话处理', icon: 'session', do: 'td:session' }, ...(flows().length ? [{ sep: 1 }] : []), ...flowItems('td'),
      { sep: 1 }, { label: '回到原消息', icon: 'back', do: 'td:jump' }, { label: td.done ? '改回未完成' : '标为完成', icon: 'todo', do: 'td:done' },
    ];
    const inboxMenu = () => [
      { label: `${AN()}经手`, av: XN(), do: 'more:log' }, { label: `${AN()}值守`, icon: 'pencil', do: 'more:watch' }, { label: '邮箱与工作流', icon: 'mail', do: 'more:setup' },
      { sep: 1 }, { label: '立即同步', icon: 'sync', do: 'sync' },
    ];
    function fixHtml(m) {
      const what = (TRIAGE[m.triage] || '').replace(/助手/g, AN()) || `这条到达时${AN()}还没有处置记录`;
      return `<div class="fix"><div class="fix-row">${XN()}<div><div class="fix-what">${what}</div>${m.reason ? `<div class="fix-why">${esc(m.reason)}</div>` : ''}</div></div>
        <select class="fix-kind">${FIX_KINDS.map(([k, l]) => `<option value="${k}">${l}</option>`).join('')}</select>
        <textarea placeholder="它本该怎么处理这条"></textarea>
        <div class="fix-foot"><button class="btn plain" data-do="menu:close" type="button">取消</button><button class="btn solid" data-do="fix:save" type="button">记入纠偏</button></div></div>`;
    }
    function openCmdk() {
      const t = cur();
      const inThread = t && state.view === 'inbox';
      const items = [];
      if (state.picked.size) items.push({ cap: `选中的 ${state.picked.size} 条消息` }, { label: '转待办', icon: 'todo', do: 'p:todo' }, { label: '开新会话', icon: 'session', do: 'p:session' }, ...flows().map((f) => ({ label: f.label, icon: 'bolt', do: `p:flow:${f.id}` })));
      if (inThread) items.push({ cap: esc(t.title) }, ...threadMenu());
      items.push({ cap: '收件箱' }, { label: '回到今天', av: XN(), do: 'home' }, ...inboxMenu().filter((i) => !i.sep));
      closeMenu();
      menuEl = doc.createElement('div');
      menuEl.className = 'menu cmdk';
      menuEl.items = items;
      menuEl.ctx = {};
      menuEl.innerHTML = `<label class="search">${icon('search')}<input id="cmdq" type="text" placeholder="搜索动作" autocomplete="off" /></label><div class="cmdk-list">${itemsHtml(items)}</div>`;
      pop.appendChild(menuEl);
      const first = $('button[data-do]', menuEl); if (first) first.classList.add('on');
      $('#cmdq', menuEl).focus();
    }
    function filterCmdk(q) {
      const list = $('.cmdk-list', menuEl);
      const kw = q.trim().toLowerCase();
      const items = menuEl.items.filter((it) => !it.cap && !it.sep && (!kw || it.label.toLowerCase().includes(kw)));
      list.innerHTML = kw ? (items.length ? itemsHtml(items) : '<div class="menu-cap">没有这个动作</div>') : itemsHtml(menuEl.items);
      const first = $('button[data-do]', list); if (first) first.classList.add('on');
    }

    /* ───────── 动作 ───────── */
    // 主页的待办条目：取到它对应的那条消息，再按单条消息开新会话
    async function sessionForTodo(td, flow) {
      const th = await loadThread(td.thread_id, { around: td.uid });
      const m = th && th.messages.find((x) => x.uid === td.uid);
      if (!m) return toast('原消息取不到了，可能已经归档', 'err');
      return sessionForMsgs([m], flow, th);
    }
    const todoByUid = (uid) => { let hit = null; Object.values(data.today).forEach((d) => [...(d.todos || []), ...(d.carry || [])].forEach((x) => { if (x.uid === uid) hit = x; })); return hit; };
    const msgByUid = (uid) => { const t = curData(); return t ? t.messages.find((m) => m.uid === uid) : null; };
    const pickedMsgs = () => [...state.picked].map(msgByUid).filter(Boolean);
    async function send() {
      const ta = $('.cbox textarea');
      const t = cur(); const td = curData();
      if (!ta || !t || !td || state.busy.send) return;
      const text = ta.value.trim();
      if (!text) return;
      const pickedOne = state.picked.size === 1;
      const target = pickedOne ? [...state.picked][0] : td.reply_uid;
      const errEl = $('.send-err');
      if (!target) { if (errEl) { errEl.textContent = '这段对话里没有可以回复的消息'; errEl.hidden = false; } return; }
      const asXn = (state.who === 'xn' && t.kind === 'group') || t.with_bot;
      state.busy.send = true;
      const box = ta.closest('.cbox'); box.classList.add('sending'); ta.disabled = true;
      if (errEl) errEl.hidden = true;
      const res = await call('reply', { uid: target, body: text, identity: asXn ? 'bot' : 'user', quote: pickedOne });
      state.busy.send = false;
      if (!ta.isConnected) { if (!res.ok) toast(res.error || '没发出去', 'err'); return; }
      box.classList.remove('sending'); ta.disabled = false;
      if (!res.ok) { if (errEl) { errEl.textContent = res.error || '没发出去，稍后再试'; errEl.hidden = false; } ta.focus(); return; }
      ta.value = ''; grow(ta);
      const m = td.messages.find((x) => x.uid === target);
      if (m) {
        const sentAs = res.identity || (asXn ? 'bot' : 'user');
        if (sentAs === 'bot' && !m.botReply) m.botReply = { text, ts: nowTs() };
        else (m.myReplies ||= []).push({ text, ts: nowTs(), landing: true });
        m.landing = sentAs === 'bot';
      }
      state.picked.clear();
      fillStream(false);
      $$('.pickbar').forEach((el) => el.remove());
      ta.focus();
      scheduleRefresh(500);
    }
    // 图片没有预留高度，加载完会把目标消息往下挤，所以在一小段时间里跟着重新居中
    function centerOn(uid, smooth) {
      const el = $(`.msg[data-uid="${cssEsc(uid)}"]`);
      const s = streamEl();
      if (!el || !s) return null;
      const er = el.getBoundingClientRect(); const sr = s.getBoundingClientRect();
      const y = Math.max(0, s.scrollTop + (er.top - sr.top) - (s.clientHeight - er.height) / 2);
      if (smooth) s.scrollTo({ top: y, behavior: 'smooth' }); else s.scrollTop = y;
      return el;
    }
    function focusMsg(uid, smooth) {
      stick = false;
      const m = msgByUid(uid);
      if (m && !m.opened && $(`.msg.folded[data-uid="${cssEsc(uid)}"]`)) { m.opened = true; fillStream(true); }
      const el = centerOn(uid, smooth);
      if (!el) return;
      focus = { uid, until: win.performance.now() + 1500 };
      el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
    }
    function nextTask() {
      const td = curData();
      if (!td) return;
      const tasks = td.messages.filter((m) => m.todo && !m.todoDone);
      if (!tasks.length) { toast('待办对应的消息在更早的记录里，先点「更早的」'); return; }
      state.taskIdx = (state.taskIdx + 1) % tasks.length;
      const link = $('.tasks-link span');
      if (link) link.textContent = `第 ${state.taskIdx + 1} 件${tasks.length > 1 ? '，看下一件' : ''}`;
      focusMsg(tasks[state.taskIdx].uid, true);
    }
    async function jumpTo(uid, tid) {
      if (!byId(tid)) { toast('这条已经不在收件箱里了'); return; }
      await openThread(tid, { around: uid });
      win.requestAnimationFrame(() => focusMsg(uid, false));
    }
    async function loadOlder() {
      const td = curData();
      if (!td || !td.messages.length || state.busy.older) return;
      state.busy.older = true;
      const more = await loadThread(td.id, { before: td.messages[0].ts, limit: 60 });
      state.busy.older = false;
      if (!more || state.tid !== td.id) return;
      const have = new Set(td.messages.map((m) => m.uid));
      td.messages = more.messages.filter((m) => !have.has(m.uid)).concat(td.messages);
      td.older = more.older;
      const s = streamEl();
      const gap = s ? s.scrollHeight - s.scrollTop : 0;
      fillStream(true);
      const s2 = streamEl(); if (s2) s2.scrollTop = s2.scrollHeight - gap;
    }
    async function saveRules(next, done) {
      const res = await call('save_watcher_config', { rules: next });
      if (!res.ok) { toast(res.error || '没存上', 'err'); return; }
      data.rules = next;
      fillMain({ keepScroll: true });
      toast(done);
    }
    const cloneRules = () => { const next = JSON.parse(JSON.stringify(data.rules || {})); next.prefilter_rules = next.prefilter_rules || []; return next; };
    const formData = (form) => Object.fromEntries([...new win.FormData(form)].map(([k, v]) => [k, String(v).trim()]));
    function acctPayload(form) {
      const f = formData(form);
      const p = ((data.health || {}).providers || {})[f.provider] || {};
      return { id: (state.acct && state.acct.id) || '', provider: f.provider, label: f.label || p.label || f.provider, email: f.email, password: f.password,
        imap_host: f.imap_host, imap_port: p.imap_port || 993, smtp_host: f.smtp_host, smtp_port: p.smtp_port || 465, enabled: true };
    }
    const formMsg = (form, text, bad) => { const el = $('.f-msg', form); if (el) { el.textContent = text; el.hidden = !text; el.classList.toggle('bad', !!bad); } };

    async function run(action, ctx = {}) {
      const t = cur();
      const [scope, verb, arg] = action.split(':');
      const target = scope === 'p' ? pickedMsgs() : ctx.msg ? [ctx.msg] : [];
      if (action === 'menu:close') return closeMenu();
      if (action === 'cmdk') return openCmdk();
      if (action === 'back' || action === 'home') { closeMenu(); return goHome(); }
      if (action === 'send') return send();
      if (action === 'tasks') return nextTask();
      if (action === 'older') return loadOlder();
      if (action === 'latest') { data.cache.delete(state.tid); return openThread(state.tid, { read: false }); }
      if (action === 'reload') { state.error = ''; data.loaded = false; fillList(); return refresh(); }
      if (action === 'todo:done') { state.showDone = !state.showDone; return refreshHome(); }
      if (scope === 'mb') {
        const arg = action.split(':').slice(2).join(':');
        const res = verb === 'todo' ? await call('todo', { uids: [arg] }) : await call('triage', { uids: [arg], triage: 'dismissed' });
        if (!res.ok) return toast(res.error || '没改成，稍后再试', 'err');
        setCounts(res.counts);
        Object.values(data.today).forEach((d) => { if (d && d.maybe) d.maybe = d.maybe.filter((x) => x.uid !== arg); });
        refreshHome();
        if (await loadToday()) refreshHome();
        return toast(verb === 'todo' ? '已转成待办' : '已标成不用管');
      }
      if (action === 'briefs:more') { state.allBriefs = true; return fillMain({ keepScroll: true }); }
      if (action === 'search:on') { state.searching = true; render(); const q = $('#q'); if (q) q.focus(); return undefined; }
      if (action === 'search:off') { state.searching = false; state.query = ''; state.hits = null; render(); pop.focus(); return undefined; }
      if (action === 'sync') {
        closeMenu(); toast('正在同步…');
        const res = await call('sync');
        if (!res.ok) return toast(res.error || '同步失败', 'err');
        setCounts(res.counts); scheduleRefresh(0);
        return toast('已同步');
      }
      if (scope === 'more') { closeMenu(); return showMore(verb); }
      if (scope === 'who') { state.who = verb; closeMenu(); const b = $('.who'); if (b) b.outerHTML = cboxHtml(t).match(/<button class="who"[\s\S]*?<\/button>/)[0]; const ta = $('.cbox textarea'); if (ta) ta.focus(); return undefined; }
      if (action === 'fix:save') {
        const text = $('textarea', menuEl).value.trim();
        const m = menuEl.ctx.msg;
        if (!text) { $('textarea', menuEl).focus(); return undefined; }
        const res = await call('feedback_add', { uid: m.uid, kind: $('.fix-kind', menuEl).value, expected: text });
        if (!res.ok) return toast(res.error || '没记上', 'err');
        data.feedback = null;
        closeMenu();
        return toast('已记入纠偏，改规则时会带上这条');
      }
      if (scope === 'td') {
        const td = ctx.todo; closeMenu();
        if (!td) return undefined;
        if (verb === 'jump') return jumpTo(td.uid, td.thread_id);
        if (verb === 'done') return checkTodo(td.uid);
        return sessionForTodo(td, verb === 'flow' ? flows().find((f) => f.id === arg) : undefined);
      }
      if (scope === 'm' || scope === 'p') {
        if (verb === 'pick') { closeMenu(); if (target.length) state.picked.add(target[0].uid); return fillMain({ keepScroll: true }); }
        if (verb === 'clear') { state.picked.clear(); return fillMain({ keepScroll: true }); }
        if (!target.length) return undefined;
        if (verb === 'fix') { const anchor = ctx.anchor || $(`.msg[data-uid="${cssEsc(target[0].uid)}"] .bubble, .msg[data-uid="${cssEsc(target[0].uid)}"]`); return openMenu(null, anchor, { html: fixHtml(target[0]), ctx: { msg: target[0] } }); }
        closeMenu();
        if (verb === 'open') return opts.openSession(target[0].linked);
        if (verb === 'todo') await addTodo(target);
        else if (verb === 'session') await sessionForMsgs(target);
        else if (verb === 'flow') await sessionForMsgs(target, flows().find((f) => f.id === arg));
        if (scope === 'p') { state.picked.clear(); fillMain({ keepScroll: true }); }
        return undefined;
      }
      if (scope === 't' && t) {
        closeMenu();
        const td = curData();
        if (verb === 'session') return sessionForThread();
        if (verb === 'flow') return sessionForThread(flows().find((f) => f.id === arg));
        if (verb === 'todo') {
          if (!td || !td.messages.length) return undefined;
          const last = td.messages[td.messages.length - 1];
          return addTodo([last], `处理「${isDoc(t) ? t.title : `${t.title}`}」这段对话`);
        }
        if (verb === 'unread') {
          const res = await call('thread_ack', { id: t.id, acked: false });
          if (!res.ok) return toast(res.error || '没标上', 'err');
          t.unread = 1; setCounts(res.counts); fillList(); fillToday();
          return undefined;
        }
        if (verb === 'archive') {
          const list = visibleThreads();
          const i = list.findIndex((x) => x.id === t.id);
          const next = list[i + 1] || list[i - 1];
          const res = await call('thread_archive', { id: t.id });
          if (!res.ok) return toast(res.error || '没归档成', 'err');
          setCounts(res.counts);
          data.threads.splice(data.threads.indexOf(t), 1);
          data.cache.delete(t.id);
          data.today = {};
          flip(() => fillList());
          if (next) openThread(next.id, { read: false }); else goHome();
          return toast('已归档');
        }
      }
      if (action === 'digest:hand') {
        const d = data.today[state.period];
        if (!d || state.busy.hand) return undefined;
        const label = d.period === 'week' ? '本周周报' : '今日日报';
        state.busy.hand = true;
        const res = await startSession({
          title: `消息${label}整理`,
          prompt: [
            `下面是从本地收件箱汇总出来的${label}数据，请帮我提炼需要优先跟进的事项，并询问我是否需要写入${d.period === 'week' ? '本周周结' : '今日日结'}或本周计划：`,
            '', d.markdown || '',
            ...(d.unjudged_total && d.profile ? ['',
              `另外，群里没有提到我的消息有 ${d.unjudged_total} 条，值守时没有逐条判定。请运行下面的命令读出来，结合你了解的我的职责和在做的项目，总结哪些内容我需要关注（没有就直说没有）：`,
              `python3 "${d.profile.cli}" unjudged --period ${d.period === 'week' ? 'week' : 'today'}`,
              `其中值得我亲自看一眼的，用 \`python3 "${d.profile.cli}" flag <uid> --note 一句理由\` 标成「可能与你有关」，它们会出现在收件箱主页。`,
              `整理完后运行 \`python3 "${d.profile.cli}" log-action --kind digest --title "整理了${label}"\`，记到经手记录里。`] : []),
          ].join('\n'),
        });
        state.busy.hand = false;
        if (res.ok) state.handed[d.period] = true;
        if (state.view === 'home') fillMain({ keepScroll: true });
        return undefined;
      }
      if (action === 'gmail:sync') {
        return startSession({ title: '同步 Gmail 到收件箱', prompt: '请按 tiny-inbox 技能说明，用 Gmail 只读工具拉取收件箱最新 15 封邮件（in:inbox），并通过 ~/.agent-inbox/api.json 里记的本机接口 /api/ingest/gmail 同步到本地收件箱。同步完用一句话告诉我新增了几封。' });
      }
      if (scope === 'rule') {
        const next = cloneRules();
        const i = Number(arg);
        if (!next.prefilter_rules[i]) return undefined;
        if (verb === 'del') { next.prefilter_rules.splice(i, 1); return saveRules(next, '已删掉这条规则'); }
        next.prefilter_rules[i].enabled = next.prefilter_rules[i].enabled === false;
        return saveRules(next, next.prefilter_rules[i].enabled ? '规则已启用' : '规则已停用');
      }
      if (action === 'persona:save') {
        const text = $('.persona').value;
        const res = await call('save_watcher_config', { persona: text });
        if (!res.ok) return toast(res.error || '没存上', 'err');
        data.persona = text;
        return toast('人格已保存，下一条消息起生效');
      }
      if (scope === 'fb') {
        if (verb === 'session') {
          const lines = (data.feedback || []).map((f) => `- #${f.id} [${f.kind}] ${f.sender_name}（${f.channel}）原话：「${f.original_text}」｜期望：${f.expected}`);
          return startSession({ title: `${AN()}飞书规则调优与原话重测`, prompt: `请根据下面收集到的${AN()}飞书值守原话纠偏记录，检查并修改 ~/.agent-inbox/persona.md 或 ~/.agent-inbox/rules.json，改完后按原话做一次空白上下文模拟实测，验证通过再汇报让我确认关闭：\n\n${lines.join('\n')}` });
        }
        const res = await call('feedback_resolve', { id: Number(arg), status: 'resolved' });
        if (!res.ok) return toast(res.error || '没标上', 'err');
        data.feedback = res.items || (data.feedback || []).filter((f) => f.id !== Number(arg));
        fillMain({ keepScroll: true });
        return toast('已标记通过');
      }
      if (scope === 'acct') {
        const h = data.health || {};
        const form = $('form[data-form="acct"]');
        if (verb === 'add') { const p = (h.providers || {}).gmail || {}; state.acct = { id: '', provider: 'gmail', label: p.label || 'Gmail', email: '', imap_host: p.imap_host || 'imap.gmail.com', smtp_host: p.smtp_host || 'smtp.gmail.com' }; }
        else if (verb === 'edit') state.acct = { ...((h.mail_accounts || []).find((a) => a.id === action.slice('acct:edit:'.length)) || {}) };
        else if (verb === 'cancel') state.acct = null;
        else if (verb === 'test' && form) {
          formMsg(form, '正在测试连接…');
          const res = await call('test_mail_account', acctPayload(form));
          return formMsg(form, res.ok ? (res.message || '连接成功') : (res.error || '连接失败'), !res.ok);
        } else if (verb === 'del' && state.acct && state.acct.id) {
          if (!ctx.sure) return openMenu([{ cap: `删除 ${esc(state.acct.email)}？已收到的邮件会留着` }, { label: '删除这个邮箱', icon: 'x', do: 'acct:del:sure' }], ctx.el || form, {});
          const res = await call('delete_mail_account', { id: state.acct.id });
          if (!res.ok) return toast(res.error || '没删掉', 'err');
          state.acct = null;
          const fresh = await call('health'); if (fresh.ok) data.health = fresh;
          toast('邮箱已删除');
        }
        return fillMain({ keepScroll: true });
      }
      if (scope === 'flow') {
        if (verb === 'add') state.flow = { id: '', label: '', prompt: '', skill: '' };
        else if (verb === 'edit') state.flow = { ...(flows().find((f) => f.id === action.slice('flow:edit:'.length)) || {}) };
        else if (verb === 'cancel') state.flow = null;
        else if (verb === 'del' && state.flow) {
          const res = await call('save_shortcuts', { shortcuts: flows().filter((f) => f.id !== state.flow.id) });
          if (!res.ok) return toast(res.error || '没删掉', 'err');
          data.shortcuts = res.shortcuts || []; state.flow = null;
          toast('已删除');
        }
        return fillMain({ keepScroll: true });
      }
      return undefined;
    }
    async function submitForm(form) {
      const kind = form.dataset.form;
      if (kind === 'rule') {
        const f = formData(form);
        const kws = f.kw.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
        if (!kws.length || !data.rules) { form.elements.kw.focus(); return; }
        const next = cloneRules();
        next.prefilter_rules.push({ id: `pf_${Date.now().toString(36)}`, name: `关键词规则：${kws.slice(0, 2).join('/')}`, enabled: true, match_keywords: kws, exact_match: false, action: f.action });
        await saveRules(next, '规则已生效');
      } else if (kind === 'acct') {
        formMsg(form, '正在保存…');
        const res = await call('save_mail_account', acctPayload(form));
        if (!res.ok) { formMsg(form, res.error || '保存失败', true); return; }
        state.acct = null;
        const fresh = await call('health'); if (fresh.ok) data.health = fresh;
        fillMain({ keepScroll: true });
        toast('已保存，后台开始轮询');
        call('sync');
      } else if (kind === 'flow') {
        const f = formData(form);
        const list = flows().map((x) => ({ ...x }));
        const at = list.findIndex((x) => x.id === state.flow.id);
        if (at >= 0) Object.assign(list[at], f); else list.push({ id: `sc_${Date.now().toString(36)}`, ...f });
        const res = await call('save_shortcuts', { shortcuts: list });
        if (!res.ok) { toast(res.error || '没存上', 'err'); return; }
        data.shortcuts = res.shortcuts || list; state.flow = null;
        fillMain({ keepScroll: true });
        toast('工作流已保存');
      }
    }

    /* ───────── 事件 ───────── */
    pop.addEventListener('click', (e) => {
      const inMenu = menuEl && menuEl.contains(e.target);
      if (!inMenu && menuEl && !e.target.closest('[data-menu]')) closeMenu();

      const shot = e.target.closest('.shot');
      if (shot) { const img = $('img', shot); if (img && img.getAttribute('src')) { $('img', lightbox).src = img.src; lightbox.hidden = false; } return undefined; }
      if (e.target.closest('a')) return undefined;

      const menuBtn = e.target.closest('[data-menu]');
      if (menuBtn) {
        if (menuBtn.getAttribute('aria-expanded') === 'true') return closeMenu();
        const kind = menuBtn.dataset.menu;
        const msgEl = menuBtn.closest('.msg');
        const msg = msgEl ? msgByUid(msgEl.dataset.uid) : null;
        if (kind === 'msg') { openMenu(msgMenu(), menuBtn, { prefer: 'left', ctx: { msg, anchor: menuBtn } }); msgEl.classList.add('menu-on'); }
        else if (kind === 'thread') openMenu(threadMenu(), menuBtn, { prefer: 'left' });
        else if (kind === 'inbox') openMenu(inboxMenu(), menuBtn);
        else if (kind === 'pflow') openMenu(flowItems('p').length ? flowItems('p') : [{ cap: '还没有快捷工作流，在「邮箱与工作流」里加' }], menuBtn);
        else if (kind === 'pfix') openMenu(null, menuBtn, { html: fixHtml(pickedMsgs()[0]), ctx: { msg: pickedMsgs()[0] } });
        else if (kind === 'who') openMenu([{ cap: '用谁的身份发到群里' }, { label: `${ON()} 本人`, do: 'who:me', tick: state.who === 'me' }, { label: `${AN()}`, av: XN(), do: 'who:xn', tick: state.who === 'xn' }], menuBtn);
        return undefined;
      }

      const check = e.target.closest('.todo-check');
      if (check) return checkTodo(check.closest('.todo').dataset.todo);
      const jump = e.target.closest('[data-jump]'); if (jump) return jumpTo(jump.dataset.jump, jump.dataset.tid);

      const doBtn = e.target.closest('[data-do]');
      if (doBtn) {
        const msgEl = doBtn.closest('.msg');
        const ctx = inMenu ? { ...menuEl.ctx } : { msg: msgEl ? msgByUid(msgEl.dataset.uid) : null, el: doBtn };
        let action = doBtn.dataset.do;
        if (action === 'acct:del:sure') { action = 'acct:del'; ctx.sure = true; closeMenu(); }
        run(action, ctx);
        return undefined;
      }
      const row = e.target.closest('.row');
      if (row) return openThread(row.dataset.id);
      const easeIn = (sel) => { const b = $(sel); if (b && !calm()) b.animate([{ opacity: 0, transform: 'translateY(8px)' }, { opacity: 1, transform: 'none' }], { duration: 220, easing: EASE }); };
      const tab = e.target.closest('[data-tab]'); if (tab) { if (state.moreTab !== tab.dataset.tab) showMore(tab.dataset.tab).then(() => easeIn('.more-body > div')); return undefined; }
      const period = e.target.closest('[data-period]');
      if (period) {
        if (state.period !== period.dataset.period) {
          state.period = period.dataset.period; state.allBriefs = false;
          const sel = state.view === 'more' ? '.more-body > div' : '.home-body';
          fillMain(); easeIn(sel);
          loadToday().then((changed) => { if (changed && (state.view === 'home' || state.view === 'more')) { fillMain({ keepScroll: true }); } });
        }
        return undefined;
      }
      const lk = e.target.closest('[data-logkind]'); if (lk) { state.logKind = lk.dataset.logkind; fillMain({ keepScroll: true }); return undefined; }
      const filter = e.target.closest('[data-filter]'); if (filter) { state.filter = filter.dataset.filter; $$('[data-filter]').forEach((b) => b.setAttribute('aria-pressed', String(b === filter))); flip(() => fillList()); return undefined; }
      const tg = e.target.closest('[data-target]'); if (tg) { opts.setTarget(tg.dataset.target); fillMain({ keepScroll: true }); return undefined; }
      const sk = e.target.closest('[data-skin]'); if (sk) { const [k, v] = sk.dataset.skin.split(':'); setSkin({ [k]: v }); opts.onSkin({ look: state.look, pal: state.pal, theme: state.theme }); fillMain({ keepScroll: true }); return undefined; }

      const msgEl = e.target.closest('.msg.in');
      if (msgEl && !inMenu) {
        if (msgEl.classList.contains('folded')) { msgByUid(msgEl.dataset.uid).opened = true; fillStream(true); return undefined; }
        if ((state.act === 'select' || state.picked.size || e.metaKey || e.ctrlKey || e.shiftKey) && !String(win.getSelection()).trim() && e.target.closest(BODY) && !e.target.closest('a')) {
          const uid = msgEl.dataset.uid;
          if (state.picked.has(uid)) state.picked.delete(uid); else state.picked.add(uid);
          fillMain({ keepScroll: true });
        }
      }
      return undefined;
    });
    // 工具条贴在消息本体的右上角，只在鼠标移到本体上时出现，出现后不跟着鼠标动；
    // 消息很长、顶边滚出去时停在可见范围的顶部
    const BODY = '.bubble, .shot, .card, .file, .video, .mail-head, .mail-body, .feed-t';
    pop.addEventListener('mouseover', (e) => {
      const body = e.target.closest && e.target.closest(BODY);
      const rowEl = e.target.closest && e.target.closest('.msg.in');
      // 出现后，鼠标只要还在这条消息这一行里就留着，方便移过去点
      $$('.msg.in.hot').forEach((el) => { if (el !== rowEl) el.classList.remove('hot'); });
      const msgEl = body && body.closest('.msg.in');
      if (!msgEl || state.picked.size || msgEl.classList.contains('hot')) return;
      const bar = $('.tools', msgEl), box = streamEl();
      if (!bar || !box) return;
      msgEl.classList.add('hot');
      const parts = $$(BODY, msgEl).map((el) => el.getBoundingClientRect());
      const mr = msgEl.getBoundingClientRect(), br = box.getBoundingClientRect();
      const w = bar.offsetWidth || 120;
      const right = Math.max(...parts.map((r) => r.right));
      const top = Math.min(...parts.map((r) => r.top));
      bar.style.left = `${Math.max(br.left + 8, Math.min(right - w + 10, br.right - w - 10)) - mr.left}px`;
      bar.style.top = `${Math.max(top, br.top + 16) - mr.top - 16}px`;
    });
    pop.addEventListener('mouseleave', () => $$('.msg.in.hot').forEach((el) => el.classList.remove('hot')));
    pop.addEventListener('contextmenu', (e) => {
      const todoEl = e.target.closest('.todo[data-todo]');
      if (todoEl) {
        const td = todoByUid(todoEl.dataset.todo);
        if (!td) return;
        e.preventDefault(); ensureFlows();
        return openMenu(todoMenu(td), { x: e.clientX, y: e.clientY }, { ctx: { todo: td } });
      }
      const rowEl = e.target.closest('.row[data-id]');
      if (rowEl && state.view === 'inbox' && rowEl.dataset.id === state.tid) { e.preventDefault(); return openMenu(threadMenu(), { x: e.clientX, y: e.clientY }); }
      const msgEl = e.target.closest('.msg.in');
      if (!msgEl || e.target.closest('a') || !e.target.closest(BODY)) return;
      const msg = msgByUid(msgEl.dataset.uid);
      if (!msg) return;
      e.preventDefault();
      openMenu(msgMenu(), { x: e.clientX, y: e.clientY }, { ctx: { msg, anchor: $('.bubble, .mail-head, .shot, .card, .file, .video', msgEl) || msgEl } });
    });
    pop.addEventListener('input', (e) => {
      if (e.target.id === 'q') { state.query = e.target.value; searchRemote(); fillList(); }
      else if (e.target.id === 'cmdq') filterCmdk(e.target.value);
      else if (e.target.matches('.cbox textarea')) grow(e.target);
    });
    pop.addEventListener('change', (e) => {
      if (e.target.name === 'provider' && e.target.form && e.target.form.dataset.form === 'acct') {
        const p = ((data.health || {}).providers || {})[e.target.value] || {};
        const f = e.target.form.elements;
        f.imap_host.value = p.imap_host || ''; f.smtp_host.value = p.smtp_host || '';
        if (!f.label.value) f.label.value = p.label || '';
      }
    });
    pop.addEventListener('submit', (e) => { e.preventDefault(); if (e.target.dataset.form) submitForm(e.target); });
    pop.addEventListener('load', (e) => {
      if (e.target.tagName !== 'IMG') return;
      const holder = e.target.closest('.wait'); if (holder) holder.classList.remove('wait');
      if (focus && win.performance.now() < focus.until) { centerOn(focus.uid, false); return; }
      const s = streamEl();
      if (s && stick && s.classList.contains('stream')) s.scrollTop = s.scrollHeight;
    }, true);
    pop.addEventListener('error', (e) => {
      if (e.target.tagName !== 'IMG') return;
      const holder = e.target.closest('[data-img]');
      if (holder) { holder.classList.remove('wait'); holder.classList.add('fail'); }
    }, true);
    lightbox.addEventListener('click', () => { lightbox.hidden = true; });

    function onKey(e) {
      if (disposed || !state.open) return undefined;
      const path = e.composedPath ? e.composedPath() : [e.target];
      const target = path[0] && path[0].matches ? path[0] : e.target;
      const inside = path.includes(pop);
      if (mode === 'popover' && !inside && target.matches && target.matches('input, textarea, select, [contenteditable="true"], [contenteditable=""]') && e.key !== 'Escape') return undefined;
      if (mode === 'popover') e.stopPropagation();
      const typing = !!(target.matches && target.matches('input, textarea, select'));
      const meta = e.metaKey || e.ctrlKey;
      if (meta && e.key.toLowerCase() === 'k') { e.preventDefault(); if (menuEl && menuEl.classList.contains('cmdk')) closeMenu(); else { ensureFlows(); openCmdk(); } return undefined; }
      if (e.key === 'Escape') {
        if (e.isComposing) return undefined;
        e.preventDefault();
        if (!lightbox.hidden) { lightbox.hidden = true; return undefined; }
        if (menuEl) return closeMenu();
        if (state.acct || state.flow) { state.acct = null; state.flow = null; return fillMain({ keepScroll: true }); }
        if (state.picked.size) { state.picked.clear(); return fillMain({ keepScroll: true }); }
        if (state.searching) return run('search:off');
        if (state.view === 'more') return goHome();
        if (typing && target.matches('.cbox textarea')) { target.blur(); pop.focus(); return undefined; }
        return mode === 'popover' ? setOpen(false) : (state.view !== 'home' ? goHome() : undefined);
      }
      if (menuEl && menuEl.classList.contains('cmdk')) {
        const btns = $$('button[data-do]', menuEl);
        const i = btns.findIndex((b) => b.classList.contains('on'));
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); btns.forEach((b) => b.classList.remove('on')); const n = btns[(i + (e.key === 'ArrowDown' ? 1 : btns.length - 1)) % btns.length]; if (n) { n.classList.add('on'); n.scrollIntoView({ block: 'nearest' }); } }
        else if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); if (btns[i]) run(btns[i].dataset.do, {}); }
        return undefined;
      }
      if (target.matches && target.matches('.cbox textarea')) { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); } return undefined; }
      if (target.id === 'q') {
        if (e.key === 'ArrowDown') { e.preventDefault(); moveCursor(1); } else if (e.key === 'ArrowUp') { e.preventDefault(); moveCursor(-1); }
        else if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); const first = visibleThreads()[0]; if (first) openThread(first.id); }
        return undefined;
      }
      if (typing || meta || e.altKey) return undefined;
      const k = e.key.toLowerCase();
      if (e.key === 'ArrowDown' || k === 'j') { e.preventDefault(); moveCursor(1); }
      else if (e.key === 'ArrowUp' || k === 'k') { e.preventDefault(); moveCursor(-1); }
      else if (e.key === '/') { e.preventDefault(); run('search:on'); }
      else if (k === 'r') { const ta = $('.cbox textarea:not(:disabled)'); if (ta) { e.preventDefault(); ta.focus(); } }
      else if (state.view === 'inbox' && cur()) {
        if (k === 'e') { e.preventDefault(); run('t:archive'); }
      }
      return undefined;
    }
    doc.addEventListener('keydown', onKey, true);

    /* ───────── 弹窗位置与大小：拖标题栏移动，拖边和角改大小，连按两下边角复位 ───────── */
    const MIN_W = 520; const MIN_H = 380;
    const bounds = () => ({ W: win.innerWidth, H: win.innerHeight });
    function geom0() {
      const { W, H } = bounds();
      const a = (opts.anchor && opts.anchor()) || { x: 300, y: 120 };
      const w = Math.min(860, W - a.x - 16); const h = Math.min(580, H - 32);
      return { w: Math.max(MIN_W, w), h: Math.max(MIN_H, h), x: a.x, y: Math.max(12, Math.min(a.y, H - h - 16)) };
    }
    function applyGeom() {
      if (mode === 'page') {
        const w = win.innerWidth;
        pop.style.setProperty('--side', `${w < 640 ? 68 : w < 900 ? 264 : 300}px`);
        pop.classList.toggle('rail', w < 640);
        return;
      }
      const { W, H } = bounds();
      state.w = Math.round(Math.max(MIN_W, Math.min(Math.max(MIN_W, W - 16), state.w)));
      state.h = Math.round(Math.max(MIN_H, Math.min(Math.max(MIN_H, H - 16), state.h)));
      state.x = Math.round(Math.max(120 - state.w, Math.min(W - 120, state.x)));
      state.y = Math.round(Math.max(4, Math.min(H - 60, state.y)));
      pop.style.setProperty('--w', `${state.w}px`);
      pop.style.setProperty('--h', `${state.h}px`);
      pop.style.setProperty('--side', `${state.w < 640 ? 68 : state.w < 780 ? 244 : state.w < 1040 ? 276 : 300}px`);
      pop.style.left = `${state.x}px`; pop.style.top = `${state.y}px`;
      pop.classList.toggle('rail', state.w < 640);
    }
    const saveGeom = () => { try { win.localStorage.setItem(GEOM_KEY, JSON.stringify({ w: state.w, h: state.h, x: state.x, y: state.y })); } catch (err) { /* 存不了就不记 */ } };
    function restoreGeom() {
      let saved = null;
      try { saved = JSON.parse(win.localStorage.getItem(GEOM_KEY) || 'null'); } catch (err) { saved = null; }
      Object.assign(state, saved && saved.w ? saved : geom0());
      state.placed = true;
    }
    function setGeom(g, animate) {
      if (animate && !calm()) { pop.classList.add('settle'); setTimeout(() => pop.classList.remove('settle'), 320); }
      Object.assign(state, g); applyGeom(); saveGeom();
    }
    let geomDrag = null;
    let edgeDownAt = 0;
    function beginGeom(m, e) {
      e.preventDefault();
      if (m !== 'move') {
        // 按下时已经接管了指针，浏览器不会再给双击事件，这里自己数两次按下
        const t = win.performance.now();
        if (t - edgeDownAt < 380) { edgeDownAt = 0; setGeom(geom0(), true); return; }
        edgeDownAt = t;
      }
      geomDrag = { mode: m, px: e.clientX, py: e.clientY, x: state.x, y: state.y, w: state.w, h: state.h };
      try { pop.setPointerCapture(e.pointerId); } catch (err) { /* 指针已经松开 */ }
      pop.classList.add(m === 'move' ? 'moving' : 'resizing');
      closeMenu();
    }
    // 鼠标落在弹窗边缘外侧 8px 以内，或者落在圆角被裁掉的那一小块上，也算抓住了边和角
    function edgeMode(e, path) {
      if (!state.open || path.includes(pop)) return '';
      const r = pop.getBoundingClientRect();
      const x = e.clientX; const y = e.clientY;
      if (x < r.left - 8 || x > r.right + 8 || y < r.top - 8 || y > r.bottom + 8) return '';
      const band = Math.max(10, parseFloat(win.getComputedStyle(pop).getPropertyValue('--r')) || 0);
      return (y <= r.top + band ? 'n' : y >= r.bottom - band ? 's' : '') + (x <= r.left + band ? 'w' : x >= r.right - band ? 'e' : '');
    }
    function onDocDown(e) {
      if (!state.open || geomDrag) return;
      const path = e.composedPath ? e.composedPath() : [e.target];
      if (path.includes(pop) || path.includes(lightbox)) return;
      if (opts.isAnchor && opts.isAnchor(path)) return;
      const m = e.button === 0 ? edgeMode(e, path) : '';
      if (m) { e.stopPropagation(); beginGeom(m, e); return; }
      setOpen(false);
    }
    function onDocMove(e) {
      if (!state.open || geomDrag) return;
      const path = e.composedPath ? e.composedPath() : [e.target];
      const c = EDGE_CURSOR[edgeMode(e, path)] || '';
      if (doc.documentElement.style.cursor !== c && (c || onDocMove.on)) { doc.documentElement.style.cursor = c; onDocMove.on = !!c; }
    }
    if (mode === 'popover') {
      pop.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        const rz = e.target.closest('[data-rz]');
        const grab = !rz && e.target.closest('[data-drag]') && !e.target.closest('button, input, textarea, a, label, select');
        if (rz || grab) beginGeom(rz ? rz.dataset.rz : 'move', e);
      });
      pop.addEventListener('pointermove', (e) => {
        const g = geomDrag;
        if (!g) return;
        const dx = e.clientX - g.px; const dy = e.clientY - g.py;
        const { W, H } = bounds();
        if (g.mode === 'move') { state.x = g.x + dx; state.y = g.y + dy; }
        else {
          if (g.mode.includes('e')) state.w = g.w + dx;
          if (g.mode.includes('s')) state.h = g.h + dy;
          if (g.mode.includes('w')) { const w = Math.max(MIN_W, Math.min(W - 16, g.w - dx)); state.x = g.x + g.w - w; state.w = w; }
          if (g.mode.includes('n')) { const h = Math.max(MIN_H, Math.min(H - 16, g.h - dy)); state.y = g.y + g.h - h; state.h = h; }
        }
        applyGeom();
      });
      const endGeom = () => { if (!geomDrag) return; geomDrag = null; pop.classList.remove('resizing', 'moving'); saveGeom(); };
      pop.addEventListener('pointerup', endGeom);
      pop.addEventListener('pointercancel', endGeom);
      doc.addEventListener('pointerdown', onDocDown, true);
      doc.addEventListener('pointermove', onDocMove, true);
    }
    const onResize = () => { if (state.open) applyGeom(); };
    win.addEventListener('resize', onResize);

    /* ───────── 开关与对外接口 ───────── */
    function setOpen(open) {
      if (open === state.open) return;
      state.open = open;
      closeMenu();
      if (open) {
        if (!state.placed) restoreGeom();
        pop.hidden = false; pop.classList.remove('closing'); pop.classList.add('opening');
        setTimeout(() => pop.classList.remove('opening'), 240);
        state.view = 'home'; state.tid = null; state.picked.clear(); state.searching = false; state.query = ''; state.hits = null;
        render();
        pop.focus({ preventScroll: true });
        ensureFlows();
        refresh();
      } else {
        pop.classList.add('closing');
        doc.documentElement.style.cursor = '';
        setTimeout(() => { if (!state.open) { pop.hidden = true; pop.classList.remove('closing'); } }, 140);
      }
      if (opts.onOpenChange) opts.onOpenChange(open);
    }
    function setSkin(skin = {}) {
      if (skin.look === 'harness' || skin.look === 'mochi') state.look = skin.look;
      if (['cloud', 'peach', 'sesame'].includes(skin.pal)) state.pal = skin.pal;
      if (skin.theme === 'light' || skin.theme === 'dark') state.theme = skin.theme;
      if (['hover', 'select'].includes(skin.act)) state.act = skin.act;
      const lookChanged = pop.dataset.look && pop.dataset.look !== state.look;
      applySkin();
      if (lookChanged && state.open) { fillToday(); if (state.view === 'home') fillMain({ keepScroll: true }); }
    }

    setSkin(opts.skin || {});
    if (mode === 'page') { render(); ensureFlows(); refresh(); }

    return {
      el: pop,
      state,
      open: () => setOpen(true),
      close: () => setOpen(false),
      toggle: () => setOpen(!state.open),
      isOpen: () => state.open,
      setSkin,
      // 消息内核推来新的计数：更新红点，开着的时候顺便刷新内容
      onCounts(counts) { if (counts) { data.counts = { ...data.counts, ...counts }; if (state.open) scheduleRefresh(); else data.stale = true; } },
      refresh: () => scheduleRefresh(0),
      destroy() {
        disposed = true;
        clearTimeout(refreshTimer); clearTimeout(avTimer); clearTimeout(searchTimer);
        doc.removeEventListener('keydown', onKey, true);
        doc.removeEventListener('pointerdown', onDocDown, true);
        doc.removeEventListener('pointermove', onDocMove, true);
        win.removeEventListener('resize', onResize);
        doc.documentElement.style.cursor = '';
        pop.remove(); lightbox.remove();
      },
    };
  }

  window.TinyInboxCore = { mount, version: '2026.12.10' };
})();
