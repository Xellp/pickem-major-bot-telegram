/* CS2 Pick'em Mini App. Без сборки и фреймворков. */
(() => {
  'use strict';

  let tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const params = new URLSearchParams(location.search);
  // v1.3.1: production has no demo mode. Raw signed initData comes from the
  // official bridge or, if the SDK script failed to load (blocked/slow network),
  // from the official launch parameter tgWebAppData in the URL hash. The server
  // verifies the HMAC signature either way; initDataUnsafe is never used.
  const PROTOCOL = 3;
  const META = (name) => { try { return document.querySelector?.('meta[name="'+name+'"]')?.content || ''; } catch (_) { return ''; } };
  const PAGE_BUILD = META('pickem-build');
  function rawInitData() {
    if (tg && typeof tg.initData === 'string' && tg.initData) return tg.initData;
    try {
      const value = new URLSearchParams(String(location.hash || '').slice(1)).get('tgWebAppData');
      return value && value.length <= 16384 && /(^|&)hash=[0-9a-f]{64}(&|$)/.test(value) ? value : '';
    } catch (_) { return ''; }
  }
  let initData = rawInitData();
  let inTelegram = !!initData;

  const CATS = [
    { key: '3-0', label: '3–0', title: '3–0 · без поражений', need: 2, cls: 'c30', hint: 'пройдут без поражений (3–0)' },
    { key: 'adv', label: 'Проход', title: 'Проход · 3–1 или 3–2', need: 6, cls: 'cadv', hint: 'выйдут со счётом 3–1 или 3–2' },
    { key: '0-3', label: '0–3', title: '0–3 · без побед', need: 2, cls: 'c03', hint: 'вылетят без побед (0–3)' },
  ];
  const CAT = Object.fromEntries(CATS.map((c) => [c.key, c]));
  // v1.3.2 «Графит»: one stroke icon set (currentColor, 24×24), no emoji in the UI chrome.
  const ICONS = {
    target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1.5"/>',
    chart: '<path d="M4 20v-5m5 5V9m5 11V5m5 15V2"/>',
    cal: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M7 3v4m10-4v4M3 10h18"/>',
    arch: '<rect x="3" y="4" width="18" height="5" rx="1"/><path d="M5 9v11h14V9m-9 4h4"/>',
    user: '<circle cx="12" cy="7" r="4"/><path d="M4 22v-2a8 8 0 0 1 16 0v2"/>',
    home: '<path d="M3 10l9-7 9 7v11h-6v-7H9v7H3z"/>',
    cup: '<path d="M7 3h10v6a5 5 0 01-10 0zM7 5H3v3a4 4 0 004 4M17 5h4v3a4 4 0 01-4 4M12 14v6m-5 1h10"/>',
    db: '<path d="M3 6c0-5 18-5 18 0v12c0 5-18 5-18 0zM3 6c0 5 18 5 18 0M3 12c0 5 18 5 18 0"/>',
    users: '<path d="M8 11a4 4 0 100-8 4 4 0 000 8M15 4a4 4 0 010 7M2 21v-3a6 6 0 0112 0v3zM16 15a5 5 0 016 5v1h-5"/>',
    gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.3 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.3H9a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z"/>',
    share: '<path d="M4 12v7a1 1 0 001 1h14a1 1 0 001-1v-7M12 3v12M7 8l5-5 5 5"/>',
    invite: '<circle cx="9" cy="7" r="4"/><path d="M2 21v-2a7 7 0 0114 0v2M19 8v6M16 11h6"/>',
    back: '<path d="M15 5l-7 7 7 7"/>',
    chev: '<path d="M9 5l7 7-7 7"/>',
    refresh: '<path d="M20 11a8 8 0 10-2.3 5.7M20 4v7h-7"/>',
    undo: '<path d="M9 14L4 9l5-5M4 9h11a5 5 0 010 10h-3"/>',
    shuffle: '<path d="M3 7h4l10 10h4M3 17h4l3-3M14 10l3-3h4M18 4l3 3-3 3M18 14l3 3-3 3"/>',
    clear: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
    pad: '<path d="M6 11h4M8 9v4M15 12h.01M18 10h.01M17.3 5H6.7a4 4 0 00-4 3.6L2 15a3 3 0 005.3 2l1.2-1.5h7l1.2 1.5A3 3 0 0022 15l-.7-6.4A4 4 0 0017.3 5z"/>',
    shield: '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/>',
    book: '<path d="M4 5a2 2 0 012-2h13v16H6a2 2 0 00-2 2zM4 21V5"/>',
    pulse: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    check: '<path d="M5 12l5 5 9-10"/>',
    x: '<path d="M6 6l12 12M18 6L6 18"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 018 0v4"/>',
    alert: '<path d="M12 9v4M12 17h.01M10.3 3.9L2 18a2 2 0 001.7 3h16.6a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 011-1h10"/>',
    edit: '<path d="M4 20h4L19 9l-4-4L4 16zM14 6l4 4"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
    ext: '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 01-1 1H5a1 1 0 01-1-1V7a1 1 0 011-1h5"/>',
    group: '<path d="M17 21v-2a4 4 0 00-4-4H5a4 4 0 00-4 4v2M9 11a4 4 0 100-8 4 4 0 000 8M23 21v-2a4 4 0 00-3-3.9M16 3.1a4 4 0 010 7.8"/>',
    download: '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>',
    upload: '<path d="M12 20V9M7 14l5-5 5 5M5 4h14"/>',
    heart: '<path d="M12 20.5l-7.6-7.4a4.8 4.8 0 016.8-6.8l.8.8.8-.8a4.8 4.8 0 016.8 6.8z"/>',
    spark: '<path d="M10 3.5l1.7 5.1 5.1 1.7-5.1 1.7L10 17.1l-1.7-5.1-5.1-1.7 5.1-1.7zM18 14.5l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>',
    code: '<path d="M8 7l-5 5 5 5M16 7l5 5-5 5M13.5 5l-3 14"/>',
    layout: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M9 9v12"/>',
    msg: '<path d="M4 5a1 1 0 011-1h14a1 1 0 011 1v10a1 1 0 01-1 1H9l-5 4z"/>',
    server: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    // v1.3.2 fix 2: «Журнал действий» in «Админ-панель › Система» asked for «list», which was missing (empty square).
    list: '<path d="M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01"/>',
    // v1.4.0: «Имя в общем рейтинге» and the hidden player's avatar (Рейтинг.pdf).
    eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    eyeoff: '<path d="M3 3l18 18M10.6 5.1A9.8 9.8 0 0112 5c6.4 0 10 7 10 7a17.6 17.6 0 01-3.1 4.1M6.6 6.6C3.8 8.4 2 12 2 12s3.6 7 10 7a9.6 9.6 0 005.4-1.6M9.9 9.9a3 3 0 004.2 4.2"/>',
  };
  const icon = (name, cls) => '<svg class="ic' + (cls ? ' ' + cls : '') + '" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + (ICONS[name] || '') + '</svg>';
  // Evaluation marks: an icon with an accessible word, never colour alone.
  const MARKS = { correct: ['check', 'ok', 'Верно'], wrong: ['x', 'bad', 'Мимо'], pending: ['clock', 'p', 'Ожидает'] };
  const mark = (status) => {
    const m = MARKS[status];
    return m ? '<svg class="mk ' + m[1] + '" viewBox="0 0 24 24" role="img" aria-label="' + m[2] + '" focusable="false">' + ICONS[m[0]] + '</svg>' : '';
  };
  const markWord = (status) => {
    const m = MARKS[status];
    return m ? '<span class="mark-word ' + m[1] + '"><svg class="mk" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + ICONS[m[0]] + '</svg>' + m[2] + '</span>' : '';
  };

  const S = {
    data: null,
    stageKey: params.get('stage') || null,
    view: 'main',
    launchApplied: false,
    readError: false,
    drafts: {},
    cat: '3-0',
    busy: false,
    pop: null,
    offset: 0,
    mainHandler: null,
    mode: 'mine',                      // mine | group — вкладка «Беседа», если Mini App открыта из беседы
    steamForm: { steam: '', code: '' },
    steamBusy: false,
    loading: false, requestEpoch: 0, readController: null, retryAt: 0, failures: 0,
    lastRender: '', scrolls: {},
    groupList: null, groupDetail: null, groupPlayer: null, groupError: '', groupEpoch: 0, groupJoin: null, groupBusy:false, groupScope:'stage', steamExpanded:false, avatarFailed:null,
    share: null, shareBusy: false, shareCopyBusy: false, editorConfirm: null, rulesOrigin: 'main', manualRead: null, refreshFeedback: null,
    groupListEpoch: 0, groupListLoading: false, groupListError: false, groupOrigin: '', dialog: false,
    notifyBusy: false,                 // 1.4.0 fix 10: Профиль › Уведомления is being saved
    notifyGen: 0,                      // Release v1.0 (BUG-125): answers of «Уведомления» applied so far
    olderSnapshot: null,               // Release v1.0 (BUG-36): the last read refused as an older snapshot

  };
  // Plain words for the Mini App (the chat keeps its own emoji texts on the server).
  const STEAM_STATUS = {
    synced: 'совпадает с игрой', pushed: 'отправлено в игру', pulled: 'взято из игры',
    conflict: 'не совпадает с игрой', kept: 'не совпадает с игрой, в зачёт идёт прогноз из бота', pending: 'отправлю, когда Steam откроет приём для ботов',
    empty: 'пиков нет', game_empty: 'в игре пиков нет', not_open: 'стадия ещё не открыта',
    queued: 'запланировано', running: 'в процессе', retry_wait: 'ожидание повтора', failed: 'ошибка синхронизации', cancelled: 'отменено', expired: 'приём закрыт',
    error: 'ошибка', unmapped: 'не сопоставлено со Steam', success: 'проверено',
  };
  const STEAM_LABEL = {
    synced: ['ok', 'Синхронизировано'], pushed: ['ok', 'Отправлено в игру'], pulled: ['ok', 'Импортировано'], success: ['ok', 'Синхронизировано'],
    conflict: ['warn', 'Не совпадает с игрой'], kept: ['warn', 'Не совпадает с игрой'], unmapped: ['warn', 'Не сопоставлено'], retry_wait: ['warn', 'Ошибка, повтор'],
    pending: ['info', 'Ждёт Steam'], queued: ['info', 'В очереди'], running: ['info', 'Синхронизация…'],
    failed: ['bad', 'Ошибка'], error: ['bad', 'Ошибка'], cancelled: ['', 'Отменено'], expired: ['', 'Приём закрыт'],
    empty: ['', 'Пиков нет'], game_empty: ['', 'В игре пиков нет'], not_open: ['', 'Стадия не открыта'],
  };
  // Server texts may start with a pictograph (shared with chat messages): show words only.
  function plainText(raw) {
    const s = String(raw == null ? '' : raw).replace(/^[^\p{L}\p{N}]+/u, '').trim();
    return s ? s[0].toUpperCase() + s.slice(1) : '';
  }
  const steamText = (r) => plainText(r?.text || STEAM_STATUS[r?.status] || r?.status || '');
  // 1.4.0 fix 9: a push waiting for Steam to open the stage for bots is not an error and needs no polling.
  const steamWaits = (j) => !!j && j.status === 'retry_wait' && j.last_error_code === 'not_open';
  const steamActive = (j) => !!j && ['queued', 'running', 'retry_wait'].includes(j.status) && !steamWaits(j);
  // Release v1.0 (BUG-56): a job that found other picks in the game ends «failed» with the code «conflict»:
  // the player chooses which picks stay. It is shown as a conflict, neither as an error nor as synced.
  const steamConflict = (j) => !!j && j.status === 'failed' && j.last_error_code === 'conflict';
  // Release v1.0 (Xel 2026-12-04): a stage whose forecast in the bot does not match the game says so; once Steam
  // is closed for the stage the bot's forecast stays and counts (the server answers «kept»).
  const steamKept = (r) => !!r && r.status === 'kept';

  const $ = (id) => document.getElementById(id);
  // A previously cached HTML may race a rollout (static files are served by name):
  // install the v1.3.2 shell nodes if they are absent. Never runs without a DOM.
  const NAV_ITEMS = [['main', 'target', 'Пики'], ['ranking', 'chart', 'Рейтинг'], ['matches', 'cal', 'Матчи'], ['archive', 'arch', 'Архив'], ['steam', 'user', 'Профиль']];
  (function ensureShell() {
    if (typeof document.querySelector !== 'function' || typeof document.createElement !== 'function') return;
    try {
      if (!$('appHeader')) {
        const top = document.querySelector('header.top');
        if (top) {
          top.id = 'appHeader';
          // v1.3.2 fix 2: invite, share preview and refresh stand in one row (.hdr-actions), as in index.html.
          top.innerHTML = '<div class="hdr"><div class="hdr-t"><div class="ev" id="majorName">CS2 Major</div><h1 class="brand" id="pageTitle">Pick’em</h1></div></div>' +
            '<div class="hdr-actions"><div class="top-actions"><button class="ib" id="shareBtn" data-action="invite" type="button" aria-label="Пригласить друзей" hidden>' + icon('invite') + '</button>' +
            '<button class="ib" id="personalShareBtn" data-action="share-preview" type="button" aria-label="Поделиться прогнозом" hidden>' + icon('share') + '</button></div><span class="refresh-slot" id="refreshSlot"></span></div>' +
            '<div class="groupline" id="groupLine" hidden></div><div class="fresh" id="freshRow" hidden><span class="dotg none" id="freshDot" aria-hidden="true"></span><span id="freshLine"></span></div>' +
            '<div class="refresh-status" id="refreshStatus"></div><p class="action-hint" id="actionHint" hidden></p>';
        }
        $('tabs')?.classList.add('stabs');
      }
      if (!$('bottomNav')) {
        const n = document.createElement('nav'); n.id = 'bottomNav'; n.className = 'bottom-nav'; n.hidden = true;
        n.setAttribute('aria-label', 'Основная навигация');
        n.innerHTML = NAV_ITEMS.map(([v, i, t]) => '<button type="button" data-page="' + v + '">' + icon(i) + t + '</button>').join('');
        $('mainbtn').after(n);
      }
    } catch (_) { /* keep the old shell; guarded accessors below */ }
  })();
  const $view = $('view');
  const $tabs = $('tabs');
  const $main = $('mainbtn');
  let layoutObserver=null, deadlineTimer=null;

  // ------------------------------------------------------------ helpers
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
  const clone = (o) => JSON.parse(JSON.stringify(o));
  const nowSec = () => Date.now() / 1000 + S.offset;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function initials(name) {
    const words = String(name || '?').replace(/[^\p{L}\p{N}\s]/gu, ' ').trim().split(/\s+/).filter(Boolean);
    if (words.length > 1) return (words[0][0] + words[1][0]).toUpperCase();
    const w = words[0] || '?';
    return (w.length <= 4 ? w : w.slice(0, 3)).toUpperCase();
  }

  // People: two letters («Максим К.» → МК, «Олег» → ОЛ). Teams never get letters (1.4.0 fix 3, logo()).
  function personInitials(name) {
    const words = String(name || '?').replace(/[^\p{L}\p{N}\s]/gu, ' ').trim().split(/\s+/).filter(Boolean);
    return (words.length > 1 ? words[0][0] + words[1][0] : (words[0] || '?').slice(0, 2)).toUpperCase();
  }

  // 1.4.0 fix 3: a team always gets a logo, never initials (the owner's decision). Order: the
  // same-origin logo (the owner's PNG or the WebP the bot downloaded from HLTV for this Major
  // or the nearest one), then the allowlisted HLTV URL, then the neutral shield emblem.
  const EMBLEM = '<svg class="em-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + ICONS.shield + '</svg>';
  const LOGO_FAIL = "var n=this.dataset.next;if(n){this.removeAttribute('data-next');this.src=n}else{this.parentNode.classList.add('em');this.remove()}";
  function logo(team, size) {
    const cls = size ? ` ${size}` : '';
    const local = team && localLogo(team.logo_local) ? team.logo_local : null;
    const remote = team && safeLogo(team.logo) ? team.logo : null;
    const src = local || remote;
    if (src) {
      const next = local && remote ? ` data-next="${esc(remote)}"` : '';
      return `<span class="logo${cls}"><img src="${esc(src)}"${next} alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" `
        + `onerror="${LOGO_FAIL}">${EMBLEM}</span>`;
    }
    return `<span class="logo em${cls}">${EMBLEM}</span>`;
  }
  function localLogo(raw) {
    return typeof raw === 'string' && (/^static\/team-logos\/[1-9][0-9]{0,9}\.png\?h=[0-9a-f]{12}$/.test(raw)
      || /^static\/team-logos\/[0-9a-f]{64}\.webp$/.test(raw));
  }

  function safeLogo(raw) {
    try {
      const u = new URL(raw);
      return u.protocol === 'https:' && !u.username && !u.password && !u.port &&
        (u.hostname === 'hltv.org' || u.hostname.endsWith('.hltv.org') || u.hostname === 'hltvcdn.net' || u.hostname.endsWith('.hltvcdn.net'));
    } catch (_) { return false; }
  }
  const MONTHS = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
  // v1.4.0: every date on the screens is shown in the phone's own time zone, so a player
  // in another zone sees match times by their own clock. The server zone (TIMEZONE in
  // .env, sent as data.tz) is only the fallback when the browser reports no valid zone.
  // Bot messages and picture cards in chats keep the server zone: a group mixes zones.
  let deviceZone;
  function displayZone() {
    if (deviceZone === undefined) {
      deviceZone = null;
      try {
        const z = Intl.DateTimeFormat().resolvedOptions().timeZone;
        if (typeof z === 'string' && z && z.length <= 64) { new Intl.DateTimeFormat('ru-RU', { timeZone: z }); deviceZone = z; }
      } catch (_) { deviceZone = null; }
    }
    return deviceZone || S.data?.tz || 'UTC';
  }
  // «UTC+5» (the offset at that moment); the zone name when the browser has no offset names.
  function zoneLabel(ts) {
    const zone = displayZone();
    try {
      const at = Number.isFinite(ts) && ts > 0 ? ts * 1000 : Date.now();
      const part = new Intl.DateTimeFormat('ru-RU', { timeZone: zone, timeZoneName: 'shortOffset' }).formatToParts(new Date(at)).find((p) => p.type === 'timeZoneName');
      if (part?.value) return part.value.replace(/^GMT/, 'UTC');
    } catch (_) { /* old engine: no shortOffset */ }
    return zone;
  }
  // Whose clock it is, by the Telegram client: «телефона» on Android and iOS, «компьютера» in
  // Telegram Desktop and macOS, «устройства» otherwise (Telegram Web can run on either).
  function deviceWord() {
    const p = String(tg?.platform || '');
    if (p === 'android' || p === 'android_x' || p === 'ios') return 'телефона';
    if (p === 'tdesktop' || p === 'macos' || p === 'unigram') return 'компьютера';
    return 'устройства';
  }
  const zoneNote = (ts) => (displayZone() === deviceZone ? 'время ' + deviceWord() + ', ' : 'время сервера, ') + zoneLabel(ts);
  // «2 дек, 18:00» in the display zone.
  function fmtDate(ts) {
    if (!Number.isFinite(ts) || ts <= 0) return 'Неизвестно';
    try {
      const parts = Object.fromEntries(new Intl.DateTimeFormat('ru-RU', {
        day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: displayZone(),
      }).formatToParts(new Date(ts * 1000)).map((p) => [p.type, p.value]));
      return parts.day + ' ' + MONTHS[Number(parts.month) - 1] + ', ' + parts.hour + ':' + parts.minute;
    } catch (e) {
      return new Date(ts * 1000).toLocaleString();
    }
  }

  function fmtLeft(sec) {
    const s = Math.max(0, Math.floor(sec));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d) return `${d} д ${h} ч`;
    if (h) return `${h} ч ${m} мин`;
    return `${Math.max(m, 1)} мин`;
  }

  function haptic(kind) {
    const hf = tg && tg.HapticFeedback;
    if (!hf || !tg.isVersionAtLeast || !tg.isVersionAtLeast('6.1')) return;
    try {
      if (kind === 'select') hf.selectionChanged();
      else if (kind === 'light') hf.impactOccurred('light');
      else hf.notificationOccurred(kind);
    } catch (e) { /* ignore */ }
  }

  let toastTimer = null;
  function toast(text) {
    const el = $('toast');
    el.textContent = text;
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
  }

  function hideLoader() { $('loader').classList.add('hidden'); }

  // ------------------------------------------------------- UI kit («Графит»)
  // Pure string builders (no DOM access): the same markup in every screen.
  const plural = (n, one, few, many) => {
    const a = Math.abs(Number(n) || 0) % 100, b = a % 10;
    return a > 10 && a < 20 ? many : b === 1 ? one : b >= 2 && b <= 4 ? few : many;
  };
  function button(action, label, o = {}) {
    return '<button type="button" class="btn' + (o.kind ? ' ' + o.kind : '') + '"' + (action ? ' data-action="' + action + '"' : '') +
      (o.attrs ? ' ' + o.attrs : '') + (o.disabled ? ' disabled' : '') + '>' + (o.icon ? icon(o.icon) : '') + '<span>' + esc(label) + '</span></button>';
  }
  // ActionGroup: equal widths, 8px gap; fitActions() decides row / 2 columns / stack.
  function actionGroup(buttons, mode = 'strict', cls = '') {
    return buttons ? '<div class="share-actions' + (cls ? ' ' + cls : '') + '" data-action-group="' + mode + '">' + buttons + '</div>' : '';
  }
  const pill = (html, kind) => '<span class="pill' + (kind ? ' ' + kind : '') + '"><span>' + html + '</span></span>';
  const badge = (text, kind) => '<span class="badge' + (kind ? ' ' + kind : '') + '">' + esc(text) + '</span>';
  function banner(kind, ic, title, html, extra = '') {
    return '<div class="banner' + (kind ? ' ' + kind : '') + '"' + (kind === 'bad' ? ' role="alert"' : '') + '>' + icon(ic) + '<div><b>' + esc(title) + '</b>' +
      (html ? '<p>' + html + '</p>' : '') + extra + '</div></div>';
  }
  const lead = (name) => '<span class="lead-ic" aria-hidden="true">' + icon(name) + '</span>';
  function listRow(o) {
    const tag = o.action ? 'button' : 'div';
    return '<' + tag + (o.action ? ' type="button" data-action="' + o.action + '"' : '') + ' class="li' + (o.cls ? ' ' + o.cls : '') + '"' + (o.attrs ? ' ' + o.attrs : '') + '>' +
      (o.lead || '') + '<span class="t">' + o.title + (o.sub ? '<small>' + o.sub + '</small>' : '') + '</span>' +
      ((o.value || (o.action && o.chev !== false)) ? '<span class="v">' + (o.value || '') + (o.action && o.chev !== false ? icon('chev') : '') + '</span>' : '') + '</' + tag + '>';
  }
  const kv = (label, value) => '<div class="kv"><span>' + esc(label) + '</span><b>' + esc(value == null || value === '' ? 'Нет данных' : value) + '</b></div>';
  const secTitle = (text) => '<h2 class="sec-title">' + esc(text) + '</h2>';
  // Nested screen header. The in-page back link appears only without Telegram's BackButton.
  function pageHead(title, subHtml, back, right = '') {
    const link = back && !nativeBack() ? '<button type="button" class="back-link" data-action="' + back.action + '">' + icon('back') + '<span>' + esc(back.label) + '</span></button>' : '';
    return '<div class="page-head">' + link + '<div class="hrow"><h1 class="page-title">' + esc(title) + '</h1>' + right + '</div>' + (subHtml ? '<p class="page-sub">' + subHtml + '</p>' : '') + '</div>';
  }
  const chip = (st, name, status) => '<span class="chip' + (status ? ' ' + status : '') + '">' + logo(teamOf(st || { teams: [] }, name), 'xs') + '<span>' + esc(name) + '</span>' + mark(status) + '</span>';
  // Forecast block: one row per category / round with team chips and marks.
  function forecastBlock(st, groups) {
    return '<div class="pick-summary">' + groups.map(([label, names, statuses], i) => {
      const list = (names || []).map((n, j) => [n, statuses ? statuses[j] : '']).filter(([n]) => n);
      return '<div class="fc' + (i ? '' : ' first') + '"><div class="fcl">' + esc(label) + ' · ' + list.length + '</div><div class="fct">' +
        (list.length ? list.map(([n, s]) => chip(st, n, s)).join('') : '<span class="fb-empty">—</span>') + '</div></div>';
    }).join('') + '</div>';
  }
  function playoffChips(st, p, ev) {
    return forecastBlock(st, [['Четвертьфиналы', p?.qf || [], ev ? ev.qf : null], ['Полуфиналы', p?.sf || [], ev ? ev.sf : null], ['Чемпион', [p?.final], ev ? [ev.final] : null]]);
  }

  // ---------------------------------------------------------------- data
  function stages() { return (S.data && S.data.stages) || []; }
  function stage() { return stages().find((s) => s.key === S.stageKey) || stages()[0]; }
  function teamOf(st, name) { return st.teams.find((t) => t.name === name) || { name }; }

  function emptyPicks(st) {
    return st.kind === 'playoffs' ? { qf: [null, null, null, null], sf: [null, null], final: null }
      : { '3-0': [], adv: [], '0-3': [] };
  }

  const DRAFT_PREFIX = 'pickem:120:';
  const DRAFT_TTL = 7 * 86400000;
  // Release v1.0 (BUG-114): two windows of the Mini App share the device's storage. Each window keeps
  // its draft of a stage under its own key (the stage's key, «~» and this window's id) and opens the
  // newest draft of the stage, whichever window wrote it. After a save or «Взять сохранённый» it
  // removes its own draft and the one it opened, if that one has not changed since: an unsaved
  // draft of another window stays. Before, both windows wrote one key, and a save in one window
  // removed the other window's draft.
  const WINDOW_ID = Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
  function draftBase(st) {
    const uid = S.data?.user?.id, major = S.data?.major?.key;
    return inTelegram && uid != null && major ? DRAFT_PREFIX + encodeURIComponent(String(uid)) + ':' + encodeURIComponent(major) + ':' + st.key : null;
  }
  function storageKey(st) {
    const base = draftBase(st);
    return base && base + '~' + WINDOW_ID;
  }
  // The stored drafts of the stage: this window's, other windows' and one written before 1.5.0
  // (the stage's key alone).
  function storedDrafts(st) {
    const base = draftBase(st), found = [];
    if (!base) return found;
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k === base || k?.startsWith(base + '~')) found.push(k);
    }
    return found;
  }
  function dropOpened(d) {
    const opened = d?.opened;
    if (!opened) return;
    d.opened = null;
    try { if (JSON.parse(localStorage.getItem(opened.key))?.time === opened.time) localStorage.removeItem(opened.key); } catch (_) {}
  }
  function safeDraft(st, p) {
    if (!p || typeof p !== 'object' || Object.keys(p).length !== 3) return false;
    const roster = new Set(st.teams.map(t => t.name));
    if (st.kind === 'playoffs') {
      return Array.isArray(p.qf) && p.qf.length === 4 && Array.isArray(p.sf) && p.sf.length === 2 &&
        p.qf.every((n,i) => n === null || st.bracket?.[i]?.includes(n)) &&
        p.sf.every((n,i) => n === null || p.qf.slice(i*2,i*2+2).includes(n)) &&
        (p.final === null || p.sf.includes(p.final));
    }
    const names = CATS.flatMap(c => Array.isArray(p[c.key]) ? p[c.key] : [null]);
    return CATS.every(c => Array.isArray(p[c.key]) && p[c.key].length <= c.need) &&
      names.every(n => typeof n === 'string' && roster.has(n)) && new Set(names).size === names.length;
  }
  function forgetDraft(st) {
    const key = storageKey(st);
    try { if (key) localStorage.removeItem(key); } catch (_) {}
    dropOpened(S.drafts[st.key]);
    delete S.drafts[st.key];
  }
  function persistDraft(st) {
    const d = S.drafts[st.key], key = storageKey(st);
    if (!key || !d?.dirty) return;
    try {
      // Remove expired entries only from our namespace; never touch other data.
      const keys = [];
      for (let i=0;i<localStorage.length;i++) {
        const k = localStorage.key(i);
        if (k?.startsWith(DRAFT_PREFIX)) keys.push(k);
      }
      for (const k of keys) {
        try { if (Date.now() - JSON.parse(localStorage.getItem(k)).time > DRAFT_TTL) localStorage.removeItem(k); }
        catch (_) { localStorage.removeItem(k); }
      }
      localStorage.setItem(key, JSON.stringify({picks:d.picks, revision:d.revision, time:Date.now()}));
      // The draft this window opened from another key goes on under this window's key.
      if (d.opened?.key !== key) dropOpened(d); else d.opened = null;
    } catch (_) {}
  }
  function draft(st) {
    if (!S.drafts[st.key]) {
      const d = { picks: st.picks ? clone(st.picks) : emptyPicks(st), dirty: false, revision: st.pick_revision, undo: [] };
      try {
        let newest = null, dropped = false;
        for (const key of storedDrafts(st)) {
          let cached = null;
          try { cached = JSON.parse(localStorage.getItem(key)); } catch (_) {}
          if (cached && Date.now()-cached.time >= 0 && Date.now()-cached.time < DRAFT_TTL && safeDraft(st,cached.picks)) {
            if (!newest || cached.time > newest.cached.time) newest = { key, cached };
          } else { localStorage.removeItem(key); dropped = dropped || !!cached; }
        }
        if (newest) {
          const cached = newest.cached;
          d.picks = cached.picks; d.dirty = true; d.revision = cached.revision;
          d.conflict = cached.revision !== st.pick_revision;
          d.opened = { key: newest.key, time: cached.time };
        } else if (dropped) toast('Черновик устарел или состав изменился');
      } catch (_) {}
      S.drafts[st.key] = d;
    }
    return S.drafts[st.key];
  }

  function catOf(picks, name) {
    return CATS.map((c) => c.key).find((k) => (picks[k] || []).includes(name)) || null;
  }

  function pickCount(st, picks) {
    if (st.kind === 'playoffs') return picks.qf.filter(Boolean).length + picks.sf.filter(Boolean).length + (picks.final ? 1 : 0);
    return CATS.reduce((n, c) => n + (picks[c.key] || []).length, 0);
  }
  const pickTotal = (st) => (st.kind === 'playoffs' ? 7 : 10);

  // Server-supplied open flag and deadline, measured against the last server clock.
  function stageEditable(st) {
    if (!st?.open) return false;
    // v1.3.1: a manual OPEN by an administrator is decided by the server and is
    // not overridden by the local countdown; AUTO keeps the deadline check.
    if (st.intake?.mode === 'open') return !!st.intake.accepting;
    if (st.intake && !st.intake.accepting) return false;
    return st.status === 'open' && (!st.lock_at || nowSec() < st.lock_at);
  }
  function armEditorDeadline(st) {
    if(typeof clearTimeout!=='function'||typeof setTimeout!=='function')return;
    clearTimeout(deadlineTimer);deadlineTimer=null;
    if(!stageEditable(st)||!st.lock_at||st.intake?.late||!['main','review'].includes(S.view)||S.mode!=='mine')return;
    const delay=Math.ceil((st.lock_at-nowSec())*1000);
    if(delay>2147483647)return; // existing periodic state refresh handles distant deadlines
    deadlineTimer=setTimeout(()=>{
      deadlineTimer=null;
      if(stage()?.key===st.key && S.data && ['main','review'].includes(S.view)){
        render();if(!stageEditable(stage())||stage()?.intake?.mode==='open')reload(true);
      }
    },Math.max(1,delay+5));
  }
  function editorReady(st) {
    return stageEditable(st) && inTelegram && S.data?.user?.id != null &&
      S.view === 'main' && S.mode === 'mine' && !S.readError && !S.loading &&
      !S.busy && !S.steamBusy && !draft(st).conflict;
  }
  function eligibleRoster(st) {
    const names = st.teams.map(t => t.name);
    // Domain identity: names already canonicalized by the accepted stage roster.
    // Reject ambiguous normalized names (same normalization as server validator).
    const keys = names.map(n => typeof n === 'string' ? n.toLowerCase().replace(/[^a-z0-9]/g,'') : '');
    return keys.every(k => k && !['tbd','unknown','teamtbd'].includes(k)) &&
      new Set(keys).size === names.length ? names : [];
  }
  function swissRules(st) {
    // The current scorer defines fixed 2/6/2 for all supported Swiss stages.
    // Older API payloads lack these additive metadata fields.
    const rules=st.pick_rules || {slots:Object.fromEntries(CATS.map(c=>[c.key,c.need])),roster_size:16,total:10};
    return CATS.every(c=>rules.slots?.[c.key]===c.need) && rules.total===pickTotal(st) &&
      Number.isInteger(rules.roster_size) ? rules : null;
  }
  function randomAvailable(st) {
    const names = eligibleRoster(st), roster = new Set(names);
    if (st.kind === 'swiss') {const rules=swissRules(st);return !!rules && names.length===rules.roster_size && names.length>=rules.total;}
    const b = st.bracket;
    return Array.isArray(b) && b.length === 4 &&
      b.every(pair => Array.isArray(pair) && pair.length === 2 && pair.every(n=>roster.has(n))) &&
      new Set(b.flat()).size === 8;
  }
  function randomPicks(st, rng = Math.random) {
    if (!randomAvailable(st)) return null;
    if (st.kind === 'playoffs') {
      const qf = st.bracket.map(pair=>pair[Math.floor(rng()*2)]);
      const sf = [qf[Math.floor(rng()*2)],qf[2+Math.floor(rng()*2)]];
      return {qf,sf,final:sf[Math.floor(rng()*2)]};
    }
    const names = eligibleRoster(st);
    for(let i=names.length-1;i>0;i--) {
      const j=Math.floor(rng()*(i+1)); [names[i],names[j]]=[names[j],names[i]];
    }
    let offset=0;const rules=swissRules(st);
    return Object.fromEntries(CATS.map(c=>[c.key,names.slice(offset,offset+=rules.slots[c.key])]));
  }
  function editorFooter(st,picks) {
    if (!stageEditable(st) || !inTelegram || S.data?.user?.id == null) return '';
    const random = randomAvailable(st), n=pickCount(st,picks);
    return '<div class="editor-footer"><div class="share-actions editor-actions" data-action-group="editor">'+
      '<button type="button" class="btn secondary" data-action="random-picks" '+(!random?'disabled title="Состав стадии ещё не подтверждён"':'')+'>'+icon('shuffle')+'<span>Случайно</span></button>'+
      '<button type="button" class="btn secondary" data-action="clear-picks" '+(!n?'disabled':'')+'>'+icon('clear')+'<span>Очистить</span></button></div>'+
      (!random?'<small>Случайный выбор недоступен: состав или сетка уточняется.</small>':'')+'</div>';
  }
  function updateEditorUI() {
    const st=stage();
    const footer=document.querySelector?.('.editor-footer');
    if(!footer || !st)return;
    footer.hidden=!stageEditable(st);
    const blocked=!editorReady(st)||!!S.editorConfirm;
    for(const b of footer.querySelectorAll('button')) {
      b.disabled=blocked || (b.dataset.action==='random-picks'?!randomAvailable(st):!pickCount(st,draft(st).picks));
    }
  }
  function bulkEdit(action) {
    const st=stage();
    if(!st || !editorReady(st) || S.editorConfirm) return;
    const d=draft(st), count=pickCount(st,d.picks);
    if(action==='random-picks'?!randomAvailable(st):!count)return;
    const pending={stage:st.key, major:S.data.major.key, user:S.data.user?.id, draft:d,
      revision:st.pick_revision, picks:JSON.stringify(d.picks), roster:JSON.stringify([st.teams,st.bracket])};
    const apply=ok=>{
      if(S.editorConfirm!==pending)return;
      S.editorConfirm=null; updateEditorUI();
      const current=stage();
      if(!ok || !current || !editorReady(current) || current.key!==pending.stage ||
        S.data.major.key!==pending.major || S.data.user?.id!==pending.user ||
        current.pick_revision!==pending.revision || draft(current)!==pending.draft ||
        JSON.stringify(d.picks)!==pending.picks || JSON.stringify([current.teams,current.bracket])!==pending.roster)return;
      const next=action==='random-picks'?randomPicks(current):emptyPicks(current);
      if(!next || !safeDraft(current,next))return;
      checkpoint(current); d.picks=next; markDirty(current); render();
      toast(action==='random-picks'?'Случайные пики заполнены — сохраните прогноз':'Выбор очищен — изменения не сохранены');
    };
    S.editorConfirm=pending;updateEditorUI();
    if(!count){apply(true);return;}
    const message=action==='random-picks'?'Заменить все пики текущей стадии случайными?':'Очистить все пики текущей стадии? Сохранённый прогноз останется до нового сохранения.';
    askConfirm(message,apply,{ok:action==='random-picks'?'Заменить':'Очистить',danger:action==='clear-picks'});

  }

  function markDirty(st) {
    draft(st).dirty = true;
    persistDraft(st);
    updateClosingConfirmation();
  }

  function anyDirty() { return Object.values(S.drafts).some((d) => d.dirty); }

  function updateClosingConfirmation() {
    if (!tg || !tg.isVersionAtLeast || !tg.isVersionAtLeast('6.2')) return;
    try {
      if (anyDirty()) tg.enableClosingConfirmation(); else tg.disableClosingConfirmation();
    } catch (e) { /* ignore */ }
  }

  const READ_VIEWS = new Set(['matches', 'live', 'upcoming', 'results', 'rules']);
  // v1.4.0: «Рейтинг» and «Архив» are real tabs now (were «В разработке» until 1.3.2).
  const TAB_PAGES = new Set(['ranking','archive']);
  const TAB_VIEWS = new Set(['rating-full','rating-player','rating-name','archive-major','archive-stage','archive-group','archive-player']);
  // 1.5.1: «Медаль мажора» screens (from the Profile and the Archive).
  const MEDAL_VIEWS = new Set(['medal', 'medal-past', 'medal-admin']);
  const EXTRA_VIEWS = new Set(['group-list','group-detail','group-player','group-connect','group-help','share-preview','shared','diagnostics','about',...TAB_VIEWS,...MEDAL_VIEWS]);

  function launchView(raw, start = '') {
    const v = raw || (start.startsWith('inline_') ? start.slice(7) : '');
    return READ_VIEWS.has(v) || TAB_PAGES.has(v) || v === 'steam' || v === 'stage' ? v : 'main';
  }
  // Release v1.0 (BUG-125): ``notifyGen`` is S.notifyGen when the answer was asked for. A state asked
  // for before the last answer of «Уведомления» keeps the switch as that answer left it: the old
  // state still has the choice from before the change.
  function applyState(data, notifyGen) {
    if (notifyGen !== undefined && notifyGen !== S.notifyGen && S.data?.notify && data?.notify &&
        S.data.user?.id === data.user?.id) data = { ...data, notify: S.data.notify };
    if (S.data && (S.data.major?.key !== data.major?.key || S.data.user?.id !== data.user?.id)) {
      for (const st of stages()) forgetDraft(st);
      S.drafts = {};
      S.stageKey = data.current;
      S.mode = 'mine';
      adminAbort();A.data=null;S.view = 'main'; S.rulesOrigin='main'; S.manualRead=null; S.refreshFeedback=null;
      S.steamForm = { steam: '', code: '' };
      S.groupEpoch++; S.groupList=null; S.groupDetail=null; S.groupPlayer=null; S.share=null; S.editorConfirm=null; S.groupJoin=null; S.avatarFailed=null; avatarImage=null;avatarKey=null;
      S.rt=null; S.ar=null; S.md=null;   // the global rating and the medal belong to the old Major; the archive gained it
      toast('Начался новый мажор — старые черновики сброшены');
    }
    S.data = data;
    S.readError = false;
    if (!S.launchApplied) {
      S.launchApplied = true;
      const requested = launchView(params.get('view'), data.launch_param || '');
      if (data.shared_requested) S.view = 'shared';
      if (READ_VIEWS.has(requested) || TAB_PAGES.has(requested)) S.view = requested;
      else if (requested === 'steam') S.view = 'steam';
      else if (requested === 'stage') S.stageKey = data.current;
      if (requested==='steam') S.steamExpanded=true;
      if (data.group_connect_requested) S.view='group-connect';
    }
    S.offset = (data.now || Date.now() / 1000) - Date.now() / 1000;
    for (const st of data.stages) {
      const d = S.drafts[st.key];
      if (d && !d.dirty) delete S.drafts[st.key];
      else if (d && d.dirty) {
        if (d.revision !== st.pick_revision || (st.teams.length && !safeDraft(st,d.picks))) d.conflict = true;
        if (!st.open && !d.closed) { d.closed = true; toast('Приём закрыт. Черновик сохранён локально.'); }
      }
    }
    if (!S.stageKey || !stages().some((s) => s.key === S.stageKey)) S.stageKey = data.current;
    $('majorName').textContent = data.major ? data.major.name : 'CS2 Major';
    const group = data.group, line = $('groupLine');
    if (line) { line.innerHTML = group ? icon('group') + '<span>Открыто из беседы «' + esc(group.title) + '»</span>' : ''; line.hidden = !group; }
    if (!group) S.mode = 'mine';
    const invite = $('shareBtn');
    invite.hidden = !inTelegram || !data.inline?.enabled;
    invite.setAttribute?.('aria-label', 'Пригласить друзей в Pick’em');
    if ($('steamBtn')) $('steamBtn').hidden = true; // removed in v1.3.2 (old cached shell only)
    if ($('freshLine')) $('freshLine').textContent = sourceLine(stage());
    if ($('personalShareBtn')) $('personalShareBtn').hidden = !inTelegram;
    // 1.5.1: the window «Новый уровень», once per level, after the screen is drawn.
    if (data.medal?.new_level) setTimeout(maybeMedalDialog, 600);
  }

  function steamStage(key) {
    const st = S.data && S.data.steam;
    if (!st || !st.linked || !st.report || !st.report.stages) return null;
    return st.report.stages[key] || null;
  }

  // Release v1.0 (BUG-82, BUG-113): every request has its own time limit, 15 s for a read (as the
  // state load) and 20 s for a request that changes something, and the limit covers reading the
  // whole answer, not only its headers. An answer that does not come in time ends with an error
  // without a status, so the screens show their usual «no connection» state. The caller's own
  // signal (a read that is replaced or cancelled) still stops the request.
  const READ_LIMIT = 15000, WRITE_LIMIT = 20000;
  function timedOut() { const e = new Error('Сервер не ответил вовремя.'); e.timeout = true; return e; }
  async function api(path, opts) {
    const requestId = opts && opts.method === "POST" ? (globalThis.crypto?.randomUUID?.() || (Date.now().toString(36) + Math.random().toString(36).slice(2))) : null;
    const request = {
      ...(opts || {}),
      headers: { ...(requestId ? {'Idempotency-Key': requestId} : {}), 'Content-Type': 'application/json', Authorization: `tma ${initData}` },
    };
    const outer = opts && opts.signal, limit = requestId ? WRITE_LIMIT : READ_LIMIT;
    const attempt = () => new Promise((resolve, reject) => {
      const c = typeof AbortController !== 'undefined' ? new AbortController() : null;
      const stop = () => { if (c) c.abort(); };
      const end = () => { clearTimeout(timer); if (outer && outer.removeEventListener) outer.removeEventListener('abort', stop); };
      const timer = setTimeout(() => { stop(); end(); reject(timedOut()); }, limit);
      if (outer && outer.aborted) stop(); else if (outer && outer.addEventListener) outer.addEventListener('abort', stop, { once: true });
      (async () => {
        const res = await fetch(path, c ? { ...request, signal: c.signal } : request);
        let data = null;
        // A body that is not JSON is the server's answer (data stays null); a read that broke off
        // (or was cut off by the time limit) is a lost answer.
        try { data = await res.json(); } catch (e) { if (!e || e.name !== 'SyntaxError') throw e; }
        return { res, data };
      })().then((got) => { end(); resolve(got); }, (e) => { end(); reject(e); });
    });
    let got;
    try { got = await attempt(); }
    catch (e) {
      if (!requestId || (outer && outer.aborted) || path.startsWith('api/share/') || path.startsWith('api/admin/') || (path.startsWith('api/group-context/') && path!=='api/group-context/join')) throw e;
      // A lost response, also one whose reading broke off, is retried once with exactly the same
      // idempotency key.
      got = await attempt();
    }
    const { res, data } = got;
    if (!res.ok || !data || !data.ok) {
      const error = new Error((data && data.error) || `Сервер недоступен (${res.status})`);
      error.status = res.status; error.code = data && typeof data.code === 'string' ? data.code : ''; error.retry = data && data.retry; error.chatType = data && typeof data.chat_type === 'string' ? data.chat_type : ''; error.retryAfter = Number(res.headers?.get('Retry-After')) || 0;
      throw error;
    }
    return data;
  }


  function cancelRead() {
    S.requestEpoch++;
    if (S.readController) S.readController.abort();
    S.readController = null; S.loading = false; S.manualRead=null;
    updateRefreshUI();
  }
  function readScope() { return (S.data?.major?.key || '')+'|'+(S.stageKey||'')+'|'+S.view; }
  function refreshControl() {
    return '<button type="button" id="snapshotRefresh" class="ib refresh" data-action="refresh" title="Обновить данные с сервера" aria-label="Обновить данные">'+icon('refresh')+'</button>';
  }
  const refreshFeedbackNode = () => '<span class="refresh-feedback" role="status" aria-live="polite"></span>';
  function updateRefreshUI() {
    const scope=readScope(), busy=S.loading && S.manualRead?.scope===scope;
    const btn=document.querySelector?.('#snapshotRefresh'), status=document.querySelector?.('.refresh-feedback');
    if(btn){btn.disabled=!!busy;btn.classList.toggle('spin',!!busy);btn.setAttribute('aria-busy',String(!!busy));}
    updateEditorUI();
    if(status) status.textContent=busy?'Обновление…':S.refreshFeedback?.scope===scope?S.refreshFeedback.text:'';
  }
  function refreshMessage(text, scope=readScope()) {
    S.refreshFeedback={scope,text}; updateRefreshUI();
    if(scope===readScope() && !document.querySelector?.('.refresh-feedback')) toast(text);
  }
  function refreshOutcome(old, st, data) {
    const h=stageHealth(st), has= h.has_data ?? (!!st?.teams?.length || Object.values(st?.public_matches||{}).some(a=>a.length));
    if (!has) return 'Не удалось загрузить данные. Повторите позже.';
    if (h.conflict || h.partial) return 'Часть данных уточняется. Показаны подтверждённые данные.';
    if (h.stale || !data.major?.updated_at || (!h.accepted_provider&&!h.provenance?.length&&!h.source)) return 'Новых подтверждённых данных пока нет. Показана сохранённая копия.';
    const prior=old?.match_data?.stages?.[st.key], oldStage=old?.stages?.find(x=>x.key===st.key);
    const changed=prior?.content_revision && h.content_revision ? prior.content_revision!==h.content_revision :
      JSON.stringify(oldStage)!==JSON.stringify(st);
    return changed || oldStage?.pick_revision!==st.pick_revision ? 'Данные обновлены · снимок сервера' : 'Данные актуальны · снимок сервера без изменений';
  }
  async function reload(silent, manual=false) {
    const scope=readScope();
    if(manual) {
      if(S.busy || S.steamBusy || S.groupBusy || S.shareBusy){refreshMessage('Дождитесь завершения текущего действия.');return;}
      if(Date.now()<S.retryAt){refreshMessage('Повторите через '+Math.ceil((S.retryAt-Date.now())/1000)+' сек.');return;}
      S.manualRead={scope}; S.refreshFeedback=null;
      if(S.loading){updateRefreshUI();return;} // join existing snapshot read
    }
    if (S.loading || S.busy || S.steamBusy || S.groupBusy || S.shareBusy || Date.now() < S.retryAt) return;
    S.loading = true;
    const epoch = ++S.requestEpoch;
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    S.readController = controller;
    const timeout = setTimeout(()=>controller?.abort(), 15000);
    const oldData=S.data, notifyGen=S.notifyGen; updateRefreshUI();
    try {
      const data = validState(await api('api/state', controller ? {signal:controller.signal, cache:'no-store'} : {cache:'no-store'}));
      if (epoch !== S.requestEpoch) return;
      // Ignore server clock alone when deciding whether to redraw.
      const before = S.data && JSON.stringify({...S.data,now:0,hltv:{...S.data.hltv,age:0}});
      const wasError = S.readError;
      // A read cannot roll back a newer snapshot for the same major.
      // Release v1.0 (BUG-36): unless the next read says the same. After the server's database was
      // restored from a copy, its snapshot has a smaller revision and keeps it: the second read in
      // a row with a smaller revision (the same or a later one) is taken. A single late answer of an
      // older read stays ignored.
      if(S.data?.major?.key===data.major?.key && Number.isFinite(data.major?.snapshot_revision) &&
         Number.isFinite(S.data?.major?.snapshot_revision) && data.major.snapshot_revision<S.data.major.snapshot_revision) {
        const seen=S.olderSnapshot;
        if(!(seen && seen.key===data.major.key && seen.from===S.data.major.snapshot_revision && data.major.snapshot_revision>=seen.revision)) {
          S.olderSnapshot={key:data.major.key,from:S.data.major.snapshot_revision,revision:data.major.snapshot_revision};
          if(S.manualRead) refreshMessage('Получен более ранний снимок. Данные сохранены.',S.manualRead.scope);
          return;
        }
      }
      S.olderSnapshot=null;
      applyState(data, notifyGen); S.failures = 0; S.retryAt = 0;
      const after = JSON.stringify({...data,now:0,hltv:{...data.hltv,age:0}});
      if (!silent || wasError || before !== after) render();
      if(S.manualRead?.scope===readScope()) refreshMessage(refreshOutcome(oldData,stage(),data),S.manualRead.scope);
      if (S.view==='group-connect' && !S.groupJoin && !S.groupBusy) await prepareGroup();
    } catch (e) {
      if (epoch !== S.requestEpoch) return;
      S.failures++;
      S.retryAt = Date.now() + Math.max((e.retryAfter||0)*1000, Math.min(120000, 2000*2**S.failures));
      if (e.status === 401 || e.status === 403) {
        // Never show a cached private profile after authorization is lost.
        authLost(e.code);
      } else if (!S.data) renderError(e.message);
      else { S.readError = true; S.groupRetry = !!S.groupChat && (S.view==='group-detail' || groupCardFromDetail()); S.groupDetail=null; S.groupList=null; S.groupError='Не удалось подтвердить доступ. Обновите список.'; render(); if (!S.manualRead && (!silent || S.failures === 1)) toast('Не удалось обновить. Показана последняя копия.'); }
      if(S.manualRead) refreshMessage('Не удалось обновить данные. Повторите через '+Math.ceil((S.retryAt-Date.now())/1000)+' сек.',S.manualRead.scope);
    } finally {
      clearTimeout(timeout);
      if (epoch === S.requestEpoch) { S.loading = false; S.readController = null; S.manualRead=null; updateRefreshUI(); }
      hideLoader();
    }
  }

  // -------------------------------------------------------------- render
  let tabsSig = '', headerRefresh = null;
  function clearTabs() { $tabs.innerHTML = ''; tabsSig = ''; }
  function hideHeader() {
    const top = $('appHeader');
    if (top) top.hidden = true;
    if ($('refreshSlot')) $('refreshSlot').innerHTML = '';
    if ($('refreshStatus')) $('refreshStatus').innerHTML = '';
    headerRefresh = null;
  }
  function freshKind(st) {
    const line = sourceLine(st);
    if (/недоступны/.test(line)) return 'bad';
    if (/уточняются|сохранённая копия/.test(line)) return 'warn';
    return /неизвестен/.test(line) ? 'none' : '';
  }
  // v1.3.2: the app header exists only on the two stage screens (Пики, Матчи).
  function renderHeader(st) {
    const top = $('appHeader');
    if (!top) return;
    const picks = S.view === 'main';
    const matches = READ_VIEWS.has(S.view) && S.view !== 'rules';
    top.hidden = !(picks || matches);
    if ($('pageTitle')) $('pageTitle').textContent = matches ? 'Матчи' : 'Pick’em';
    const actions = top.querySelector?.('.top-actions');
    if (actions) actions.hidden = !picks;
    if ($('freshRow')) $('freshRow').hidden = top.hidden;
    if ($('freshLine')) $('freshLine').textContent = sourceLine(st) + (matches ? ' · ' + zoneNote() : '');
    if ($('freshDot')) $('freshDot').className = 'dotg ' + (freshKind(st) || '');
    const want = !top.hidden;
    if (headerRefresh !== want) {
      headerRefresh = want;
      if ($('refreshSlot')) $('refreshSlot').innerHTML = want ? refreshControl() : '';
      if ($('refreshStatus')) $('refreshStatus').innerHTML = want ? refreshFeedbackNode() : '';
    }
  }
  // Keyboard focus survives a re-render: a control without an id (team tile,
  // slot, stage tab, action button) is found again by its data attributes.
  const FOCUS_KEYS = ['action', 'team', 'stage', 'stageKey', 'tab', 'chat', 'mode', 'cat', 'catSlot', 'slot', 'idx',
    'player', 'filter', 'category', 'seg', 'scope', 'detail', 'major', 'choice'];
  function focusSelector(el) {
    if (!el || !el.dataset || el === document.body || el.id) return null;
    const q = (v) => (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(v) : String(v).replace(/["\\]/g, '\\$&');
    const parts = FOCUS_KEYS.filter((k) => el.dataset[k] != null)
      .map((k) => '[data-' + k.replace(/[A-Z]/g, (c) => '-' + c.toLowerCase()) + '="' + q(el.dataset[k]) + '"]');
    // A team tile and the slot holding the same team differ only by data-action.
    return parts.length ? String(el.tagName || '').toLowerCase() + parts.join('') + (el.dataset.action == null ? ':not([data-action])' : '') : null;
  }
  function restoreFocus(el, selector) {
    if (!selector || el?.isConnected !== false) return;
    const now = document.activeElement;
    if (now && now !== document.body) return;
    try { document.querySelector(selector)?.focus?.({ preventScroll: true }); } catch (_) { /* invalid selector */ }
  }

  function render() {
    if (!S.data) return;
    const focused = document.activeElement, focusSel = focusSelector(focused);
    if(S.view==="admin"){renderAdmin();return;}
    document.body?.classList?.remove('admin-mode','no-nav');
    renderTabs();
    const st = stage();
    if (!st) { $view.innerHTML = '<p class="empty">Нет данных о мажоре</p>'; return; }
    let html = updateBanner();
    const review = S.view === 'review' && stageEditable(st) && !draft(st).conflict;
    if (S.view === 'group-connect') html += renderGroupConnect();
    else if (S.view === 'group-help') html += renderGroupHelp();
    else if (S.view === 'group-list') html += renderGroupList();
    else if (S.view === 'group-detail') html += renderGroupDetail(st);
    else if (S.view === 'group-player') html += renderGroupPlayer();
    else if (S.view === 'share-preview') html += renderShare();
    else if (S.view === 'shared') html += renderShared();
    else if (S.view==='rules') html += renderRules();
    else if (S.view==='diagnostics') html += renderDiagnostics();
    else if (S.view==='about') html += renderAbout();
    else if (READ_VIEWS.has(S.view)) html += renderPublicRead(st);
    else if (TAB_RENDER[S.view]) html += TAB_RENDER[S.view]();
    else if (S.view === 'steam') html += S.steamExpanded ? renderSteam() : renderProfile();
    else if (review) html += st.kind === 'swiss' ? renderReview(st) : renderPlayoffReview(st);
    else if (S.data.group && S.mode === 'group') html += statusCard(st) + segControl() + renderGroup(st);
    else if (st.kind === 'playoffs') html += renderPlayoffs(st);
    else html += renderSwiss(st);
    const stageScreen = (S.view === 'main' || (S.view === 'review' && !review)) || (READ_VIEWS.has(S.view) && S.view !== 'rules');
    $tabs.classList.toggle('hidden', !stageScreen);
    renderHeader(st);
    renderNav();
    if (S.view === 'ranking' && S.groupList === null && !S.groupListLoading && !S.groupListError) fetchGroupList();
    if (S.view === 'ranking' && !rtState().main && !rtState().mainLoading && !rtState().mainError) fetchRatingMain(true);
    if (S.view === 'archive' && !arState().list && !arState().loading && !arState().error) fetchArchive();
    const personal = $('personalShareBtn');
    if (personal) {
      personal.disabled = !st.picks || !st.share_allowed || S.readError;
      personal.title = !st.picks ? 'Сначала сохраните прогноз' : !st.share_allowed ? 'Прогноз пока закрыт для публикации' :
        S.drafts[st.key]?.dirty ? 'Будет опубликована сохранённая версия, не черновик' : 'Поделиться сохранённым прогнозом';
      personal.setAttribute?.('aria-label', 'Поделиться прогнозом');
      const hint=$('actionHint');
      if(hint){
        const reason=!st.picks?'Поделиться можно после сохранения прогноза.':!st.share_allowed?'Поделиться прогнозом можно после начала стадии.':S.readError?'Обновите данные перед публикацией.':S.drafts[st.key]?.dirty?'Поделиться можно сохранённой версией, не черновиком.':'';
        hint.textContent=reason;hint.hidden=personal.hidden||!reason||S.mode==='group'||S.view!=='main';
        if(reason)personal.setAttribute?.('aria-describedby','actionHint');else personal.removeAttribute?.('aria-describedby');
      }
    }
    // Preserve focus and selection of Steam inputs and keyboard controls during polling.
    const active = document.activeElement;
    const focusId = active?.id, sel = focusId && typeof active.selectionStart === 'number' ? [active.selectionStart,active.selectionEnd] : null;
    const scroll = window.scrollY;
    if ($view.innerHTML !== html && S.lastRender !== html) {
      $view.innerHTML = html; S.lastRender = html;
      mountAvatar();
      observeLayouts();
      if (focusId && $(focusId)?.focus) { $(focusId).focus({preventScroll:true}); if(sel) $(focusId).setSelectionRange?.(...sel); }
      if (scroll > 0) window.scrollTo(0, scroll);
    }
    restoreFocus(focused, focusSel);
    S.pop = null;
    updateClosingConfirmation();
    updateMainButton();
    updateBackButton();
    fitActions(); fitMatchGrids(); updateRefreshUI();armEditorDeadline(st);
  }

  function navPage() {
    const v = S.view;
    if (v === 'group-player' && S.groupPlayer?.from === 'main') return 'main';
    if (v.startsWith('group-')) return S.groupOrigin === 'ranking' ? 'ranking' : S.groupOrigin === 'main' ? 'main' : 'steam';
    if (['shared','share-preview','review'].includes(v)) return 'main';
    if (v === 'diagnostics' || v === 'about') return 'steam';
    if (v.startsWith('rating-')) return 'ranking';
    if (v.startsWith('archive-')) return 'archive';
    if (MEDAL_VIEWS.has(v)) return mdState().origin === 'archive-major' ? 'archive' : 'steam';
    if (v === 'rules') return S.rulesOrigin==='steam' ? 'steam' : READ_VIEWS.has(S.rulesOrigin) ? 'matches' : 'main';
    if (READ_VIEWS.has(v)) return 'matches';
    return v;
  }
  function renderNav() {
    const nav = $('bottomNav');
    nav.hidden = false;
    const page = navPage();
    nav.querySelectorAll?.('[data-page]').forEach(b => {
      const selected = b.dataset.page === page;
      b.classList.toggle('active', selected); b.setAttribute('aria-current', selected ? 'page' : 'false');
    });
  }
  function navigate(view) {
    if (!S.data) return;
    // Tapping the active root tab returns to its first screen.
    if (S.view === view) {
      if (view === 'steam' && S.steamExpanded) { S.steamExpanded = false; render(); window.scrollTo(0, 0); }
      return;
    }
    S.scrolls[S.view] = window.scrollY;
    const fromRules=S.view==='rules';
    if(view==='rules') {
      $('toast')?.classList?.remove('show');
      S.rulesOrigin=S.view;
      if(!window.history?.state?.pickemRules) window.history?.pushState?.({pickemRules:true},'');
    }
    S.refreshFeedback=null;
    S.groupEpoch++; S.share=null; S.groupDetail=null; S.groupPlayer=null; S.editorConfirm=null;
    S.view = view; S.mode = 'mine';
    if (view==='steam' && !fromRules) S.steamExpanded=false;
    if (view==='ranking') { S.groupListError=false; fetchGroupList(); rtState().mainError=false; fetchRatingMain(true); }
    if (view==='archive' && !arState().list) { arState().error=false; fetchArchive(); }
    if(fromRules){S.rulesOrigin='main';if(window.history?.state?.pickemRules)window.history.back();}
    render();
    window.scrollTo(0,S.scrolls[view] || 0);
    haptic('select');
  }
  // Rating tab: the user's group ratings (same private endpoint as «Мои беседы»).
  async function fetchGroupList() {
    if (!inTelegram || S.groupListLoading || !S.data) return;
    const epoch = ++S.groupListEpoch;
    S.groupListLoading = true;
    try {
      const response = await api('api/groups?places=1');
      if (epoch !== S.groupListEpoch || !S.data) return;
      S.groupList = response.groups; S.data.group_count = response.groups.length; S.groupListError = false;
    } catch (e) {
      if (epoch !== S.groupListEpoch) return;
      if (e.status === 401) { authLost(e.code); return; }
      S.groupListError = true;
    } finally {
      if (epoch === S.groupListEpoch) S.groupListLoading = false;
      if (S.data && S.view === 'ranking') render();
    }
  }
  // Release v1.0 (BUG-63): the version of a stage forecast that counts. After a late edit (saved
  // after the official deadline) it is the version saved before the deadline, or none, as in the
  // rating; st.picks and st.eval stay the late version, shown apart as «поздний, не в зачёт».
  const LATE_TITLE = 'Поздний прогноз · не в зачёт';
  function counted(st) {
    return st.late_pick ? { picks: st.official?.picks || null, eval: st.official?.eval || null } : { picks: st.picks, eval: st.eval };
  }
  function summary() {
    let points = 0, passes = 0, saved = 0, evaluated = 0;
    for (const st of stages()) {
      if (st.picks) saved++;
      const ev = counted(st).eval;
      if (ev && !st.open && !S.readError) { evaluated++; points += Number(ev.correct || 0);
        passes += st.kind === 'playoffs' ? Number(ev.challenges_done || 0) : Number(!!ev.passed); }
    }
    return {points,passes,saved,evaluated,stageTotal:S.data.stage_total ?? stages().length,passTotal:S.data.pass_total ?? stages().reduce((n,st)=>n+(st.kind==='playoffs'?3:1),0)};
  }
  function safeAvatar(raw) {
    try {const u=new URL(raw);return u.protocol==='https:' && ['t.me','telegram.org','www.telegram.org'].includes(u.hostname) &&
      !u.username && !u.password && !u.port && u.pathname.startsWith('/i/userpic/') && !u.hash;}
    catch (_) {return false;}
  }
  let avatarImage = null, avatarKey = null;
  function mountAvatar() {
    const slot=document.querySelector?.('#profileAvatar');
    if(!slot || !S.data) return;
    const url=S.data.user?.photo_url;
    const key=String(S.data.user?.id)+'|'+url;
    if (avatarKey!==key) { avatarImage=null;avatarKey=key; }
    if (!safeAvatar(url) || S.avatarFailed===key) return;
    if (!avatarImage) {
      const img=document.createElement('img');
      img.alt=''; img.referrerPolicy='no-referrer'; img.decoding='async';
      img.addEventListener('error',()=>{if(avatarKey===key){S.avatarFailed=key;avatarImage=null;}img.remove();},{once:true});
      img.src=url; avatarImage=img;
    }
    slot.append(avatarImage);
  }
  // Admin state is kept only in memory; no admin fetch until explicit entry.
  const A={tab:'overview',data:null,controller:null,epoch:0,loading:false,busy:false,error:'',notice:'',page:0,q:'',detail:null,category:'all',timer:null,scroll:0};
  const AT=[['overview','Обзор','home'],['tournament','Турнир','cup'],['sources','Данные','db'],['users','Люди','users'],['system','Система','gear']];
  const adminLabel=(v)=>({overview:'Обзор',tournament:'Турнир',sources:'Данные',users:'Люди',groups:'Люди',system:'Система',audit:'Журнал действий'}[v]||v);
  const adminSub=(v)=>({overview:'Состояние бота и данных',tournament:'Стадии и приём прогнозов',sources:'Источники матчей и Steam',users:'Игроки и беседы · только просмотр',groups:'Игроки и беседы · только просмотр',system:'Сервис, база, уведомления',audit:'Кто, что и когда изменил'}[v]||'');
  const stageStatus=v=>({open:'Ожидается',upcoming:'Ожидается',live:'Идёт',finished:'Завершена'}[v]||'Статус уточняется');
  const stageKind=v=>({live:'acc',finished:'ok'}[v]||'');
  const sourceLabel=v=>({auto:'Авто',hltv:'HLTV',pandascore:'PandaScore',mixed:'Смешанный'}[v]||'Нет данных');
  const modeLabel=v=>({auto:'Авто',locked:'Закрыт вручную',open:'Открыт вручную'}[v]||'Авто');
  const adminBtn=(act,label,primary=false,attrs='',disabled=false,ic='')=>'<button type="button" class="btn'+(primary?'':' secondary')+'" data-action="'+act+'" '+attrs+(disabled||A.busy?' disabled':'')+'>'+(ic?icon(ic):'')+'<span>'+esc(label)+'</span></button>';
  const adminActions=(...btns)=>'<div class="share-actions admin-actions" data-action-group="strict">'+btns.join('')+'</div>';
  const adminCard=(title,body,cls='')=>'<section class="panel admin-card'+(cls?' '+cls:'')+'">'+(title?secTitle(title):'')+body+'</section>';
  const adminLine=(label,value)=>kv(label,value??'Нет данных');
  const adminMetric=(label,value)=>'<div class="kpi-t admin-metric"><span>'+esc(label)+'</span><strong>'+esc(value??'—')+'</strong></div>';
  const adminStats=(c)=>'<div class="admin-metrics">'+adminMetric('Игроки',c.users)+adminMetric('Беседы',c.groups)+adminMetric('Прогнозы',c.forecasts)+adminMetric('Игроки с прогнозами',c.predictors)+'</div>';
  const adminTs=v=>v?fmtDate(Number(v)):'Нет данных';
  const adminLink=(tab,label,sub='',ic='chev')=>listRow({action:'admin-tab',attrs:'data-tab="'+tab+'"',lead:ic==='chev'?'':lead(ic),title:esc(label),sub:sub?esc(sub):''});
  const adminKV=(o)=>Object.entries(o||{}).map(([k,v])=>adminLine(STEAM_LABEL[k]?.[1]||k,v)).join('');
  const adminSeg=(items)=>'<div class="seg admin-seg" role="group" style="--seg-cols:'+items.length+'">'+items.join('')+'</div>';
  const segBtn=(act,label,on,attrs='',disabled=false)=>'<button type="button" data-action="'+act+'" class="'+(on?'active':'')+'" aria-pressed="'+!!on+'" '+attrs+(disabled||A.busy?' disabled':'')+'>'+label+'</button>';
  function intakeLabel(st){return st.open?(st.intake?.late?'Открыт вручную · поздние прогнозы':st.mode==='open'?'Открыт вручную':'Открыт'):st.mode==='locked'?'Закрыт вручную':'Закрыт';}
  function adminStage(st,full=false) {
    const head='<button type="button" class="stc-head" data-action="admin-detail" data-detail="'+esc(st.key)+'" aria-expanded="'+full+'">'+
      '<span class="t"><b>'+esc(st.title)+'</b><small>Официально: '+esc(stageStatus(st.status).toLowerCase())+' · '+esc(st.matches)+'/'+esc(st.total)+' '+plural(st.total,'матч','матча','матчей')+' · приём: '+esc(intakeLabel(st).toLowerCase())+'</small></span>'+
      pill(esc(modeLabel(st.mode)),st.mode==='auto'?'':'acc')+icon('chev')+'</button>';
    if(!full) return '<section class="stc admin-card">'+head+'</section>';
    const sk='data-stage="'+esc(st.key)+'"';
    return '<section class="stc on admin-card admin-stage-active">'+head+'<div class="stc-body">'+
      adminLine('Состав',st.teams+' '+plural(st.teams,'команда','команды','команд'))+adminLine('Матчи',st.matches+'/'+st.total)+
      adminLine('Дедлайн',adminTs(st.deadline)+(st.deadline_source?' · '+st.deadline_source:''))+adminLine('Steam',st.steam_lock_at?'закрытие '+adminTs(st.steam_lock_at):'по официальному дедлайну')+
      adminLine('Официальный приём',st.official_open?'Открыт':'Закрыт')+adminLine('HLTV event',st.event_id)+adminLine('PandaScore event',st.pandascore_event)+
      '<h3 class="sec-title">Приём прогнозов в боте</h3>'+
      // v1.3.1 section 13: «Открыть» is never disabled by time, status or roster.
      adminActions(
        adminBtn('admin-stage','Авто',st.mode==='auto',sk+' data-mode="auto" aria-pressed="'+(st.mode==='auto')+'"'),
        adminBtn('admin-stage','Закрыть',st.mode==='locked',sk+' data-mode="locked" aria-pressed="'+(st.mode==='locked')+'"'),
        adminBtn('admin-stage','Открыть',st.mode==='open',sk+' data-mode="open" aria-pressed="'+(st.mode==='open')+'"'))+
      '<p class="muted" style="margin-top:8px">Ручное открытие действует только в боте: официальный статус, дедлайн и Steam не меняются. Прогнозы после дедлайна считаются поздними.'+
      (st.intake&&!st.intake.roster_ready?' Состав стадии не подтверждён: сохранение прогнозов станет доступно после подтверждения состава.':'')+
      // 1.5.1 (FA-01): «Открыть» is the owner's «open by the source's bracket» when Steam has none
      (st.intake&&st.intake.reason==='bracket_unconfirmed'?' Сетка плей-офф взята из расписания источника и не подтверждена: «Авто» ждёт сетку Pick\'em Steam или playoffs.bracket в major.json. Если Steam недоступен, сверьте пары и половины с официальной сеткой и нажмите «Открыть»: прогнозы до дедлайна идут в зачёт.':'')+'</p>'+
      '<details class="disc"><summary>Состав команд ('+esc(st.roster.length)+')</summary><div class="admin-roster">'+st.roster.map(n=>'<span>'+esc(n)+'</span>').join('')+'</div></details>'+
      '<details class="disc"><summary>Матчи ('+esc(st.matches_detail.length)+')</summary>'+st.matches_detail.map(m=>adminLine(m.team1+' — '+m.team2,m.winner?(m.score||'Завершён')+' · '+m.winner:m.live?'LIVE':adminTs(m.time))).join('')+'</details>'+
      '</div></section>';
  }
  function adminSource(d,steam) {
    const selected=d.stages||{};
    const providers=['hltv','pandascore'].map(p=>{
      const info=Object.values(selected).map(x=>x.provider_health?.[p]).filter(Boolean);
      const unmapped=p==='pandascore'?Object.values(selected).reduce((n,x)=>n+(x.diagnosis?.pandascore?.unmapped?.length||0),0):0;
      return adminCard(sourceLabel(p),adminLine('Роль',d.source===p?'Принятые данные':d.source==='mixed'?'Возможен смешанный источник':'Резерв / ожидание')+
       adminLine('Состояние',p==='pandascore'&&!d.configured?'Не настроен':info.some(x=>x.status==='available')?'Есть успешные запросы':info.some(x=>['failed','backoff'].includes(x.status))?'Ошибка / пауза':'Нет данных')+
       adminLine('Последний успех',adminTs(Math.max(0,...info.map(x=>x.last_success||0))))+(p==='pandascore'&&unmapped?adminLine('Не сопоставлено команд',unmapped):''));
    }).join('');
    const stageRow=([key,s])=>'<div class="kv"><span>'+esc(key)+'</span><b>'+esc(sourceLabel(s.accepted_provider||s.source))+' · '+(s.conflict?'<span class="badge warn">Конфликт</span>':s.partial?'<span class="badge warn">Частично</span>':s.stale?'<span class="badge warn">Кэш</span>':'<span class="badge ok">Актуально</span>')+'</b></div>';
    return adminCard('Режим источника',adminSeg(['auto','hltv','pandascore'].map(m=>segBtn('admin-source',sourceLabel(m),d.mode===m,'data-mode="'+m+'"',m==='pandascore'&&!d.configured)))+
      adminLine('Принятые данные',sourceLabel(d.source))+adminLine('Обновлено',adminTs(d.last_success))+adminLine('Интервал, сек.',d.effective_seconds)+adminLine('Следующая попытка',adminTs(d.next_attempt))+
      adminActions(adminBtn('admin-refresh','Запросить обновление',true,'',false,'refresh')))+providers+
      adminCard('Стадии',Object.entries(selected).map(stageRow).join('')||'<p class="muted">Нет данных по стадиям.</p>')+
      adminCard('Steam',adminLine('Синхронизация',steam.enabled?'Настроена':'Не настроена')+adminLine('Событие',steam.event_id)+adminLine('Последний успех',adminTs(steam.last_success))+adminKV(steam.jobs)+adminLine('Проблемы соответствия',steam.issues))+
      adminCard('Интервал обновления','<label class="fld" for="adminInterval">Интервал, мин (пусто — авто)<input id="adminInterval" type="number" inputmode="numeric" min="1" max="1440" value="'+esc(d.requested_minutes??'')+'"></label>'+adminActions(adminBtn('admin-interval','Сохранить интервал')));
  }
  // v1.3.2 fix 2: the server asks Telegram whether each chat still exists (read-only getChat).
  // 1.4.0 fix 6: «missing» is Telegram's «chat not found»: the bot is not in that chat (any more)
  // or the chat is gone. Groups connected with the bot's card (kind «card») are listed too; they
  // need no bot in the chat and Telegram is not asked about them.
  // Short values keep the label column readable at 320 px; the explanation goes under the card.
  const CHAT_TG={ok:'Беседа есть',kicked:'Бот удалён из беседы',missing:'Беседа не найдена',migrated:'Стала супергруппой',unknown:'Проверить не удалось'};
  const CHAT_TG_NOTE={missing:'Telegram не находит беседу для бота: бота из неё удалили или беседу удалили. Рейтинг через карточку @бота работает и без бота в беседе.',
    kicked:'Бота удалили из беседы. Рейтинг через карточку @бота работает и без бота в беседе.',
    migrated:'Группа стала супергруппой: запись объединится с новой при следующем открытии.'};
  const chatState=(r)=>r.kind==='card'?'Через карточку':({kicked:'Бот удалён из беседы',missing:'Бот не в беседе',migrated:'Стала супергруппой'})[r.telegram]||(r.active?'Бот в беседе':'Неактивна');
  const groupSub=(r)=>r.kind==='card'?'Через карточку · в рейтинге: '+r.members:chatState(r)+' · связей: '+r.members;
  function adminCardGroup(r) {
    const names=(r.names||[]).map(n=>adminLine(n.name,n.count+' '+plural(n.count,'участник','участника','участников'))).join('')+(r.name_count>(r.names||[]).length?'<p class="muted">и ещё '+esc(r.name_count-r.names.length)+'</p>':'');
    return adminCard('Данные',adminLine('ID',r.id)+adminLine('Подключение','Карточкой @бота')+adminLine('Бот в беседе','Не нужен')+adminLine('В рейтинге беседы',r.members)+adminLine('Не участвуют в рейтинге',r.outside)+
        adminLine('Показывают прогнозы',r.shares)+adminLine('Самое раннее подключение',adminTs(r.since))+adminLine('Последнее подключение',adminTs(r.confirmed)))+
      adminCard('Названия у участников',names||'<p class="muted">Нет данных</p>')+
      '<p class="foot">Беседу, подключённую карточкой, бот знает только по её участникам: Telegram не сообщает боту ни название, ни состав такой беседы, поэтому каждый участник называет её сам. Если в ту же беседу добавлен и бот, в списке будет вторая запись — беседа с ботом: Telegram не связывает их между собой.</p>';
  }
  function adminPeople(d) {
    const groups=A.tab==='groups';
    if(A.detail){const r=d.rows.find(v=>v.id===A.detail);if(r)return '<section class="panel admin-card"><div class="prof"><div class="avatar" aria-hidden="true">'+esc(initials(r.name))+'</div><div class="who"><b>'+esc(r.name)+'</b><span class="muted">'+(groups?(r.kind==='card'?'Беседа через карточку @бота':'Беседа с ботом'):'Игрок')+'</span></div></div></section>'+
      (groups&&r.kind==='card'?adminCardGroup(r):
      adminCard('Данные',adminLine('ID',r.id)+(groups?adminLine('Связанных участников',r.members)+adminLine('Режим',r.quiet)+adminLine('По записи бота',r.active?'Бот в беседе':'Бот вышел или удалён')+adminLine('Проверка в Telegram',CHAT_TG[r.telegram]||CHAT_TG.unknown):adminLine('Имя пользователя',r.username||'Нет данных')+adminLine('Стадий с пиками',r.stages)+adminLine('Steam',r.steam?'Привязан':'Не привязан')+adminLine('Связанных бесед',r.groups)+adminLine('Обновление записи',adminTs(r.updated))))+
      (groups&&r.kind!=='card'&&CHAT_TG_NOTE[r.telegram]?'<p class="foot">'+esc(CHAT_TG_NOTE[r.telegram])+'</p>':''))+
      '<p class="foot">Раздел только для просмотра: изменить данные игрока или беседы отсюда нельзя.</p>';}
    return adminSeg([segBtn('admin-tab','Игроки · '+esc(d.counts.users),!groups,'data-tab="users"'),segBtn('admin-tab','Беседы · '+esc(d.counts.groups),groups,'data-tab="groups"')])+
      adminCard('Поиск','<label class="sr-only" for="adminSearch">Поиск</label><input id="adminSearch" type="text" maxlength="80" placeholder="Имя или название" value="'+esc(A.q)+'" autocomplete="off">'+adminActions(adminBtn('admin-clear','Очистить'),adminBtn('admin-search','Найти',true,'',false,'search')))+
      adminCard((groups?'Беседы':'Игроки')+' · найдено: '+d.rows.length+(d.more?'+':''),d.rows.length?d.rows.map(r=>listRow({action:'admin-detail',attrs:'data-detail="'+esc(r.id)+'"',cls:'adm-person',lead:'<span class="av" aria-hidden="true">'+esc(initials(r.name))+'</span>',title:esc(r.name),sub:esc(groups?groupSub(r):(r.steam?'Steam привязан':'Steam не привязан')+' · стадий: '+r.stages)})).join(''):'<p class="muted">Записей нет</p>')+
      adminActions(adminBtn('admin-prev','Назад',false,'',A.page===0),adminBtn('admin-next','Далее',false,'',!d.more))+'<p class="page-note">Страница '+(A.page+1)+'</p>';
  }
  // Release v1.0 (BUG-24, BUG-54, N4): background tasks; the ones in trouble are named under the line.
  function adminTasks(t){
    if(!Array.isArray(t)||!t.length)return '';
    const bad=t.filter(x=>x.state==='waiting'||x.state==='stalled'), failed=bad.filter(x=>x.state==='waiting').length;
    if(!bad.length)return adminLine('Фоновые задачи','Работают ('+t.length+')');
    return adminLine('Фоновые задачи',[failed?'сбой: '+failed:'',bad.length-failed?'нет пульса: '+(bad.length-failed):''].filter(Boolean).join(' · '))+
      '<p class="foot">'+bad.map(x=>esc(x.name+': '+(x.state==='stalled'?'нет пульса':'сбой'+(x.error?' ('+x.error+')':''))+(x.restarts?', перезапусков '+x.restarts:''))).join('<br>')+'</p>';
  }
  function adminSystem(d) {
    return adminCard('Сервис',adminLine('Версия',versionLabel(d.release,d.version))+adminLine('Время работы, мин.',Math.floor(d.uptime/60))+adminLine('Беседы',d.quiet)+adminLine('Inline',d.inline)+
      adminTasks(d.tasks)+(d.damaged_picks?.count?adminLine('Повреждённые прогнозы',d.damaged_picks.count):''))+
      adminCard('SQLite',adminLine('База, КБ',Math.round(d.storage.db/1024))+adminLine('WAL, КБ',Math.round(d.storage.wal/1024))+adminLine('Страницы',d.pages.page_count)+adminLine('Свободные',d.pages.freelist_count)+(Number.isFinite(d.storage.free)?adminLine('Свободно на диске, МБ',Math.floor(d.storage.free/1048576)+(d.storage.low?' — мало места':'')):''))+
      adminCard('Резервная копия',adminLine('Последняя',d.storage.last_backup)+adminLine('Хранение копий',d.backup_keep)+adminLine('Ошибка',d.storage.error||'Не зарегистрирована')+adminActions(adminBtn('admin-backup','Создать бэкап',false)))+
      adminCard('Уведомления','<label class="tgl" for="adminOpening"><span>Открытие прогнозов<small>Сообщение игрокам, когда открывается приём</small></span><input type="checkbox" class="switch-input" id="adminOpening" '+(d.notifications.open?'checked':'')+'></label>'+
        '<label class="fld" for="adminReminder">Напоминание до дедлайна, мин (0 — выкл.)<input id="adminReminder" type="number" inputmode="numeric" min="0" max="1440" value="'+esc(d.notifications.minutes)+'"></label>'+adminActions(adminBtn('admin-notifications','Сохранить'))+
        adminLine('Подавлено сообщений',d.notifications.counts.suppressed_picks)+adminLine('Успешных событий',d.notifications.counts.event_success)+
        (d.notifications.private?adminPrivate(d.notifications.private):''))+
      adminCard('Медиа-кэш',adminLine('Карточки',d.media.enabled?'Включены':'Отключены')+adminLine('Записей',d.media.rows+'/'+d.media.limit)+adminLine('Очередь',d.media.queue)+adminLine('Ожидают очистки',d.media.staging.pending||0)+adminLine('Просрочено',d.media.staging.overdue||0)+adminLine('Неопределённая загрузка',d.media.uncertain?'Нужна проверка':'Нет')+adminLine('Попаданий в кэш',d.media.metrics.hits??0)+adminLine('Загрузок',d.media.metrics.uploads??0))+
      (d.diagnostics?adminLaunchCard(d.diagnostics):'')+
      adminCard('Журнал и диагностика',adminLink('audit','Журнал действий','Кто, что и когда изменил','list')+adminLink('sources','Источники и Steam','Режим, интервал, очередь','db'));
  }
  // 1.4.0 fix 10: stage notifications in private chats (players' own choice in Профиль).
  function adminPrivate(p){
    return '<h3 class="sub-title">В личке</h3>'+adminLine('Включили',p.subscribers)+adminLine('Заблокировали бота',p.blocked)+
      adminLine('В очереди',p.queue)+adminLine('Отправлено с запуска',p.sent)+(p.errors?adminLine('Не доставлено',p.errors):'');
  }
  // v1.3.1: redacted launch/inline/group diagnostics (codes and counters only).
  function adminLaunchCard(g){
    const pairs=o=>Object.entries(o||{}).filter(([,v])=>v).sort((a,b)=>b[1]-a[1]).slice(0,12).map(([k,v])=>k+': '+v).join(', ')||'—';
    const i=g.inline||{}, c=i.counts||{};
    return adminCard('Запуск, inline и логотипы',adminLine('Сборка',(g.build||'—')+' · протокол '+(g.protocol??'—'))+
      adminLine('Inline',i.enabled?'Доступен':'Недоступен'+(i.reason?' ('+i.reason+')':''))+
      adminLine('Inline-запросы',(c.count||0)+' · ошибок '+(c.error||0)+' · отброшено '+(c.dropped||0))+
      adminLine('Ошибки inline',pairs(i.errors))+adminLine('Типы запросов',pairs(i.kinds))+
      adminLine('Коды запуска и бесед',pairs(g.launch))+
      adminLine('Логотипы',(g.logos?.approved??0)+' одобрено · '+(g.logos?.rejected??0)+' отклонено')+
      (Number.isInteger(g.logos?.teams)?adminLogos(g.logos):''));
  }
  // 1.4.0 fix 3: which teams of the running Major have a logo, and the downloads from HLTV.
  // 1.4.0 fix 7: why each team still has no logo (team_logos.status «reasons»), under the lines.
  const LOGO_REASON={no_id:'нет номера команды HLTV в данных',no_address:'на страницах HLTV нет адреса логотипа',
    queued:'ждёт загрузки',paused:'HLTV попросил паузу, загрузка позже',failed:'не загрузился'};
  function logoReason(r){
    let text=LOGO_REASON[r.code]||String(r.code||'');
    if(r.kind)text+=' ('+r.kind+')';
    if((r.code==='failed'||r.code==='no_address')&&Number(r.next)>0)   // the retry time stays on one line
      text+=', повтор\u00a0'+fmtDate(Number(r.next)).replace(/ /g,'\u00a0');
    return String(r.name||'')+': '+text;
  }
  function adminLogos(l){
    const reasons=Array.isArray(l.reasons)?l.reasons:[];
    return adminLine('Логотипы команд',l.with_logo+' из '+l.teams+' · своих PNG '+l.own+' · загружено '+l.stored)+
      adminLine('Без логотипа',l.missing_count?(l.missing||[]).join(', ')+(l.missing_count>(l.missing||[]).length?' и ещё '+(l.missing_count-l.missing.length):''):'—')+
      adminLine('Изображений в базе',l.images+(l.retrying?' · ждут повтора '+l.retrying+(l.last_error?' ('+l.last_error+')':''):''))+
      (l.svg?'':adminLine('SVG','нет пакета resvg-py: логотипы HLTV в SVG ждут его установки (requirements.txt)'))+
      (reasons.length?'<p class="foot admin-logo-reasons">'+reasons.map(r=>esc(logoReason(r))).join('<br>')+'</p>':'');
  }
  // Release v1.0: ops written by the bot itself. «archive-correct» (BUG-03): the offline command
  // that corrects a past Major; «source-mapping» (BUG-127): the owner's PandaScore team ID from
  // major.json taken; «event-move» (BUG-46): /setevent gave a stage another HLTV event.
  const AUDIT_OP={refresh:'Обновление данных','stage-mode':'Приём прогнозов','source-mode':'Режим источника',interval:'Интервал обновления',backup:'Резервная копия',notifications:'Уведомления','chat-migrate':'Беседа стала супергруппой',
    'archive-correct':'Исправление архива','source-mapping':'Сопоставление команд источника','event-move':'Смена события HLTV'};
  const AUDIT_STATUS={success:['ok','Выполнено'],queued:['info','Запрос принят'],running:['info','Обновляем…'],unknown:['warn','Не подтверждено'],rejected:['bad','Отклонено']};
  function adminAudit(d){
    return adminSeg([['all','Все'],['tournament','Турнир'],['sources','Данные'],['system','Система']].map(([k,t])=>segBtn('admin-filter',t,A.category===k,'data-category="'+k+'"')))+
      adminCard('',d.rows.length?d.rows.map(r=>{const s=AUDIT_STATUS[r.status]||['',r.status];return '<details class="au admin-audit"><summary><div class="row2"><b>'+esc(AUDIT_OP[r.op]||r.op)+(r.target?' · '+esc(r.target):'')+'</b>'+pill(esc(s[1]),s[0])+'</div>'+
        '<div class="row2"><span class="muted">'+esc(adminTs(r.at))+' · '+esc(r.actor)+'</span>'+icon('chev','chev')+'</div></summary><div class="det">'+adminLine('Было',r.old_value)+adminLine('Стало',r.new_value)+adminLine('Код',r.code)+adminLine('Операция',r.id)+'</div></details>';}).join(''):'<p class="muted">Действий пока нет</p>')+
      adminActions(adminBtn('admin-prev','Назад',false,'',A.page===0),adminBtn('admin-next','Далее',false,'',!d.more));
  }
  function renderAdmin(){
    if(!S.data?.can_access_admin){exitAdmin();return;}
    const focusedBefore=document.activeElement,focusSel=focusSelector(focusedBefore);
    $tabs.classList.add('hidden');$('bottomNav').hidden=true;hideHeader();
    document.body?.classList?.add('admin-mode');
    setMain('',false,false);tg?.BackButton?.show?.();
    const d=A.data;let content='';
    if(d){
      if(A.tab==='overview')content='<div class="pills">'+pill('Сервис отвечает','ok')+pill((d.release?esc(d.release)+' · ':'')+'v'+esc(d.version)+(S.data.build?' · '+esc(S.data.build):''))+'</div>'+
        adminCard('Турнир',adminLine('Мажор',d.major)+adminLine('Текущая стадия',d.stage.title+' · '+stageStatus(d.stage.status))+adminLine('Приём в боте',intakeLabel(d.stage))+adminLine('Матчи',d.stage.matches+'/'+d.stage.total)+adminLink('tournament','Управление турниром','Приём прогнозов по стадиям','cup'))+
        adminStats(d.counts)+
        adminCard('Данные',adminLine('Принятые данные',sourceLabel(d.data.source))+adminLine('Последний успех',adminTs(d.data.last_success))+adminLine('Ошибки snapshot',d.errors)+adminLine('Состояние',d.data.stale?'Сохранённая копия':'Данные актуальны')+
          adminActions(adminBtn('admin-refresh','Запросить обновление',true,'',false,'refresh'),adminBtn('admin-tab','Диагностика',false,'data-tab="sources"')))+
        adminCard('Система',adminLine('Резервная копия',d.storage.last_backup)+adminLink('system','Системные проверки','Сервис, база, уведомления, медиа','gear'));
      else if(A.tab==='tournament')content=adminCard('',adminLine('Мажор',d.major)+adminLine('Автопереход',d.major_auto===null?'Нет данных':d.major_auto?'Вкл.':'Выкл.'))+d.stages.map(st=>adminStage(st,A.detail===st.key)).join('');
      else if(A.tab==='sources')content=adminSource(d.data,d.steam);
      else if(['users','groups'].includes(A.tab))content=adminPeople(d);
      else if(A.tab==='audit')content=adminAudit(d);
      else content=adminSystem(d);
    }
    if(d?.refresh_job&&['overview','sources'].includes(A.tab)){
      const j=d.refresh_job;
      const status=({queued:['info','Запрос принят'],running:['info','Обновляем…'],changed:['okb','Данные обновлены'],unchanged:['okb','Изменений нет'],partial:['','Частично: сохранён последний принятый набор'],rejected:['bad','Запрос отклонён или пауза'],unknown:['','Обновление не подтверждено']})[j.status]||['',j.status];
      content=banner(status[0],status[0]==='okb'?'check':status[0]==='bad'?'alert':'refresh',status[1],esc(adminTs(j.at)))+content;
    }
    const active=A.tab==='groups'?'users':A.tab==='audit'?'system':A.tab;
    const html='<div class="admin-shell"><div class="admin-top"><button type="button" class="ib admin-back" data-action="admin-back" aria-label="Назад">'+icon('back')+'</button><b>Pick’em</b><span class="chip-a">ADMIN</span></div>'+
      '<div class="page-head"><div class="hrow"><h1 class="page-title">'+esc(adminLabel(A.tab))+'</h1></div><p class="page-sub">'+esc(adminSub(A.tab))+'</p></div>'+
      (A.loading&&!d?'<section class="panel" role="status"><div class="sk" style="height:14px;width:45%;margin-bottom:10px"></div><div class="sk" style="height:14px;width:70%;margin-bottom:10px"></div><div class="sk" style="height:14px;width:55%"></div><p class="sr-only">Загрузка…</p></section>':'')+
      (A.error?banner('bad','alert','Не удалось загрузить раздел',esc(A.error),adminActions(adminBtn('admin-reload','Повторить',false,'',false,'refresh'))):'')+
      (A.notice?'<div class="admin-notice" role="status">'+banner('neutral','info',A.notice,'')+'</div>':'')+content+
      '<nav class="bottom-nav admin-nav" aria-label="Администрирование">'+AT.map(([t,l,i])=>'<button type="button" data-action="admin-tab" data-tab="'+t+'" class="'+(active===t?'active':'')+'" aria-current="'+(active===t?'page':'false')+'">'+icon(i)+l+'</button>').join('')+'</nav></div>';
    if(S.lastRender!==html){
      const focused=document.activeElement;const activeField=focused?.id?.startsWith('admin')?{id:focused.id,value:focused.value,checked:focused.checked}:null;
      $view.innerHTML=html;S.lastRender=html;observeLayouts();
      if(activeField&&$(activeField.id)){const el=$(activeField.id);el.value=activeField.value;if(el.type==='checkbox')el.checked=activeField.checked;el.focus?.({preventScroll:true});}
    }
    restoreFocus(focusedBefore,focusSel);
    fitActions();
  }
  function adminAbort(){A.epoch++;A.controller?.abort();A.controller=null;A.loading=false;clearTimeout(A.timer);A.timer=null;}
  function exitAdmin(){
    adminAbort();A.data=null;A.detail=null;A.error='';A.notice='';A.q='';A.page=0;A.busy=false;
    document.body?.classList?.remove('admin-mode');
    S.view='steam';S.lastRender='';if(S.data){render();window.scrollTo(0,A.scroll);}
  }
  async function adminLoad(){
    if(S.view!=='admin'||document.hidden||A.loading||A.busy)return;
    A.loading=true;A.error='';const e=++A.epoch;A.controller=new AbortController();renderAdmin();
    const q=new URLSearchParams({page:String(A.page),q:A.q,category:A.category});
    const timer=setTimeout(()=>A.controller?.abort(),12000);
    try{const d=await api('api/admin/'+A.tab+'?'+q,{signal:A.controller.signal});
      if(S.view==='admin'&&e===A.epoch){A.data=d;if(A.tab==='tournament'&&A.expandDefault){A.expandDefault=false;A.detail=(d.stages.find(s=>s.key===S.data?.current)||d.stages[0])?.key||null;}}
    }catch(err){if(e!==A.epoch)return;
      if(err.status===401||err.status===403){if(S.data)S.data.can_access_admin=false;exitAdmin();toast('Доступ к разделу недоступен.');return;}
      A.error=err.message;A.data=null;
    }finally{clearTimeout(timer);if(e===A.epoch&&S.view==='admin'){A.loading=false;A.controller=null;renderAdmin();
      A.timer=setTimeout(adminLoad,['queued','running'].includes(A.data?.refresh_job?.status)?3000:30000);}}
  }
  function adminTab(tab){
    if(!['overview','tournament','sources','users','groups','system','audit'].includes(tab))return;
    adminAbort();A.tab=tab;A.data=null;A.detail=null;A.expandDefault=tab==='tournament';A.page=0;A.q='';A.notice='';A.error='';renderAdmin();window.scrollTo(0,0);adminLoad();
  }
  function enterAdmin(){if(!inTelegram||S.readError||!S.data?.can_access_admin)return;A.scroll=window.scrollY;S.view='admin';adminTab('overview');}
  function adminBack(){if(A.detail&&['users','groups'].includes(A.tab)){A.detail=null;renderAdmin();return;}if(A.tab==='audit'){adminTab('system');return;}exitAdmin();}
  async function adminMutation(action,fields,message){
    if(A.busy||!A.data||S.view!=='admin')return;
    const revision=A.data.revision,epoch=A.epoch;
    const run=async()=>{
      if(S.view!=='admin'||epoch!==A.epoch||A.busy)return;
      A.busy=true;clearTimeout(A.timer);A.notice='Выполняем…';renderAdmin();
      try{
        const result=await api('api/admin/actions/'+action,{method:'POST',body:JSON.stringify({revision,confirm:true,...fields})});
        if(S.view==='admin'&&epoch===A.epoch)A.notice=result.status==='queued'?'Запрос принят. Проверяйте время последнего обновления.':'Операция выполнена.';
      }catch(err){if(epoch!==A.epoch)return;if(err.status===401||err.status===403){S.data.can_access_admin=false;exitAdmin();toast('Доступ к разделу недоступен.');return;}A.notice=err.message;}
      finally{if(epoch===A.epoch&&S.view==='admin'){A.busy=false;await adminLoad();}}
    };
    if(message)confirmAction(message,run,{title:'Подтвердите действие',ok:'Подтвердить'});else run();
  }
  function adminClick(action){
    const a=action.dataset.action;
    if(a==='admin-enter'){enterAdmin();return;}
    if(S.view!=='admin'||A.busy)return;
    if(a==='admin-tab')adminTab(action.dataset.tab);
    else if(a==='admin-back')adminBack();
    else if(a==='admin-detail'){
      if(A.tab==='tournament'){A.detail=A.detail===action.dataset.detail?null:action.dataset.detail;renderAdmin();return;}
      A.detail=action.dataset.detail;renderAdmin();window.scrollTo(0,0);}
    else if(a==='admin-reload')adminLoad();
    else if(a==='admin-prev'||a==='admin-next'){A.page+=a==='admin-prev'?-1:1;A.data=null;adminLoad();}
    else if(a==='admin-search'||a==='admin-clear'){A.q=a==='admin-clear'?'':$('adminSearch').value;A.page=0;A.data=null;adminLoad();}
    else if(a==='admin-filter'){if(A.category===action.dataset.category)return;A.category=action.dataset.category;A.page=0;A.data=null;adminLoad();}
    else if(a==='admin-refresh')adminMutation('refresh',{},null);
    else if(a==='admin-backup')adminMutation('backup',{},'Создать резервную копию SQLite с текущим сроком хранения?');
    else if(a==='admin-stage'){const st=A.data.stages.find(s=>s.key===action.dataset.stage);const m=action.dataset.mode;
      if(st.mode===m){toast('Уже действует режим «'+modeLabel(m)+'».');return;}
      const effect=m==='open'?' Открыть приём в боте вручную? Официальный дедлайн Steam не изменится. Прогнозы после дедлайна считаются поздними.':m==='locked'?' Приём в боте будет закрыт.':' Приём будет следовать официальному статусу и дедлайну.';
      adminMutation('stage-mode',{stage:st.key,mode:m},st.title+': '+modeLabel(st.mode)+' → '+modeLabel(m)+'.'+effect+' Прогнозы не удаляются. Подтвердить?');}
    else if(a==='admin-source'){if(A.data.data.mode===action.dataset.mode)return;adminMutation('source-mode',{mode:action.dataset.mode},'Источник: '+sourceLabel(A.data.data.mode)+' → '+sourceLabel(action.dataset.mode)+'. Принятые данные сохраняются. Подтвердить?');}
    else if(a==='admin-interval'){const val=$('adminInterval').value;adminMutation('interval',{minutes:val===''?null:Number(val)},'Изменить интервал обновления данных на '+(val||'авто')+'?');}
    else if(a==='admin-notifications')adminMutation('notifications',{open:$('adminOpening').checked,minutes:Number($('adminReminder').value)},'Сохранить настройки уведомлений? Режим бесед не изменится.');
  }
  function renderProfile() {
    const u=S.data.user || {}, s=S.data.steam || {};
    const name=[u.first_name,u.last_name].filter(Boolean).join(' ') || 'Игрок';
    const jobs=Object.values(s.jobs||{});
    const waiting=jobs.some(steamActive), parked=jobs.some(steamWaits), conflict=jobs.some(steamConflict);
    const kept=Object.values((s.report&&s.report.stages)||{}).some(steamKept);
    const failed=jobs.some(j=>['failed','expired'].includes(j.status)&&!steamConflict(j));
    const steamPill=!s.enabled?pill('Недоступен'):!s.linked?pill(s.relink?'Нужен новый код':'Не привязан',s.relink?'warn':''):failed?pill('Ошибка','bad'):conflict||kept?pill('Не совпадает с игрой','warn'):waiting?pill('В очереди','info'):parked?pill('Ждёт Steam','info'):pill('Привязан','ok');
    const steamText=!s.enabled?'Синхронизация со Steam не настроена владельцем бота.':!s.linked?(s.relink?'Начался новый мажор. Код Steam действует только для одного мажора, поэтому для нового нужен новый код.':'Привяжите Steam, чтобы прогнозы из бота попадали в игру, а прогнозы из игры — сюда.'):
      waiting?'Синхронизация в очереди. Статус обновится автоматически.':failed?'Есть ошибки синхронизации. Подробности — в управлении Steam.':
      conflict?'Прогноз в боте не совпадает с игрой. Выберите, какой оставить, в управлении Steam.':
      kept?'Прогноз в боте не совпадает с игрой. Подробности — в управлении Steam.':
      parked?'Steam ещё не открыл приём для ботов. Бот отправит прогноз сам, как только Steam откроет.':
      s.last_success?'Pick’em в CS2 синхронизирован · проверено '+fmtDate(s.last_success):'Pick’em в CS2 привязан.';
    return '<div class="page-head"><div class="hrow"><h1 class="page-title">Профиль</h1></div></div>'+
      '<section class="panel"><div class="prof"><div class="avatar" id="profileAvatar">'+esc(initials(name))+'</div><div class="who"><b>'+esc(name)+'</b>'+
      '<span class="muted profile-user">'+(u.username?'@'+esc(u.username)+' · ':'')+'Профиль Telegram</span></div></div></section>'+
      (()=>{const q=summary();return '<section class="panel">'+secTitle('Мой Pick’em')+kv('Стадий с прогнозами',q.saved+' из '+q.stageTotal)+
        kv('Зачётов турнира',q.evaluated?q.passes+' из '+q.passTotal:'Итогов пока нет')+'</section>';})()+
      mdMerits(S.data.medal,{own:true})+
      '<section class="panel steam-panel"><div class="row2"><h2 class="card-title'+(s.linked?' profile-linked':'')+'">Steam</h2>'+steamPill+'</div><p class="muted" style="margin-top:4px">'+esc(steamText)+'</p>'+
      (s.enabled?actionGroup((s.linked?button('steam-sync','Синхронизировать',{icon:'refresh',disabled:S.steamBusy}):'')+button('steam-manage',s.linked?'Управление Steam':'Привязать Steam',{kind:s.linked?'secondary':'',icon:s.linked?'':'pad'}),'strict','profile-actions'):'')+'</section>'+
      '<section class="panel">'+secTitle('Сообщество')+listRow({action:'my-groups',lead:lead('group'),title:'Мои беседы',sub:'Рейтинги с друзьями',value:S.data.group_count!=null?esc(S.data.group_count):''})+'</section>'+
      notifyPanel()+
      (S.data.can_access_admin&&!S.readError?'<section class="panel admin-entry">'+secTitle('Администрирование')+listRow({action:'admin-enter',lead:lead('shield'),title:'Админ-панель',sub:'Турнир, данные, люди, система',value:'<span class="chip-a">ADMIN</span>'})+'</section>':'')+
      '<section class="panel">'+secTitle('Помощь')+listRow({action:'rules',lead:lead('book'),title:'Правила Pick’em'})+listRow({action:'diagnostics',lead:lead('pulse'),title:'Диагностика',sub:'Отчёт без личных данных'})+
        listRow({action:'about',lead:lead('info'),title:'О боте',sub:'Фанатский проект, сделан с ИИ'})+'</section>'+
      '<p class="version-line">Версия '+esc(versionLabel(S.data.release,S.data.version||'—'))+' · сборка '+esc(S.data.build||PAGE_BUILD||'—')+'</p>';
  }
  // 1.4.0 fix 10: stage notifications in the private chat with the bot, only by the player's own
  // choice. What they bring follows the owner's settings (admin «Уведомления»).
  function remindWords(min) {
    const h = Math.floor(min / 60), m = min % 60;
    return h ? h + ' ч' + (m ? ' ' + m + ' мин' : '') : m + ' мин';
  }
  function notifyWhat(n) {
    const parts = [];
    if (n.open) parts.push('открытие приёма');
    if (n.remind_minutes > 0) parts.push('напоминание за ' + remindWords(n.remind_minutes) + ' до дедлайна');
    parts.push('ваши итоги');
    return parts.length > 1 ? parts.slice(0, -1).join(', ') + ' и ' + parts[parts.length - 1] : parts[0];
  }
  function notifyPanel() {
    const n = S.data && S.data.notify;
    if (!n) return '';   // an older server without the setting
    return '<section class="panel notify-panel">' + secTitle('Уведомления') +
      '<label class="tgl"><span>Сообщения о стадиях<small>Бот напишет в личный чат: ' + esc(notifyWhat(n)) + '</small></span>' +
      '<input type="checkbox" class="switch-input" data-action="notify"' + (n.on ? ' checked' : '') + (S.notifyBusy ? ' disabled' : '') + '></label>' +
      (!n.on && n.reason === 'blocked' ? banner('', 'alert', 'Бот не смог написать вам',
        'Похоже, бота остановили или заблокировали в личном чате. Откройте чат с ботом и включите уведомления снова.') : '') +
      '</section>';
  }
  // Telegram 6.9+: the player lets the bot write to them (needed when the Mini App was opened
  // without a chat with the bot, e.g. from a group or a direct link). Older clients and a
  // browser skip it: the server's confirmation message then shows whether the bot can write.
  function askWriteAccess() {
    return new Promise((resolve) => {
      try {
        if (!tg || typeof tg.requestWriteAccess !== 'function' || !tg.isVersionAtLeast?.('6.9')) { resolve(true); return; }
        tg.requestWriteAccess((granted) => resolve(!!granted));
      } catch (_) { resolve(true); }
    });
  }
  async function setNotify(on) {
    const n = S.data && S.data.notify;
    if (!n || S.notifyBusy) { render(); return; }
    S.notifyBusy = true; render();
    try {
      if (on && !n.write_access && !(await askWriteAccess())) {
        haptic('warning'); toast('Без разрешения бот не сможет писать вам в личку'); return;
      }
      const d = await api('api/notify', { method: 'POST', body: JSON.stringify({ on }) });
      // Release v1.0 (BUG-125): a state asked for before this answer no longer changes the switch.
      if (S.data) { S.data.notify = { ...S.data.notify, ...d.notify }; S.notifyGen++; }
      haptic('success');
      // Release v1.0 (BUG-106): the message follows the answer (the repeat of a request answers the
      // player's current choice), not the position of the switch that was pressed.
      const turnedOn = typeof d.notify?.on === 'boolean' ? d.notify.on : on;
      toast(!turnedOn ? 'Уведомления о стадиях выключены' : d.confirmed ? 'Уведомления включены: бот написал вам в личку' : 'Уведомления о стадиях включены');
    } catch (e) {
      if (e.status === 401) { authLost(e.code); return; }
      haptic('error');
      toast(e.message || 'Не удалось сохранить. Попробуйте ещё раз.');
      // 409: Telegram refused the confirmation, the server kept notifications off.
      if (e.status === 409 && S.data && S.data.notify) { S.data.notify = { ...S.data.notify, on: false, reason: 'blocked' }; S.notifyGen++; }
    } finally {
      S.notifyBusy = false;
      if (S.data) render();
    }
  }
  // «О боте» (v1.3.2 fix 2): texts are built into the page, so the screen needs no server data.
  // Release v1.0: the public name of the release next to the code version: «Release v1.0 (1.5.0)».
  function versionLabel(release, version) { return release ? release + ' (' + version + ')' : version; }
  // Version and bot name come from the page itself; the match source is the one in the «Матчи» header.
  function renderAbout() {
    const pageVersion = /^[0-9][0-9A-Za-z.+-]*$/.test(META('pickem-version')) ? META('pickem-version') : '';
    const version = S.data?.version || pageVersion || '—', bot = META('pickem-bot');
    const steam = !!S.data?.steam?.enabled;
    const source = ({hltv:'HLTV',pandascore:'PandaScore',mixed:'HLTV и PandaScore'})[matchSource(stage())] || 'Уточняется';
    const head = (ic, title) => '<div class="ab-h"><span class="ab-i" aria-hidden="true">' + icon(ic) + '</span><h2 class="card-title">' + esc(title) + '</h2></div>';
    const tag = (ic, text) => '<span class="pill acc">' + icon(ic) + '<span>' + esc(text) + '</span></span>';
    const made = (ic, text) => '<div>' + icon(ic) + '<span>' + esc(text) + '</span></div>';
    return pageHead('О боте', '', { action: 'profile', label: 'Профиль' }) +
      '<section class="panel ab-hero"><div class="ab-mark" aria-hidden="true">' + icon('target') + '</div><h2>Pick’em</h2>' +
      '<p class="muted">Прогнозы на мажоры CS2 в Telegram</p>' +
      '<p class="muted">' + (/^[A-Za-z0-9_]{5,32}$/.test(bot) ? '@' + esc(bot) + ' · ' : '') + 'версия ' + esc(versionLabel(S.data?.release, version)) + '</p>' +
      '<div class="ab-tags">' + tag('heart', 'Фанатский проект') + tag('spark', 'Сделан с ИИ') + '</div></section>' +
      '<section class="panel">' + head('heart', 'Фанатский проект') +
      '<p class="ab-p">Pick’em сделали фанаты CS2 для тех, кто следит за мажорами и соревнуется в прогнозах с друзьями.</p>' +
      '<p class="ab-p">Это неофициальный бот: он не связан с Valve, организаторами турниров, HLTV и командами.</p>' +
      (steam ? '<div class="ab-row">' + listRow({ lead: lead('pad'), title: 'Официальный Pick’em — в CS2', sub: 'Бот может синхронизировать с ним ваши прогнозы через Steam' }) + '</div>' : '') +
      '</section><section class="panel">' + head('spark', 'Сделан с помощью ИИ') +
      '<p class="ab-p">Pick’em полностью создан с использованием искусственного интеллекта.</p>' +
      '<div class="ab-grid">' + made('code', 'Код бота и Mini App') + made('layout', 'Дизайн экранов') + made('msg', 'Тексты и подсказки') + '</div></section>' +
      '<section class="panel">' + head('server', 'Бесплатный хостинг') +
      '<p class="ab-p">Бот работает на бесплатном хостинге, поэтому возможны перебои: он может отвечать с задержкой или быть временно недоступен.</p>' +
      '<p class="ab-p">Если бот не отвечает, попробуйте немного позже.</p></section>' +
      '<section class="panel">' + secTitle('Откуда данные') + kv('Матчи и результаты', source) + (steam ? kv('Синхронизация прогнозов', 'Steam') : '') + '</section>' +
      '<p class="foot">Counter-Strike 2 и Steam — товарные знаки Valve Corporation. Названия и логотипы команд и турниров принадлежат их владельцам.</p>';
  }
  function renderDiagnostics() {
    return pageHead('Диагностика','Отчёт без личных данных и токенов',{action:'profile',label:'Профиль'})+
      '<section class="panel"><pre class="diag-report">'+esc(diagnosticsText())+'</pre>'+actionGroup(button('copy-diagnostics','Скопировать отчёт',{kind:'secondary',icon:'copy'}))+'</section>'+
      '<p class="foot">Помогает сравнить телефон и компьютер. В отчёте нет данных входа, идентификаторов, токенов и прогнозов.</p>';
  }
  // Short, privacy-safe report (no initData, IDs, chat_instance, tokens, picks).
  function diagnosticsText() {
    const d=S.data||{}, st=stage(), h=stageHealth(st);
    const src=h.accepted_provider || (h.provenance?.length>1?'mixed':h.provenance?.[0] || h.source) || 'unknown';
    const l=d.launch||{};
    return ['Pick’em '+(d.version||'?')+' · сборка '+(d.build||'?')+' · страница '+(PAGE_BUILD||'?')+' · протокол '+(d.protocol??'?')+'/'+PROTOCOL,
      'Режим: '+(d.data_mode||'?')+' · мажор '+(d.major?.key||'?')+' · ревизия '+(d.major?.snapshot_revision??'?'),
      'Стадия: '+(st?.key||'?')+' · хэш '+(h.content_revision||'?')+' · источник '+src+(h.stale?' · устарело':'')+(h.partial?' · частично':''),
      'Подтверждено: '+(h.last_accepted?fmtDate(h.last_accepted):'—')+' · TZ сервера '+(d.tz||'?')+' · показ: '+zoneNote(),
      'Запуск: '+(l.start||'?')+' · тип чата '+(l.chat_type||'нет')+' · контекст беседы '+(l.has_chat_instance?'есть':'нет')+' · возраст входа '+(l.auth_age||'?'),
      'Клиент: '+(tg?.platform||'без SDK')+' '+(tg?.version||'')+(S.readError?' · ошибка синхронизации':'')].join('\n');
  }
  async function copyDiagnostics(){
    try{await navigator.clipboard.writeText(diagnosticsText());toast('Отчёт скопирован');}catch(_){toast('Выделите отчёт вручную.');}
  }
  // ------------------------------------------------ v1.4.0: «Рейтинг» and «Архив»
  // Global rating: places, points and passes of every player of the Major, names by
  // each player's own choice (hidden by default). Forecasts are never shown here.
  // Archive: frozen results of past Majors, read-only. Both screens follow Рейтинг.pdf
  // and Архив.pdf («Графит»).
  const RT_NOTE = {
    tournament: 'Очки — все верные пики за турнир. При равных очках выше тот, у кого больше зачётов. Если совпадает и то и другое, место общее. Поздние прогнозы в рейтинг не идут.',
  };
  const points = (n) => esc(n) + ' ' + plural(n, 'очко', 'очка', 'очков');
  const players = (n) => esc(fmtCount(n)) + ' ' + plural(n, 'игрок', 'игрока', 'игроков');
  function fmtCount(n) { return String(n ?? 0).replace(/\B(?=(\d{3})+(?!\d))/g, ' '); }
  // Separate epochs: a newer request of one kind never strands another kind's loading flag.
  // 1.4.0 fix 6: a failure that may pass by itself (no network, the server busy or restarting),
  // unlike a refusal (403/404). An open card hit by one asks again by itself and comes back.
  const transient = (e) => !e?.status || e.status === 429 || e.status >= 500;
  const NO_LINK = 'Повторим автоматически, как только появится связь.';
  function rtState() { return S.rt || (S.rt = { main: null, mainError: false, mainLoading: false, mainEpoch: 0, full: null, fullError: '', fullLoading: false, fullEpoch: 0, scope: 'tournament', player: null, playerEpoch: 0, name: null, nameFrom: 'ranking' }); }
  function arState() { return S.ar || (S.ar = { list: null, error: false, loading: false, listEpoch: 0, viewEpoch: 0, asking: 0, major: null, majorKey: '', majorError: '', stageKey: '',
    groups: null, groupsError: '', group: null, groupChat: '', groupError: '', player: null, playerKey: '', playerError: '', cache: {} }); }
  function rtAvatar(r) {
    return r.hidden ? '<span class="av hid" aria-hidden="true">' + icon('eyeoff') + '</span>' : '<span class="av" aria-hidden="true">' + esc(personInitials(r.name)) + '</span>';
  }
  // One row of the global rating (tournament or one stage). Own row opens «Пики».
  function rtRow(r, scope, d) {
    // Own row opens «Пики» (on that stage for a stage list); others open the player card.
    const action = r.me ? 'rating-mine' : 'rating-player';
    const attrs = r.me ? (scope !== 'tournament' ? ' data-stage-key="' + esc(scope) + '"' : '') : ' data-player="' + esc(r.key) + '"';
    let sub, right;
    if (scope === 'tournament') {
      sub = 'зачётов ' + esc(r.passes ?? 0) + ' из ' + esc(d.pass_total ?? 6);
      right = r.points == null ? '—' : esc(r.points) + '<em>' + plural(r.points, 'очко', 'очка', 'очков') + '</em>';
    } else {
      const total = r.total || (scope === 'playoffs' ? 7 : 10);
      const done = d.stage?.status === 'finished';
      sub = r.correct == null ? 'стадия ещё не началась' : scope === 'playoffs'
        ? 'мимо ' + esc(r.wrong ?? 0) + ' · ' + (done ? 'зачёты ' + esc(r.challenges_done ?? 0) + '/3' : 'ждут ' + esc(r.pending ?? 0))
        : 'мимо ' + esc(r.wrong ?? 0) + ' · ' + (done ? (r.passed ? 'зачёт' : 'без зачёта') : 'ждут ' + esc(r.pending ?? 0));
      right = r.correct == null ? '—' : esc(r.correct) + '<small>/' + esc(total) + '</small>';
    }
    return '<div class="fpl rt' + (r.me ? ' me' : '') + '"><button type="button" class="fph" data-action="' + action + '"' + attrs + '>' +
      '<span class="pl">' + esc(r.place ?? '—') + '</span>' + rtAvatar(r) +
      '<span class="nm">' + (r.medal ? '<span class="md-nm">' + esc(r.name) + mdRow(r.medal) + '</span>' : esc(r.name)) + (r.me ? '<span class="me-t">это вы</span>' : '') + '<small>' + sub + '</small></span>' +
      '<span class="pt">' + right + '</span>' + icon('chev') + '</button></div>';
  }
  async function fetchRatingMain(silent) {
    const R = rtState();
    if (!inTelegram || R.mainLoading || !S.data) return;
    const epoch = ++R.mainEpoch; R.mainLoading = true;
    if (!silent && !R.main) render();
    try {
      const d = await api('api/rating?scope=tournament&limit=3');
      if (epoch !== R.mainEpoch || !S.data) return;
      R.main = d; R.mainError = false;
    } catch (e) {
      if (epoch !== R.mainEpoch) return;
      if (e.status === 401) { authLost(e.code); return; }
      R.mainError = true;
    } finally {
      if (epoch === R.mainEpoch) R.mainLoading = false;
      if (S.data && S.view === 'ranking') render();
    }
  }
  // 1.4.1 (UI-02) ``keep``: a refresh behind a closed card asks for the rows the list shows (one
  // answer, at most RATING_KEEP of them), so the list neither shrinks nor loses its place.
  const RATING_KEEP = 50;      // the server's largest page (rating.MAX_LIMIT)
  async function fetchRatingFull(scope, more, keep) {
    const R = rtState();
    // «Показать ещё» waits for the request in flight; a new period or a refresh replaces it.
    if (!inTelegram || !S.data || (more && R.fullLoading)) return;
    const known = more && R.full && R.full.scope === scope ? R.full : null;
    const shown = keep && R.full && R.full.scope === scope ? Math.min(R.full.rows.length, RATING_KEEP) : 0;
    const epoch = ++R.fullEpoch; R.fullLoading = true; R.scope = scope;
    if (!known) { R.full = R.full && R.full.scope === scope ? R.full : null; render(); }
    try {
      const offset = known ? known.rows.length : 0, path = 'api/rating?scope=' + encodeURIComponent(scope);
      let d = await api(path + (offset ? '&offset=' + offset + '&limit=20' : shown > 10 ? '&limit=' + shown : ''));
      if (epoch !== R.fullEpoch || !S.data) return;
      if (known && (d.computed_at !== known.computed_at || d.names_epoch !== known.names_epoch)) {
        // 1.4.1 (UI-02): the rating was counted again between the two pages. Rows of two counts put
        // together could show a player twice or skip one: the shown part is asked from one count.
        // Release v1.0 (BUG-124): the same when a player changed how the rating names them (hid
        // the name): the rows already shown would keep the old name.
        d = await api(path + '&limit=' + Math.min(known.rows.length + d.rows.length, RATING_KEEP));
        if (epoch !== R.fullEpoch || !S.data) return;
        R.full = d;
      } else R.full = known ? { ...d, rows: [...known.rows, ...d.rows] } : d;
      R.fullError = '';
    } catch (e) {
      if (epoch !== R.fullEpoch) return;
      if (e.status === 401) { authLost(e.code); return; }
      R.fullError = e.message || 'Не удалось загрузить рейтинг';
    } finally {
      if (epoch === R.fullEpoch) R.fullLoading = false;
      if (S.data && S.view === 'rating-full') render();
    }
  }
  async function openRatingPlayer(key) {
    const R = rtState();
    if (!/^p[0-9a-f]{16}$/.test(key || '')) return;
    R.player = { key, data: null, error: '', scroll: window.scrollY, from: S.view };
    S.view = 'rating-player'; render(); window.scrollTo(0, 0);
    const epoch = ++R.playerEpoch;
    try {
      const d = await api('api/rating/player?key=' + encodeURIComponent(key));
      if (epoch !== R.playerEpoch || R.player?.key !== key) return;
      R.player.data = d;
    } catch (e) {
      if (epoch !== R.playerEpoch || R.player?.key !== key) return;
      if (e.status === 401) { authLost(e.code); return; }
      R.player.retry = transient(e);
      R.player.error = R.player.retry ? 'Не удалось загрузить карточку игрока. ' + NO_LINK : e.message || 'Игрок не найден';
    }
    if (S.view === 'rating-player') render();
  }
  // 1.4.0 fix 5: an open card of the global rating follows it (places move after each match, a
  // player may hide the name): asked again every 30 seconds and on return to the app. A network
  // error keeps the last data (places and points only); a player gone from the rating is said so.
  // 1.4.0 fix 6: a card that could not load at all (no network) is asked again too.
  async function refreshRatingPlayer() {
    const R = rtState(), p = R.player;
    if (S.view !== 'rating-player' || !p || !(p.data || p.retry) || R.playerRefreshing) return;
    const key = p.key, epoch = R.playerEpoch; R.playerRefreshing = true;
    try {
      const d = await api('api/rating/player?key=' + encodeURIComponent(key));
      if (epoch !== R.playerEpoch || R.player?.key !== key) return;
      const back = !R.player.data; R.player.retry = false; R.player.error = '';
      if (back || JSON.stringify(d) !== JSON.stringify(R.player.data)) { R.player.data = d; if (S.view === 'rating-player') render(); }
    } catch (e) {
      if (epoch !== R.playerEpoch || R.player?.key !== key) return;
      if (e.status === 401) { authLost(e.code); return; }
      if (e.status === 404) { R.player.data = null; R.player.retry = false; R.player.error = e.message || 'Игрок не найден'; if (S.view === 'rating-player') render(); }
    } finally { R.playerRefreshing = false; }
  }
  function closeRatingPlayer() {
    const R = rtState(), p = R.player; R.player = null;
    S.view = p?.from === 'ranking' ? 'ranking' : 'rating-full'; render(); window.scrollTo(0, p?.scroll || 0);
    // 1.4.1 (UI-02): the card followed the rating while it was open (every 30 s), the list behind it
    // did not: after «Назад» the list could show another place than the card just did, or a name the
    // player has hidden since. The list is asked again; its rows stay on the screen meanwhile (the
    // global rating does not depend on a group's members, unlike the archive tables of UI-01).
    if (S.view === 'ranking') fetchRatingMain(true); else fetchRatingFull(R.scope, false, true);
  }
  function stored(key, value) {
    try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch (_) { /* private mode */ }
    return null;
  }
  function openRatingFull() {
    const R = rtState(), d = R.main;
    // The name screen opens on the first visit to the global list (Рейтинг.pdf, p. 3).
    if (d && d.name && d.name.variant == null && !stored('pickem.ratingNameAsked')) { stored('pickem.ratingNameAsked', '1'); openRatingName('rating-full'); return; }
    if (S.view === 'ranking') S.scrolls.ranking = window.scrollY;
    S.view = 'rating-full'; render(); window.scrollTo(0, 0);
    fetchRatingFull(R.scope);
  }
  function openRatingName(from) {
    const R = rtState(), n = R.main?.name || R.full?.name || {};
    R.name = { choice: n.variant || (n.short ? 'short' : 'hidden'), nick: n.nick || '', saving: false, error: '' };
    R.nameFrom = from || 'ranking';
    S.view = 'rating-name'; render(); window.scrollTo(0, 0);
  }
  function closeRatingName() {
    const R = rtState(), to = R.nameFrom; R.name = null;
    if (to === 'rating-full') { S.view = 'rating-full'; render(); window.scrollTo(0, 0); fetchRatingFull(R.scope); }
    else toRanking();
  }
  function toRanking() { S.view = 'ranking'; render(); window.scrollTo(0, S.scrolls.ranking || 0); }
  async function saveRatingName() {
    const R = rtState(), n = R.name;
    if (!n || n.saving) return;
    // 1.5.1 «Свой ник»: the length is checked here first; the server checks every rule.
    const nick = (n.nick || '').split(' ').filter(Boolean).join(' ');
    if (n.choice === 'custom' && (nick.length < 3 || nick.length > 16)) { n.error = 'Ник — от 3 до 16 символов'; render(); return; }
    n.saving = true; n.error = ''; render();
    try {
      const d = await api('api/rating/name', { method: 'POST', body: JSON.stringify(n.choice === 'custom' ? { variant: 'custom', nick } : { variant: n.choice }) });
      // Release v1.0 (BUG-124): the player's own rows already shown take the new name at once.
      const own = (r) => r && r.me ? { ...r, name: d.name.shown, hidden: d.name.hidden } : r;
      const renamed = (x) => x && { ...x, name: d.name, rows: (x.rows || []).map(own), around: (x.around || []).map(own), me: own(x.me) };
      R.main = renamed(R.main); R.full = renamed(R.full);
      stored('pickem.ratingNameAsked', '1');
      toast(d.name.hidden ? 'В общем рейтинге вы — «Скрытый игрок»' : 'В общем рейтинге вас видят как «' + d.name.shown + '»');
      closeRatingName();
      fetchRatingMain(true);
    } catch (e) {
      if (e.status === 401) { authLost(e.code); return; }
      n.saving = false; n.error = e.message || 'Не удалось сохранить. Попробуйте ещё раз.'; render();
    }
  }
  function rtStatusLine(d) {
    const live = stages().find((s) => s.status === 'live');
    return '<p class="muted rt-upd"><span class="dotg ' + (S.readError ? 'warn' : 'ok') + '" aria-hidden="true"></span>Обновлено ' + esc(fmtDate(d.computed_at)) +
      (live ? ' · ' + esc(live.title) + ' идёт' : '') + '</p>';
  }
  function renderRanking() {
    const R = rtState(), d = R.main, st = stage(), cur = stages().find((s) => s.key === S.data.current) || st;
    let html = pageHead('Рейтинг', esc(S.data?.major?.name || ''));
    let body = '';
    if (!d) {
      body = R.mainError ? '<p class="muted" role="alert">Не удалось загрузить общий рейтинг.</p>' + actionGroup(button('rating-reload', 'Повторить', { kind: 'secondary', icon: 'refresh' }))
        : '<p class="muted" role="status">Загружаем рейтинг…</p>';
    } else if (!d.ready) {
      const mine = cur?.picks, deadline = cur?.lock_at ? fmtDate(cur.lock_at) : '';
      body = '<div class="rt-wait">' + icon('clock') + '<div><b>Появится после первых матчей</b><small>' + esc(cur?.title || '') + '</small></div></div>' +
        '<p class="muted">Прогноз уже ' + plural(d.players, 'сохранил', 'сохранили', 'сохранили') + ' ' + players(d.players) + '. Места и очки начнут считаться с первым результатом.</p>' +
        (mine ? listRow({ lead: '<span class="lead-ic ok" aria-hidden="true">' + icon('check') + '</span>', title: 'Ваш прогноз на ' + esc(cur.title) + ' сохранён', sub: cur.open && deadline ? 'Изменить можно до ' + esc(deadline) : '' })
          : listRow({ lead: lead('info'), title: 'Вы ещё не сделали прогноз', sub: cur?.open && deadline ? 'Приём открыт до ' + esc(deadline) : '' })) +
        actionGroup(button('current', 'К прогнозам', { kind: 'secondary' }));
    } else {
      const me = d.me;
      const lead3 = (d.rows || []).map((r) => rtRow(r, 'tournament', d)).join('');
      const pct = me && d.total > 1 && me.below > 0 ? Math.round(me.below / d.total * 100) : 0;
      body = (me ? '<div class="rt-me"><div><span class="muted">Ваше место</span><strong class="score-k">' + esc(me.place) + '<small> из ' + esc(fmtCount(d.total)) + '</small></strong>' +
          '<b class="rt-sum">' + points(me.points) + ' · ' + esc(me.passes) + ' ' + plural(me.passes, 'зачёт', 'зачёта', 'зачётов') + ' из ' + esc(d.pass_total) + '</b></div>' +
          (pct ? pill('выше ' + pct + ' %', 'warn') : '') + '</div>'
        : '<div class="rt-wait">' + icon('target') + '<div><b>Сделайте прогноз, чтобы попасть в рейтинг</b><small>В общем рейтинге все, кто сохранил прогноз в срок</small></div></div>' +
          actionGroup(button('current', 'К прогнозам', { kind: 'secondary' }))) +
        (lead3 ? '<h3 class="sub-title">Лидеры</h3><div class="flist rt-list">' + lead3 + '</div>' : '') +
        actionGroup(button('rating-full', 'Весь рейтинг', { kind: 'secondary' }));
    }
    html += (S.readError ? '<p class="note">Данные уточняются: показана сохранённая копия.</p>' : '') +
      '<section class="panel rt-main">' + secTitle('Общий рейтинг') + (d && d.ready ? rtStatusLine(d) : '') + body + '</section>';
    const list = S.groupList, enabled = !!S.data?.group_connect?.enabled;
    const groups = S.groupListError && !list ? '<p class="muted" role="alert">Не удалось загрузить беседы.</p>' + actionGroup(button('groups-reload', 'Повторить', { kind: 'secondary', icon: 'refresh' })) :
      list == null ? '<p class="muted" role="status">Загружаем беседы…</p>' :
      list.length ? list.map((g) => listRow({ action: 'group-open', attrs: 'data-chat="' + esc(g.chat_id) + '" data-origin="ranking"', lead: '<span class="av" aria-hidden="true">' + esc(initials(g.title)) + '</span>',
        title: esc(g.title), sub: g.inline_context && !g.consent ? 'Вы не участвуете' : g.place ? esc(g.place) + ' место из ' + esc(g.of) + ' · ' + points(g.points) :
          g.members != null ? membersText(g.members) : '' })).join('') :
      '<p class="muted">Нет подключённых бесед. Подключите беседу, чтобы сравнивать прогнозы с друзьями.</p>';
    html += '<section class="panel">' + secTitle('Рейтинги бесед') + groups + actionGroup(button('group-pick', 'Подключить беседу', { kind: 'secondary', icon: 'plus', disabled: !enabled })) +
      listRow({ action: 'my-groups', lead: lead('group'), title: 'Мои беседы', sub: 'Подключение, участие и отключение' }) + '</section>';
    const n = d?.name;
    // 1.5.2: a nick the bot or an admin took back is told here until the player chooses a name again.
    if (n) html += '<section class="panel">' + listRow({ action: 'rating-name', lead: lead('eye'), title: 'Имя в общем рейтинге',
      sub: n.removed ? 'Ник «' + esc(n.removed.nick) + '» снят: ' + esc(n.removed.text) + '. Выберите другое имя' : 'Сейчас вас видят как «' + esc(n.shown || 'Скрытый игрок') + '»' }) + '</section>';
    return html;
  }
  function rtTabs(scope) {
    const tabs = [['tournament', 'Турнир', null], ...stages().map((s) => [s.key, s.title, s.status])];
    return '<div class="stabs group-tabs" role="group" aria-label="Период рейтинга">' + tabs.map(([k, t, status]) => {
      const on = k === scope;
      return '<button type="button" class="tab' + (on ? ' active' : '') + '" data-action="rating-scope" data-scope="' + esc(k) + '" aria-pressed="' + on + '">' +
        (status ? '<span class="dot ' + esc(status) + '" aria-hidden="true"></span>' : '') + '<span>' + esc(t) + '</span></button>';
    }).join('') + '</div>';
  }
  function renderRatingFull() {
    const R = rtState(), scope = R.scope || 'tournament', d = R.full && R.full.scope === scope ? R.full : null;
    const st = stages().find((s) => s.key === scope);
    const sub = esc(scope === 'tournament' ? (S.data?.major?.name || '') : (st?.title || '')) + (d ? ' · ' + players(d.total) + ' с прогнозом' : '');
    const refresh = '<button type="button" class="ib" data-action="rating-refresh" aria-label="Обновить рейтинг" title="Обновить рейтинг">' + icon('refresh') + '</button>';
    let html = pageHead('Общий рейтинг', sub, { action: 'rating-back', label: 'Рейтинг' }, refresh) + rtTabs(scope);
    if (st) html += '<div class="pills">' + officialPill(st) + intakePill(st) + dataPill(st) + '</div>';
    if (!d) {
      return html + (R.fullError ? banner('bad', 'alert', 'Не удалось загрузить рейтинг', esc(R.fullError), actionGroup(button('rating-refresh', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
        : '<p class="empty" role="status">Загружаем рейтинг…</p>');
    }
    if (R.fullError) html += '<p class="note">Сохранённая копия · обновлено ' + esc(fmtDate(d.computed_at)) + '</p>';
    else if (scope === 'tournament' && d.ready) html += rtStatusLine(d);
    if (!d.ready) {
      return html + '<section class="panel"><div class="rt-wait">' + icon('clock') + '<div><b>' + (scope === 'tournament' ? 'Рейтинг появится после первых матчей' : 'Рейтинг стадии появится после первых матчей') + '</b>' +
        '<small>Прогноз ' + (scope === 'tournament' ? 'на мажор' : 'на ' + esc(st?.title || 'стадию')) + ' ' + plural(d.total, 'сохранил', 'сохранили', 'сохранили') + ' ' + players(d.total) + '</small></div></div></section>';
    }
    if (!d.rows.length) return html + '<section class="panel"><p class="empty">Пока никто не сохранил прогноз' + (st ? ' на ' + esc(st.title) : '') + '.</p></section>';
    const me = d.me, shown = d.rows.length;
    let list = d.rows.map((r) => rtRow(r, scope, d)).join('');
    const rest = d.total - shown;
    if (rest > 0) {
      const before = me && me.index >= shown ? me.index - shown : null;
      list += '<p class="muted rt-more">' + (before != null && before > 0 ? 'ещё ' + players(before) + ' до вас' : 'ещё ' + players(rest)) + '</p>' +
        actionGroup(button('rating-more', R.fullLoading ? 'Загружаем…' : 'Показать ещё 20', { kind: 'secondary', disabled: R.fullLoading }));
    }
    html += '<section class="panel flist rt-list">' + list + '</section>';
    if (me && me.index >= shown && d.around?.length) {
      const same = scope === 'tournament' ? ': у всех ' + points(me.points) + ' и ' + esc(me.passes) + ' ' + plural(me.passes, 'зачёт', 'зачёта', 'зачётов') + '.'
        : ' с ' + esc(me.correct ?? 0) + ' ' + plural(me.correct ?? 0, 'верным', 'верными', 'верными') + '.';
      html += '<section class="panel flist rt-list">' + secTitle('Вокруг вас') + d.around.map((r) => rtRow(r, scope, d)).join('') +
        (me.shared > 1 ? '<p class="muted fnote">Место ' + esc(me.place) + ' ' + plural(me.shared, 'делит', 'делят', 'делят') + ' ' + players(me.shared) + same + '</p>' : '') + '</section>';
    } else if (me && me.shared > 1) {
      html += '<p class="muted fnote">Место ' + esc(me.place) + ' ' + plural(me.shared, 'делит', 'делят', 'делят') + ' ' + players(me.shared) + '.</p>';
    }
    const note = scope === 'tournament' ? RT_NOTE.tournament : scope === 'playoffs'
      ? 'Места в плей-офф — по верным пикам из 7. Пока плей-офф идёт, места меняются после каждого матча.'
      : 'Места на стадии — по верным пикам этой стадии, для зачёта нужно ' + esc(d.threshold || 5) + ' из 10. Пока стадия идёт, места меняются после каждого матча.';
    return html + '<section class="panel"><p class="muted">' + note + '</p></section>';
  }
  function renderRatingPlayer() {
    const R = rtState(), p = R.player || {}, d = p.data;
    const back = { action: 'rating-player-back', label: p.from === 'ranking' ? 'Рейтинг' : 'Общий рейтинг' };
    if (!d) {
      return pageHead('Игрок', '', back) + (p.error ? (p.retry ? banner('neutral', 'info', 'Нет связи с сервером', esc(p.error), actionGroup(button('rating-player-retry', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
        : banner('neutral', 'info', 'Игрок больше не в общем рейтинге', esc(p.error))) : '<p class="empty" role="status">Загружаем…</p>');
    }
    const r = d.player, me = d.me, list = stages();
    const pair = r.shared === 2 && r.shared_with ? (r.shared_with === 'Скрытый игрок' ? 'со скрытым игроком' : 'с игроком «' + esc(r.shared_with) + '»') : '';
    const place = r.place ? esc(r.place) + ' место' + (r.shared > 1 ? pair ? ' · общее ' + pair : ' · делят ' + players(r.shared) : '') : 'Место появится после первых матчей';
    const cell = (c, s) => {
      const cls = !c || c.correct == null ? '' : s.kind === 'playoffs' ? (c.challenges_done ? 'ok' : '') : c.passed ? 'ok' : c.failed ? 'bad' : s.status === 'live' ? 'cur' : '';
      return '<span class="' + cls + '">' + esc(s.title) + '<b>' + (c && c.correct != null ? esc(c.correct) + '/' + esc(c.total) : '—') + '</b></span>';
    };
    const live = list.find((s) => s.status === 'live' && r.stages?.[s.key]?.correct != null);
    const lc = live ? r.stages[live.key] : null;
    let html = pageHead(r.hidden ? 'Скрытый игрок' : r.name, place, back) +
      '<section class="panel"><div class="score-head"><div><span class="muted">Очки за турнир</span><strong class="score-k">' + esc(r.points) + '</strong></div>' +
      pill('Зачётов: ' + esc(r.passes) + ' из ' + esc(d.pass_total), r.passes ? 'ok' : '') + '</div>' +
      '<div class="fst" style="--fst-cols:' + list.length + '">' + list.map((s) => cell(r.stages?.[s.key], s)).join('') + '</div>' +
      (lc ? '<p class="muted" style="margin-top:8px">' + esc(live.title) + ' идёт: ' + esc(lc.correct) + ' верно, ' + esc(lc.pending) + ' ' + plural(lc.pending, 'ждёт', 'ждут', 'ждут') + ' результата.</p>' : '') + '</section>';
    // 1.5.1: «Заслуги»: the medal and the number of done tasks, never which tasks.
    if (r.merits) html += mdMerits(r.merits, { note: r.hidden ? 'Игрок скрыл имя: прошлые мажоры и особые медали не показываем.' : '' });
    if (me && !r.me) {
      const line = (label, a, b) => '<div class="cmp-r" role="row"><span role="cell">' + esc(label) + '</span><b role="cell">' + a + '</b><b role="cell">' + b + '</b></div>';
      const sc = (c) => c && c.correct != null ? esc(c.correct) + ' из ' + esc(c.total) : '—';
      const mini = (m) => m ? '<span class="md-cmp">' + mdImg(mdLevel(m.done || 0), m.design, 20) + esc(m.done || 0) + ' из 11</span>' : '—';
      const rows = (r.merits && me.merits ? line('Медаль', mini(r.merits), mini(me.merits)) : '') + line('Место', esc(r.place ?? '—'), esc(me.place ?? '—')) + line('Очки', esc(r.points), esc(me.points)) + line('Зачёты', esc(r.passes), esc(me.passes)) +
        list.filter((s) => r.stages?.[s.key]?.correct != null || me.stages?.[s.key]?.correct != null).map((s) => line(s.title, sc(r.stages?.[s.key]), sc(me.stages?.[s.key]))).join('');
      html += '<section class="panel">' + secTitle('Сравнение с вами') + '<div class="cmp" role="table" aria-label="Сравнение с вами"><div class="cmp-r cmp-h" role="row"><span role="columnheader"></span><span role="columnheader">' +
        esc(r.hidden ? 'Скрытый игрок' : r.name) + '</span><span role="columnheader">Вы</span></div>' + rows + '</div></section>';
    } else if (!me) {
      html += '<section class="panel"><p class="muted">Вас пока нет в общем рейтинге: сделайте прогноз, чтобы сравнить результаты.</p>' + actionGroup(button('current', 'К прогнозам', { kind: 'secondary' })) + '</section>';
    }
    return html + banner('warn', 'lock', 'Прогнозы здесь не показываем', 'В общем рейтинге видны только места, очки и медали. Пики друзей смотрите в рейтинге беседы.');
  }
  function renderRatingName() {
    const R = rtState(), n = R.name || { choice: 'hidden' }, info = R.main?.name || R.full?.name || {};
    const option = (value, title, sub, disabled) => '<button type="button" class="opt' + (n.choice === value ? ' on' : '') + '" role="radio" aria-checked="' + (n.choice === value) + '" data-action="rating-name-pick" data-choice="' + value + '"' +
      (disabled ? ' disabled' : '') + '><span class="rd" aria-hidden="true"></span><span class="t">' + esc(title) + '<small>' + esc(sub) + '</small></span></button>';
    return pageHead('Имя в общем рейтинге', 'Как вас увидят все игроки Pick’em', { action: 'rating-name-back', label: R.nameFrom === 'rating-full' ? 'Общий рейтинг' : 'Рейтинг' }) +
      (info.removed ? banner('warn', 'info', 'Ник «' + info.removed.nick + '» снят', esc(info.removed.text) + '. Пока вы «Скрытый игрок»: выберите имя или придумайте другой ник.') : '') +
      '<section class="panel"><div class="opts" role="radiogroup" aria-label="Имя в общем рейтинге">' +
      option('short', info.short || 'Имя недоступно', info.short ? 'Имя и первая буква фамилии из Telegram' : 'В Telegram не указано имя', !info.short) +
      option('hidden', 'Скрытый игрок', 'Место и очки видны, имя нет') +
      option('custom', 'Свой ник', info.nick && n.choice !== 'custom' ? 'Сейчас: «' + info.nick + '»' : 'Придумайте имя для общего рейтинга') + '</div>' +
      (n.choice === 'custom' ? '<div class="fld"><label for="ratingNick">Ваш ник</label><input id="ratingNick" class="inp" type="text" maxlength="16" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="done" placeholder="Например, Silver_Fox" value="' + esc(n.nick || '') + '"' + (n.saving ? ' disabled' : '') + '></div>' +
        '<p class="muted" style="margin-top:6px">От 3 до 16 символов: русские и латинские буквы, цифры, пробел, «_» и «-». Ник должен быть свободен, без ругательств и без имён бота и администрации.</p>' : '') + '</section>' +
      '<section class="panel"><p class="muted">Это только для общего рейтинга. В беседах вас видят по имени из Telegram, как сейчас.</p>' +
      '<p class="muted" style="margin-top:6px">Изменить можно в любой момент на главном экране «Рейтинга».</p></section>' +
      actionGroup(button('rating-name-save', n.saving ? 'Сохраняем…' : 'Сохранить', { disabled: n.saving }), 'strict', 'page-actions') +
      (n.error ? '<p class="err" role="alert">' + esc(n.error) + '</p>' : '');
  }

  // ---------------------------------------------------------------- medals (1.5.1)
  // «Медаль мажора» (Xel 2026-12-06 … 09, design/medals): one medal per Major, 11 tasks as in the game,
  // levels at 1 / 3 / 7 / 11 done tasks, one of 20 designs drawn at random per player and Major and kept;
  // «Администратор» (design «Бастион») for those who run the bot. The rating shows only the level and the
  // number of done tasks, never which tasks.
  const MD_LEVELS = ['none', 'bronze', 'silver', 'gold', 'diamond'];
  const MD_TITLE = { none: 'Нет медали', bronze: 'Бронза', silver: 'Серебро', gold: 'Золото', diamond: 'Бриллиант' };
  const MD_NEED = { none: 0, bronze: 1, silver: 3, gold: 7, diamond: 11 };
  const MD_DESIGNS = ['Грань', 'Щит', 'Розетка', 'Лавры', 'Звезда', 'Орден', 'Ромб', 'Нашивка', 'Вымпел', 'Октагон', 'Корона', 'Сетка', 'Швейцарка', 'Кубок', 'Крылья', 'Стикер', 'Ступени', 'Лента', 'Кристалл', 'Свиток'];
  const MD_STATE_WORD = { ok: 'выполнено', bad: 'не выполнено', wait: 'идёт', soon: 'ждёт', late: 'не засчитано', miss: 'пропущено' };
  const MD_STATE_ICON = { ok: 'check', bad: 'x', wait: 'clock', soon: 'clock', late: 'alert', miss: 'x' };
  const mdLevel = (done) => done >= 11 ? 'diamond' : done >= 7 ? 'gold' : done >= 3 ? 'silver' : done >= 1 ? 'bronze' : 'none';
  const mdNext = (lv) => ({ none: 'bronze', bronze: 'silver', silver: 'gold', gold: 'diamond' })[lv] || null;
  const mdTasksWord = (n) => n + ' ' + plural(n, 'задание', 'задания', 'заданий');
  function mdSrc(level, design) {
    const lv = MD_LEVELS.includes(level) ? level : 'none';
    const d = Number.isInteger(design) && design >= 1 && design <= 20 ? design : 1;
    const build = S.data?.build || PAGE_BUILD || '';
    return 'static/medals/' + String(d).padStart(2, '0') + '-' + lv + '.svg' + (build ? '?v=' + encodeURIComponent(build) : '');
  }
  function mdImg(level, design, w, label, cls) {
    return '<img class="md-img' + (cls ? ' ' + cls : '') + '" src="' + esc(mdSrc(level, design)) + '" width="' + w + '" height="' + Math.round(w * 1.125) + '" alt="' +
      esc(label || 'Медаль мажора: ' + (MD_TITLE[level] || MD_TITLE.none)) + '" loading="lazy" decoding="async">';
  }
  function mdAdminImg(w) {
    const build = S.data?.build || PAGE_BUILD || '';
    return '<img class="md-img" src="static/medals/admin.svg' + (build ? '?v=' + encodeURIComponent(build) : '') + '" width="' + w + '" height="' + Math.round(w * 1.125) + '" alt="Медаль «Администратор»" decoding="async">';
  }
  const mdPips = (lv) => '<span class="md-pips" aria-hidden="true">' + [1, 2, 3, 4].map((i) => '<i class="' + (i <= MD_LEVELS.indexOf(lv) ? 'on' : '') + '"></i>').join('') + '</span>';
  // The 16 px icon right of a name in rating rows: level and design only.
  const mdRow = (m) => m && MD_LEVELS.includes(m.level) && m.level !== 'none' ? mdImg(m.level, m.design, 16, MD_TITLE[m.level], 'md-row') : '';
  function mdState() { return S.md || (S.md = { data: null, error: '', loading: false, epoch: 0, origin: 'steam', past: null, all: false }); }
  function mdMore(done) {
    const nx = mdNext(mdLevel(done));
    return nx ? 'До уровня «' + MD_TITLE[nx] + '» — ещё ' + mdTasksWord(MD_NEED[nx] - done) : 'Высший уровень: все 11 заданий';
  }
  // «Заслуги»: own = the Profile (opens the tasks); otherwise the card of the global rating.
  function mdMerits(m, o = {}) {
    if (!m) return '';
    const done = m.done || 0, lv = mdLevel(done), own = !!o.own;
    let h = '<section class="panel md-panel"><div class="row2">' + secTitle('Заслуги') + (own ? '' : pill(esc(done) + ' из 11', done ? 'acc' : '')) + '</div>';
    if (own && !done) {
      h += '<div class="md-hero">' + mdImg('none', m.design, 72) + '<span class="md-hero-t"><small>Медаль мажора</small><b>Пока нет</b>' + mdPips('none') +
        '<small>Сделайте прогноз на любую стадию — это первое задание и сразу бронза. Начать можно в любой момент мажора.</small></span></div>' +
        actionGroup(button('current', 'К прогнозам', { kind: 'secondary', icon: 'target' })) +
        listRow({ action: 'medal-open', lead: lead('list'), title: 'Задания мажора', sub: '11 заданий, как в Pick’em в игре' });
    } else {
      const tag = own ? 'button type="button" data-action="medal-open"' : 'div';
      h += '<' + tag + ' class="md-hero' + (own ? ' tap' : '') + '">' + mdImg(lv, m.design, 72) + '<span class="md-hero-t"><small>Медаль мажора</small><b>' + esc(MD_TITLE[lv]) + '</b>' + mdPips(lv) +
        '<span class="md-bar" role="img" aria-label="Выполнено ' + esc(done) + ' из 11"><i style="width:' + Math.round(done / 11 * 100) + '%"></i></span>' +
        '<small>' + (own ? 'Выполнено ' + esc(done) + ' из 11 · ' : '') + esc(mdMore(done)) + '</small></span>' + (own ? icon('chev') : '') + '</' + (own ? 'button' : 'div') + '>';
    }
    const past = (m.past || []).filter((p) => p.done);
    if (past.length) h += '<h3 class="md-sub">Прошлые мажоры</h3><div class="md-past">' + past.map((p) => (own ? '<button type="button" class="md-pastb" data-action="medal-past" data-major="' + esc(p.major) + '">' : '<span>') +
      mdImg(p.level, p.design, 44, 'Медаль за ' + p.name + ': ' + (MD_TITLE[p.level] || '')) + '<small>' + esc(p.name) + '</small>' + (own ? '</button>' : '</span>')).join('') + '</div>';
    if (m.admin) h += listRow({ action: own ? 'medal-admin' : '', lead: '<span class="md-lead">' + mdAdminImg(32) + '</span>', title: 'Администратор', sub: own ? 'Вы ведёте этого бота' : 'Ведёт этого бота', cls: 'md-admin-row' });
    if (o.note) h += '<p class="muted fnote">' + esc(o.note) + '</p>';
    return h + '</section>';
  }
  function mdLadder(lv, max) {
    return '<div class="md-ladder" role="list">' + MD_LEVELS.slice(1).map((l) => {
      const off = max && MD_NEED[l] > MD_NEED[max];
      return '<div class="md-step' + (l === lv ? ' on' : (MD_NEED[l] <= MD_NEED[lv] ? ' got' : '')) + (off ? ' off' : '') + '" role="listitem">' + mdImg(l, S.md?.data?.design, 36) +
        '<b>' + MD_TITLE[l] + '</b><small>' + mdTasksWord(MD_NEED[l]) + '</small>' +
        (l === lv ? '<span class="md-here">у вас</span>' : off ? '<span class="md-here md-off">недоступно</span>' : (max && l === max && max !== 'diamond' ? '<span class="md-here md-max">потолок</span>' : '')) + '</div>';
    }).join('') + '</div>';
  }
  // The words under a task, from the numbers the server gives (dates in the device zone).
  function mdDetail(t, archived) {
    const title = t.stage_title || '', when = t.done_at ? fmtDay(t.done_at) : '';
    const count = t.correct != null && t.total != null ? esc(t.correct) + ' ' + plural(t.correct, 'верный', 'верных', 'верных') + ' из ' + esc(t.total) : '';
    if (t.state === 'ok') {
      if (t.id === 'T01' && t.first && !archived) return when ? 'Выполнено ' + when : 'Выполнено';
      if (t.kind === 'five' || t.kind === 'qf') return count + (when ? ' · выполнено ' + when : '');
      if (t.kind === 'sf') return 'Финалист угадан' + (when ? ' · ' + when : '');
      if (t.kind === 'final') return 'Чемпион угадан' + (when ? ' · ' + when : '');
      return when ? 'Выполнено ' + when : 'Выполнено';
    }
    if (t.state === 'late') return 'Прогноз поздний: в задания не идёт';
    if (t.state === 'miss') return t.stage_title ? title + ' начался до вашего первого прогноза' : 'Стадии этого задания нет в мажоре';
    if (t.state === 'wait') {
      if (t.kind === 'five' || t.kind === 'qf') return 'Сейчас ' + esc(t.correct) + ' ' + plural(t.correct, 'верный', 'верных', 'верных') + ', ещё ' + esc(t.pending) + ' ' + plural(t.pending, 'ждёт', 'ждут', 'ждут') + ' результата';
      if (t.kind === 'sf') return 'Ваш финалист ещё играет';
      return 'Гранд-финал ещё не сыгран';
    }
    if (t.state === 'soon') {
      if (t.id === 'T01') return 'Сделайте прогноз на стадию, приём на которую открыт или откроется';
      if (t.kind === 'made') return t.stage_status === 'open' && t.lock_at ? 'Приём открыт до ' + fmtDate(t.lock_at) : 'Приём ещё не открыт';
      return title + ' ещё не начался';
    }
    if (t.id === 'T01') return 'Прогнозов на этот мажор нет';
    if (t.kind === 'made') return 'Прогноз не сделан до старта';
    if (t.kind === 'five') return count + (t.stage_status === 'finished' ? ' · ' + title + ' завершён' : ' · пяти верных уже не набрать');
    if (t.kind === 'qf') return count;
    if (t.kind === 'sf') return 'Финалисты не угаданы';
    if (t.kind === 'final') return 'Чемпион не угадан';
    return MD_STATE_WORD.bad;
  }
  function mdTaskList(tasks, archived) {
    let out = '', last = '';
    for (const t of tasks || []) {
      const group = t.stage_title || (t.stage ? t.stage : 'Турнир');
      if (group !== last) { out += '<h3 class="md-grp">' + esc(group) + '</h3>'; last = group; }
      const st = MD_STATE_WORD[t.state] ? t.state : 'soon';
      const cls = st === 'miss' ? 'miss' : st;
      const bar = st === 'wait' && t.need ? '<span class="md-mini-bar" aria-hidden="true"><i style="width:' + Math.round(Math.min(1, (t.correct || 0) / t.need) * 100) + '%"></i></span>' : '';
      out += '<div class="md-task ' + cls + '" role="listitem"><span class="md-tk" aria-hidden="true">' + icon(MD_STATE_ICON[st]) + '</span><span class="t">' + esc(t.text) +
        '<small>' + mdDetail(t, archived) + '</small>' + bar + '</span><span class="md-sw">' + MD_STATE_WORD[st] + '</span></div>';
    }
    return '<div class="md-tasks" role="list">' + out + '</div>';
  }
  async function fetchMedal() {
    const M = mdState(), epoch = ++M.epoch;
    M.loading = true; M.error = ''; render();
    try {
      const d = await api('api/medals');
      if (epoch !== M.epoch) return;
      M.data = d; M.loading = false;
    } catch (e) {
      if (epoch !== M.epoch) return;
      if (e.status === 401) { authLost(e.code); return; }
      M.loading = false; M.error = e.message || 'Не удалось загрузить медаль';
    }
    if (S.view === 'medal') render();
  }
  async function fetchMedalPast(major) {
    const M = mdState(), epoch = ++M.epoch;
    M.past = { major, data: null, error: '' }; render();
    try {
      const d = await api('api/medals/archive/' + encodeURIComponent(major));
      if (epoch !== M.epoch) return;
      M.past = { major, data: d, error: '' };
    } catch (e) {
      if (epoch !== M.epoch) return;
      if (e.status === 401) { authLost(e.code); return; }
      M.past = { major, data: null, error: e.message || 'Не удалось загрузить медаль' };
    }
    if (S.view === 'medal-past') render();
  }
  function openMedalView(view, origin) {
    const M = mdState();
    S.scrolls[S.view] = window.scrollY;
    M.origin = origin || S.view; M.all = false;
    S.view = view; render(); window.scrollTo(0, 0);
  }
  function medalBack() {
    const M = mdState(), to = M.origin || 'steam';
    M.epoch++;
    if (to === 'archive-major') { S.view = 'archive-major'; render(); window.scrollTo(0, S.scrolls['archive-major'] || 0); return; }
    if (to === 'medal') { M.origin = 'steam'; S.view = 'medal'; render(); window.scrollTo(0, 0); return; }
    S.view = 'steam'; S.steamExpanded = false; render(); window.scrollTo(0, S.scrolls.steam || 0);
  }
  function renderMedal() {
    const M = mdState(), d = M.data;
    const back = { action: 'medal-back', label: 'Профиль' };
    if (!d) {
      return pageHead('Медаль мажора', '', back) + (M.error ? banner('neutral', 'info', 'Нет связи с сервером', esc(M.error), actionGroup(button('medal-reload', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
        : '<section class="panel md-panel"><div class="md-hero"><span class="md-sk" style="width:72px;height:81px"></span><span class="md-hero-t"><span class="md-sk" style="width:90px;height:12px"></span><span class="md-sk" style="width:120px;height:22px"></span></span></div><p class="muted" role="status">Загружаем медаль…</p></section>');
    }
    const lv = MD_LEVELS.includes(d.level) ? d.level : 'none', nx = mdNext(lv);
    const sub = 'Текущий мажор' + (d.computed_at ? ' · обновлено ' + fmtDate(d.computed_at) : '');
    let top = '<section class="panel md-top' + (lv === 'diamond' ? ' md-shine' : '') + '">' + mdImg(lv, d.design, 128) + '<b class="md-lv">' + esc(lv === 'none' ? 'Пока нет' : MD_TITLE[lv]) + '</b>' + mdPips(lv) +
      '<span class="muted">' + (lv === 'diamond' ? 'Все 11 заданий выполнены' : 'Выполнено ' + esc(d.done) + ' из 11' + (nx ? ' · до уровня «' + MD_TITLE[nx] + '» ещё ' + mdTasksWord(MD_NEED[nx] - d.done) : '')) + '</span>';
    if (d.max_level && d.max_level !== 'diamond') {
      const first = (d.tasks || []).find((t) => t.id === 'T01')?.first;
      const from = first ? ((stages().find((s) => s.key === first) || {}).title || first) : '';
      top += '<span class="md-chance warn">' + icon('alert') + (from ? 'Вы начали с ' + esc(from) + ': в этом мажоре можно получить до уровня «' : 'В этом мажоре можно получить до уровня «') +
        esc(MD_TITLE[d.max_level]) + '» — ' + esc(MD_NEED[d.max_level]) + ' из 11 заданий</span>';
    } else if (d.best_level && d.best_level !== 'diamond' && lv !== 'diamond') {
      top += '<span class="md-chance bad">' + icon('x') + 'Бриллиант в этом мажоре уже недоступен</span>';
    }
    if (d.design) top += '<span class="md-drawn">' + icon('spark') + 'Рисунок «' + esc(MD_DESIGNS[d.design - 1] || '') + '» выпал вам на этот мажор · 1 из 20</span>';
    top += '</section>';
    let tasks;
    if (lv === 'diamond' && !M.all) tasks = '<section class="panel">' + listRow({ action: 'medal-all', lead: '<span class="lead-ic ok md-okic">' + icon('check') + '</span>', title: 'Все задания выполнены', sub: '11 из 11 · показать список' }) + '</section>';
    else tasks = '<section class="panel">' + secTitle('Задания') + mdTaskList(d.tasks, false) + '</section>';
    const now = (d.tasks || []).find((t) => t.kind === 'made' && t.state === 'soon' && t.stage_status === 'open');
    const cta = now ? '<section class="panel md-cta"><div class="md-task soon now"><span class="md-tk" aria-hidden="true">' + icon('clock') + '</span><span class="t">' + esc(now.text) + '<small>' + mdDetail(now, false) + '</small></span><span class="md-sw">можно сейчас</span></div>' +
      actionGroup(button('current', 'К прогнозам на ' + (now.stage_title || 'стадию'), { icon: 'target' })) + '</section>' : '';
    return pageHead('Медаль мажора', esc(sub), back) + top + cta + '<section class="panel">' + secTitle('Уровни') + mdLadder(lv, d.max_level) + '</section>' + tasks +
      '<p class="muted fnote">Задания как в Pick’em в игре. Считаются только прогнозы, сохранённые до дедлайна стадии; прогноз из игры через Steam тоже считается. Выполненное задание не пропадает.</p>';
  }
  function renderMedalPast() {
    const M = mdState(), p = M.past || {}, d = p.data;
    const back = { action: 'medal-back', label: M.origin === 'archive-major' ? 'Мажор' : 'Профиль' };
    if (!d) return pageHead('Медаль мажора', '', back) + (p.error ? banner('neutral', 'info', 'Не удалось загрузить медаль', esc(p.error), actionGroup(button('medal-past-reload', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
      : '<p class="empty" role="status">Загружаем…</p>');
    const lv = MD_LEVELS.includes(d.level) ? d.level : 'none';
    return pageHead('Медаль мажора', esc(d.major?.name || '') + (d.frozen ? ' · заморожена' : ' · считается'), back) +
      '<section class="panel md-top">' + mdImg(lv, d.design, 128) + '<b class="md-lv">' + esc(lv === 'none' ? 'Нет медали' : MD_TITLE[lv]) + '</b>' + mdPips(lv) + '<span class="muted">' + esc(d.done) + ' из 11 заданий</span>' +
      (d.design ? '<span class="md-drawn">' + icon('spark') + 'Рисунок «' + esc(MD_DESIGNS[d.design - 1] || '') + '»</span>' : '') + '</section>' +
      '<section class="panel">' + secTitle('Задания') + mdTaskList(d.tasks, true) + '</section>' +
      '<p class="muted fnote">' + (d.frozen ? 'Итоги заморожены вместе с архивом мажора и больше не пересчитываются.' : 'Бот считает медали этого мажора по прошлым прогнозам. Обычно это пара минут.') + '</p>';
  }
  function renderMedalAdmin() {
    return pageHead('Администратор', '', { action: 'medal-back', label: 'Профиль' }) +
      '<section class="panel md-top md-admin">' + mdAdminImg(128) + '<b class="md-lv">Администратор</b><span class="muted">Вы ведёте этого бота</span></section>' +
      '<section class="panel">' + secTitle('Что это значит') + listRow({ lead: lead('shield'), title: 'Доступ к админ-панели', sub: 'Медаль есть, пока у вас есть доступ' }) +
      listRow({ lead: lead('eye'), title: 'Кто её видит', sub: 'Все в карточке игрока общего рейтинга, если вы показываете имя' }) +
      listRow({ lead: lead('lock'), title: 'Если вы «Скрытый игрок»', sub: 'Медаль не показывается: иначе вас можно узнать' }) + '</section>';
  }
  function medalClick(a, el) {
    const M = mdState();
    if (a === 'medal-open') { openMedalView('medal', 'steam'); fetchMedal(); }
    else if (a === 'medal-reload') fetchMedal();
    else if (a === 'medal-all') { M.all = true; render(); }
    else if (a === 'medal-admin') openMedalView('medal-admin', 'steam');
    else if (a === 'medal-past') { const major = el.dataset.major; if (!major) return true; openMedalView('medal-past', S.view === 'archive-major' ? 'archive-major' : 'steam'); fetchMedalPast(major); }
    else if (a === 'medal-past-reload') { if (M.past?.major) fetchMedalPast(M.past.major); }
    else if (a === 'medal-back') medalBack();
    else return false;
    return true;
  }
  // The window «Первая медаль» / «Новый уровень»: once per level (the server keeps what was shown).
  const MD_DIALOG = {
    bronze: (d) => 'Вы выполнили первое задание мажора' + (d ? ', и вам выпал рисунок «' + (MD_DESIGNS[d - 1] || '') + '» — один из 20. Он останется с вами весь мажор' : '') + '. Дальше — серебро за 3 задания.',
    silver: () => 'Вы выполнили 3 задания мажора из 11. До золота — 7.',
    gold: () => 'Вы выполнили 7 заданий мажора из 11. До бриллианта — все 11.',
    diamond: () => 'Все 11 заданий мажора выполнены. Это высший уровень.',
  };
  function maybeMedalDialog() {
    const m = S.data?.medal, lv = m?.new_level;
    if (!lv || !MD_DIALOG[lv] || S.dialog || S.mdShown === lv || anyDirty()) return;
    if (!['main', 'steam', 'ranking', 'archive', 'matches'].includes(S.view)) return;
    if (typeof document.createElement !== 'function' || !document.body) return;
    S.mdShown = lv;
    api('api/medals/seen', { method: 'POST', body: JSON.stringify({ level: lv }) }).catch(() => {});
    const host = document.createElement('div');
    host.className = 'ovl'; host.id = 'confirmDialog';
    host.innerHTML = '<div class="dlg md-dlg' + (lv === 'diamond' ? ' md-dia' : '') + '" role="dialog" aria-modal="true" aria-labelledby="mdT"><span class="md-glow">' + mdImg(lv, m.design, 168) + '</span>' +
      '<small class="md-kick">' + (lv === 'bronze' ? 'Первая медаль мажора' : 'Новый уровень медали') + '</small><h2 id="mdT">' + esc(MD_TITLE[lv]) + '</h2>' + mdPips(lv) + '<p>' + esc(MD_DIALOG[lv](m.design)) + '</p>' +
      actionGroup(button('dlg-ok', 'Посмотреть задания') + button('dlg-cancel', 'Закрыть', { kind: 'secondary' })) + '</div>';
    host.addEventListener('click', (e) => {
      const b = e.target.closest('[data-action]');
      if (b) closeDialog(b.dataset.action === 'dlg-ok');
      else if (e.target === host) closeDialog(false);
    });
    dialogDone = (ok) => { if (m) m.new_level = null; if (ok) { navigate('steam'); openMedalView('medal', 'steam'); fetchMedal(); } };
    dialogFocus = document.activeElement;
    document.body.appendChild(host);
    S.dialog = true;
    fitActions();
    host.querySelector('[data-action="dlg-ok"]')?.focus();
  }

  // ---------------------------------------------------------------- archive
  const MONTHS_GEN = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'];
  function dayParts(ts) {
    try {
      const f = new Intl.DateTimeFormat('ru-RU', { timeZone: displayZone(), day: 'numeric', month: 'numeric', year: 'numeric' }).formatToParts(new Date(ts * 1000));
      const v = (t) => Number(f.find((p) => p.type === t)?.value);
      return { d: v('day'), m: v('month') - 1, y: v('year') };
    } catch (_) { const x = new Date(ts * 1000); return { d: x.getUTCDate(), m: x.getUTCMonth(), y: x.getUTCFullYear() }; }
  }
  function fmtDay(ts) { const a = dayParts(ts); return a.d + ' ' + MONTHS_GEN[a.m]; }
  function fmtSpan(a, b) {
    if (!a && !b) return '';
    if (!a || !b) { const x = dayParts(a || b); return x.d + ' ' + MONTHS_GEN[x.m] + ' ' + x.y; }
    const x = dayParts(a), y = dayParts(b);
    if (x.y === y.y && x.m === y.m) return x.d + '–' + y.d + ' ' + MONTHS_GEN[y.m] + ' ' + y.y;
    if (x.y === y.y) return x.d + ' ' + MONTHS_GEN[x.m] + ' – ' + y.d + ' ' + MONTHS_GEN[y.m] + ' ' + y.y;
    return x.d + ' ' + MONTHS_GEN[x.m] + ' ' + x.y + ' – ' + y.d + ' ' + MONTHS_GEN[y.m] + ' ' + y.y;
  }
  const arStages = (m) => (m.stage_order || []).map((k) => ({ key: k, title: (m.stage_titles || {})[k] || k, kind: k === 'playoffs' ? 'playoffs' : 'swiss' }));
  function arCells(stagesList, cells) {
    // A <span> grid: the cells sit inside the major's card, which is a <button>.
    return '<span class="fst" style="--fst-cols:' + stagesList.length + '">' + stagesList.map((s) => {
      const c = cells?.[s.key];
      const cls = !c || c.correct == null ? '' : s.kind === 'playoffs' ? (c.challenges_done === 3 ? 'ok' : c.challenges_done ? '' : 'bad') : c.passed ? 'ok' : 'bad';
      return '<span class="' + cls + '">' + esc(s.title) + '<b>' + (c && c.correct != null ? esc(c.correct) + '/' + esc(c.total) : '—') + '</b></span>';
    }).join('') + '</span>';
  }
  async function fetchArchive() {
    const A2 = arState();
    if (!inTelegram || A2.loading || !S.data) return;
    const epoch = ++A2.listEpoch; A2.loading = true;
    try {
      const d = await api('api/archive');
      if (epoch !== A2.listEpoch || !S.data) return;
      A2.list = d; A2.error = false;
    } catch (e) {
      if (epoch !== A2.listEpoch) return;
      if (e.status === 401) { authLost(e.code); return; }
      A2.error = true;
    } finally {
      if (epoch === A2.listEpoch) A2.loading = false;
      if (S.data && S.view === 'archive') render();
    }
  }
  function archivePath(kind, args) {
    const major = 'api/archive/' + encodeURIComponent(args.major || ''), group = major + '/groups/' + encodeURIComponent(args.chat || '');
    return kind === 'major' ? major : kind === 'group' ? group : group + '/player/' + encodeURIComponent(args.player || '');
  }
  // 1.4.1 (UI-01). The results of an archived Major are frozen, but who may see a group's results
  // is not: membership and the consent to show forecasts change later. So what depends on them
  // (the table of a group, a friend's card, the «Беседы» section of a Major) is never kept for
  // the session and is drawn only from the server's answer to the entry in front of the viewer:
  // on open, on «Назад», on return to the app, when the network is back, and again every 30
  // seconds while the screen is open. Without an answer it stays hidden (fail closed) and is
  // asked again; only a refusal is final. The session copy of a Major holds what cannot change:
  // the viewer's own results and the tournament. (Fix 11 drew the saved table and the saved list
  // of groups on «Назад» without asking, also after the server had refused the friend's card.)
  const ARCHIVE_KIND = { 'archive-major': 'major', 'archive-group': 'group', 'archive-player': 'player' };
  const ARCHIVE_NO_LINK = 'Прогнозы скрыты, пока сервер не подтвердит доступ к ним. ' + NO_LINK;
  const ARCHIVE_GROUP_NO_LINK = 'Итог беседы скрыт, пока сервер не подтвердит доступ к нему. ' + NO_LINK;
  const ARCHIVE_GROUPS_NO_LINK = 'Итоги бесед скрыты, пока сервер не подтвердит доступ к ним. ' + NO_LINK;
  const archiveArgs = (A2) => ({ major: A2.majorKey, chat: A2.groupChat, player: A2.playerKey });
  // 1.4.1 (ARC-04): the stored data of that Major is damaged; the server shows none of its pages.
  const archiveDamaged = (e) => e?.status === 409 && e.code === 'archive_damaged';
  // What the open screen shows by the server's leave, with its notices.
  function archiveHide(A2, kind) {
    if (kind === 'major') { A2.groups = null; A2.groupsError = ''; A2.groupsRetry = false; A2.majorError = ''; A2.majorRetry = false; A2.majorDamaged = false; }
    else if (kind === 'group') { A2.group = null; A2.groupError = ''; A2.groupRetry = false; }
    else { A2.player = null; A2.playerError = ''; A2.playerRetry = false; }
  }
  // What a refusal makes unusable. A group's table or a friend's card: the card, the table and
  // the list of the viewer's groups (none of them is in the session copy). The Major itself (it
  // left the archive, or its stored data is damaged): its session copy and the list of Majors as
  // well; both are asked again when shown.
  function archiveForget(A2, kind, args, e) {
    A2.player = null; A2.group = null; A2.groups = null;
    if (kind === 'major' || archiveDamaged(e)) { delete A2.cache[archivePath('major', args)]; A2.major = null; A2.list = null; A2.error = false; }
  }
  // The place on the page across the wait: the short «Загружаем…» page cannot hold it, so it is
  // set again once the answer is drawn, unless the viewer scrolled meanwhile.
  function archiveScroll(A2, top) { window.scrollTo(0, top); A2.keep = top > 0 ? { top, at: window.scrollY } : null; }
  function archiveScrollBack(A2) {
    const k = A2.keep; A2.keep = null;
    if (k && k.at !== k.top && window.scrollY === k.at) window.scrollTo(0, k.top);
  }
  // One answer of the server for the archive screen that is open. An answer that comes after the
  // viewer went elsewhere is dropped.
  async function archiveAsk(kind) {
    const A2 = arState(), view = 'archive-' + kind, args = archiveArgs(A2), path = archivePath(kind, args);
    if (A2.asking === A2.viewEpoch) return;            // the answer for this very screen is on its way
    const epoch = A2.asking = A2.viewEpoch;
    const live = () => A2 === S.ar && epoch === A2.viewEpoch && S.view === view;
    try {
      const d = await api(path);
      if (!live()) return;
      if (kind === 'major') {
        const { groups, ...own } = d;
        archiveHide(A2, kind);
        A2.cache[path] = A2.major = own; A2.groups = groups || [];
        // The list of Majors called it damaged: it was restored meanwhile, the list is asked again.
        if (A2.list?.majors?.some((m) => m.key === args.major && m.damaged)) { A2.list = null; A2.error = false; }
      } else if (kind === 'group') { archiveHide(A2, kind); A2.group = d; }
      else { archiveHide(A2, kind); A2.player = d; }
    } catch (e) {
      if (!live()) return;
      if (e.status === 401) { authLost(e.code); return; }
      // No answer at all: the browser's own words («Failed to fetch») are not shown.
      const retry = transient(e), text = e.status ? e.message || 'Не удалось загрузить архив' : 'Нет связи с сервером.';
      archiveHide(A2, kind);
      if (!retry) archiveForget(A2, kind, args, e);
      if (kind === 'major') {
        if (A2.major) { A2.groupsRetry = retry; A2.groupsError = retry ? ARCHIVE_GROUPS_NO_LINK : text; }
        else { A2.majorRetry = retry; A2.majorError = retry ? text + ' ' + NO_LINK : text; A2.majorDamaged = archiveDamaged(e); }
      } else if (kind === 'group') { A2.groupRetry = retry; A2.groupError = retry ? ARCHIVE_GROUP_NO_LINK : text; }
      else {
        A2.playerRetry = retry;
        A2.playerError = retry ? ARCHIVE_NO_LINK : e.status === 403 || e.status === 404 ? 'Состав беседы или настройки игрока изменились.' : text;
      }
    } finally { if (A2.asking === epoch) A2.asking = 0; }
    if (live()) { render(); archiveScrollBack(A2); }
  }
  // An entry to an archive screen: an open (the top of the page) or a return (`back`: the place
  // the viewer left). The group data of the screen are hidden until the server answers.
  function openArchive(kind, args, back) {
    const A2 = arState(), view = 'archive-' + kind;
    if (kind === 'major') { A2.majorKey = args.major; A2.major = A2.cache[archivePath(kind, args)] || null; }
    if (kind === 'group') A2.groupChat = args.chat;
    if (kind === 'player') A2.playerKey = args.player;
    archiveHide(A2, kind);
    S.scrolls[S.view] = window.scrollY;
    ++A2.viewEpoch;
    S.view = view; render(); archiveScroll(A2, back ? S.scrolls[view] || 0 : 0);
    return archiveAsk(kind);
  }
  // The 30-second timer (`quiet`: the screen stays as it is until the answer) and the return to
  // the app or of the network (the group data are hidden until the answer). True on an archive
  // screen with group data. A refusal is final and is not asked again.
  function archiveCheck(quiet) {
    const kind = ARCHIVE_KIND[S.view];
    if (!kind) return false;
    const A2 = arState();
    const shown = kind === 'major' ? A2.groups || A2.groupsRetry || A2.majorRetry : kind === 'group' ? A2.group || A2.groupRetry : A2.player || A2.playerRetry;
    if (!shown) return true;
    if (!quiet) { const top = window.scrollY; archiveHide(A2, kind); render(); archiveScroll(A2, top); }
    archiveAsk(kind);
    return true;
  }
  function archiveBack() {
    const A2 = arState(), v = S.view;
    const to = v === 'archive-player' ? 'archive-group' : v === 'archive-group' || v === 'archive-stage' ? 'archive-major' : 'archive';
    if (ARCHIVE_KIND[v]) archiveHide(A2, ARCHIVE_KIND[v]);
    // 1.4.1 (UI-01): a return is an entry: the screen behind asks the server again.
    if (ARCHIVE_KIND[to]) { openArchive(ARCHIVE_KIND[to], archiveArgs(A2), true); return; }
    ++A2.viewEpoch;
    S.view = to; render(); window.scrollTo(0, S.scrolls[to] || 0);
    if (to === 'archive' && !A2.list) fetchArchive();
  }
  function renderArchive() {
    const A2 = arState(), d = A2.list, cur = S.data?.major?.name || 'Текущий мажор';
    let html = pageHead('Архив', 'Прошлые мажоры и ваши итоги');
    if (!d) {
      return html + (A2.error ? banner('bad', 'alert', 'Не удалось загрузить архив', 'Проверьте соединение и попробуйте ещё раз.', actionGroup(button('archive-reload', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
        : '<p class="empty" role="status">Загружаем архив…</p>');
    }
    if (!d.majors.length) {
      return html + '<section class="panel ar-empty"><span class="ar-ic" aria-hidden="true">' + icon('arch') + '</span><h2>Здесь появятся прошлые мажоры</h2>' +
        '<p class="muted">' + esc(cur) + ' попадёт сюда, когда закончится, вместе с вашими прогнозами и итогами.</p>' +
        actionGroup(button('current', 'К прогнозам', { kind: 'secondary' })) + '</section>' +
        '<section class="panel">' + secTitle('Что будет в архиве') + listRow({ lead: lead('cup'), title: 'Итог каждого мажора', sub: 'чемпион, ваши зачёты и место' }) +
        listRow({ lead: lead('target'), title: 'Ваши прогнозы', sub: 'только просмотр, с отметками «верно» и «мимо»' }) +
        listRow({ lead: lead('group'), title: 'Итоги бесед', sub: 'кто выиграл в каждой беседе' }) + '</section>';
    }
    const t = d.totals;
    html += banner('warn', 'clock', cur + ' идёт сейчас', 'Он попадёт в архив, когда бот перейдёт на следующий мажор. Прогнозы — во вкладке «Пики».') +
      secTitle('За всё время') + '<div class="kpis">' +
      '<div class="kpi-t"><span>Мажоров с прогнозом</span><strong>' + esc(t.played) + ' из ' + esc(t.majors) + '</strong></div>' +
      '<div class="kpi-t"><span>Зачётов</span><strong>' + esc(t.passes) + ' из ' + esc(t.passes_max) + '</strong></div>' +
      '<div class="kpi-t"><span>Лучшее место</span><strong>' + esc(t.best_place ?? '—') + '</strong></div>' +
      '<div class="kpi-t"><span>Чемпион угадан</span><strong>' + esc(t.champion_hits) + ' ' + plural(t.champion_hits, 'раз', 'раза', 'раз') + '</strong></div></div>' +
      (d.damaged ? '<p class="muted fnote" style="margin:0 0 14px">В сводку не ' + plural(d.damaged, 'вошёл', 'вошли', 'вошли') + ' ' + esc(d.damaged) + ' ' +
        plural(d.damaged, 'турнир', 'турнира', 'турниров') + ': данные в архиве повреждены.</p>' : '') +
      secTitle('Мажоры') + d.majors.map((m) => {
        // 1.4.1 (ARC-04): a Major whose stored data is damaged is not shown as a played or a
        // skipped one; its page says the same and opens again once the entry is restored.
        if (m.damaged) return '<button type="button" class="panel ar-card" data-action="archive-open" data-major="' + esc(m.key) + '">' +
          '<span class="row2"><b class="ar-name">' + esc(m.name) + '</b>' + icon('chev') + '</span>' +
          '<span class="muted ar-dates">' + esc(fmtSpan(m.start, m.end)) + '</span>' +
          '<span class="muted ar-none">Данные турнира в архиве повреждены. Итоги игроков сохранены, страница откроется после восстановления.</span></button>';
        const mine = m.mine, champ = m.champion_team || (m.champion ? { name: m.champion } : null);
        const verdict = !mine || !m.champion ? '' : mine.champion_pick ? (mine.champion_hit ? ' · вы угадали' : ' · вы не угадали') : '';
        return '<button type="button" class="panel ar-card" data-action="archive-open" data-major="' + esc(m.key) + '">' +
          '<span class="row2"><b class="ar-name">' + esc(m.name) + '</b>' + icon('chev') + '</span>' +
          '<span class="muted ar-dates">' + esc(fmtSpan(m.start, m.end)) + (m.complete ? '' : ' · итоги неполные') + '</span>' +
          (champ ? '<span class="ar-champ">' + logo(champ, 'xs') + '<span>Чемпион: <b>' + esc(champ.name) + '</b>' + verdict + '</span>' +
            (mine && mine.champion_pick ? mark(mine.champion_hit ? 'correct' : 'wrong') : '') + '</span>' : '') +
          (mine ? '<span class="ar-res"><span><strong>' + esc(mine.passes) + '<small> из ' + esc(m.pass_total) + '</small></strong><small>' +
              plural(mine.passes, 'зачёт', 'зачёта', 'зачётов') + ' · ' + points(mine.points) + '</small></span>' +
              (m.medal && m.medal.done ? '<span class="md-arm">' + mdImg(m.medal.level, m.medal.design, 44) + '<small>' + esc(MD_TITLE[m.medal.level] || '') + '<br>' + esc(m.medal.done) + ' из 11</small></span>' : '') +
              '<span class="r"><strong>' + esc(mine.place ?? '—') + '</strong><small>место из ' + esc(fmtCount(m.players)) + '</small></span></span>' +
              arCells(arStages(m), mine.stages)
            : '<span class="muted ar-none">Вы не участвовали</span>') + '</button>';
      }).join('');
    return html;
  }
  function stageSummary(st) {
    const names = (pred) => st.teams.filter(pred).map((t) => t.name);
    if (st.kind === 'playoffs') {
      const pair = (st.results?.sf || []).filter(Boolean);
      return pair.length === 2 ? 'финал: ' + pair.join(' — ') : st.results?.final ? 'чемпион: ' + st.results.final : 'итогов нет';
    }
    const a = names((t) => t.w === 3 && t.l === 0), b = names((t) => t.w === 0 && t.l === 3);
    return a.length || b.length ? '3–0: ' + (a.join(', ') || '—') + ' · 0–3: ' + (b.join(', ') || '—') : 'итогов нет';
  }
  function renderArchiveMajor() {
    const A2 = arState(), d = A2.major, back = { action: 'archive-back', label: 'Архив' };
    if (!d) return pageHead('Архив', '', back) + (A2.majorError ? banner('bad', 'alert', A2.majorDamaged ? 'Страница турнира недоступна' : 'Не удалось загрузить мажор', esc(A2.majorError), actionGroup(button('archive-major-reload', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
      : '<p class="empty" role="status">Загружаем…</p>');
    const m = d.major, mine = d.mine;
    let html = pageHead(m.name, esc(fmtSpan(m.start, m.end)) + (m.complete ? ' · завершён' : ' · итоги неполные'), back);
    if (!m.complete) html += banner('warn', 'info', 'Итоги неполные', 'Бот перешёл на следующий мажор до конца этого. Показано то, что было известно в момент перехода.');
    if (!mine) html += banner('warn', 'info', 'Вы не участвовали', 'Прогнозов на этот мажор нет, поэтому здесь итоги турнира и итоги ваших бесед.');
    else {
      const pct = mine.below > 0 && m.players > 1 ? Math.round(mine.below / m.players * 100) : 0;
      html += '<section class="panel"><div class="ar-res big"><span><span class="muted">Ваш итог</span><strong>' + esc(mine.passes) + '<small>/' + esc(m.pass_total) + '</small></strong><small>' +
        plural(mine.passes, 'зачёт', 'зачёта', 'зачётов') + ' за мажор</small></span><span class="r"><span class="muted">Место</span><strong>' + esc(mine.place ?? '—') + '</strong><small>из ' +
        players(m.players) + '</small></span></div><p class="muted" style="margin-top:8px">' + points(mine.points) + ': все верные пики за турнир.' + (pct ? ' Вы выше ' + pct + ' % игроков.' : '') + '</p></section>';
    }
    if (d.medal && d.medal.done) {
      const lv = MD_LEVELS.includes(d.medal.level) ? d.medal.level : 'none';
      html += '<section class="panel md-panel">' + secTitle('Медаль этого мажора') + '<button type="button" class="md-hero tap" data-action="medal-past" data-major="' + esc(m.key) + '">' + mdImg(lv, d.medal.design, 72) +
        '<span class="md-hero-t"><small>Заморожена при переходе на следующий мажор</small><b>' + esc(MD_TITLE[lv]) + '</b>' + mdPips(lv) + '<small>' + esc(d.medal.done) + ' из 11 заданий</small></span>' + icon('chev') + '</button></section>';
    }
    if (m.champion) {
      const pick = mine?.champion_pick;
      html += '<div class="champ won">' + icon('cup') + '<b>' + esc(m.champion) + '</b><p class="muted">Чемпион мажора' +
        (pick ? ' · ваш прогноз: ' + esc(pick) + ' ' + markWord(mine.champion_hit ? 'correct' : 'wrong') : '') + '</p></div>';
    }
    html += '<section class="panel">' + secTitle(mine ? 'Стадии' : 'Итоги стадий') + d.stages.map((st) => {
      const c = st.cell, attrs = 'data-stage-key="' + esc(st.key) + '"';
      if (!mine) return listRow({ action: 'archive-stage', attrs, title: esc(st.title), sub: esc(stageSummary(st)) });
      if (!st.picks) return listRow({ action: 'archive-stage', attrs, title: esc(st.title), sub: 'Нет прогноза' });
      const ev = st.eval || {}, total = st.kind === 'playoffs' ? 7 : 10;
      const score = c && c.correct != null ? c : ev;
      const right = st.late ? badge('поздний', 'warn') : st.kind === 'playoffs' ? badge(esc(score.challenges_done ?? 0) + ' из 3', score.challenges_done === 3 ? 'ok' : score.challenges_done ? '' : 'bad')
        : badge(score.passed ? 'зачёт' : 'без зачёта', score.passed ? 'ok' : 'bad');
      return listRow({ action: 'archive-stage', attrs, title: esc(st.title), value: right,
        sub: esc(score.correct ?? 0) + ' из ' + total + ' верно' + (st.kind === 'playoffs' ? ' · зачёты плей-офф' : '') + (st.late ? ' · в зачёт не идёт' : '') });
    }).join('') + '</section>';
    // 1.4.1 (UI-01): the viewer's groups come only from the server's answer to this entry.
    const groups = A2.groups;
    html += '<section class="panel">' + secTitle('Беседы') + (!groups ? (A2.groupsError ? '<p class="muted">' + esc(A2.groupsError) + '</p>' +
        (A2.groupsRetry ? actionGroup(button('archive-groups-retry', 'Повторить', { kind: 'secondary', icon: 'refresh' })) : '')
        : '<p class="muted" role="status">Проверяем доступ к итогам бесед…</p>')
      : groups.length ? groups.map((g) => listRow({ action: 'archive-group', attrs: 'data-chat="' + esc(g.chat_id) + '"',
      lead: '<span class="av" aria-hidden="true">' + esc(initials(g.title)) + '</span>', title: esc(g.title),
      sub: g.place ? esc(g.place) + ' место из ' + esc(g.of) : 'выиграл ' + esc(g.winner) + ' · ' + points(g.winner_points),
      value: g.winner_me ? badge('победа', 'ok') : '' })).join('') : '<p class="muted">В ваших беседах никто не играл в этот мажор.</p>') + '</section>';
    return html + '<p class="muted fnote">Только просмотр. Итоги заморожены при переходе на следующий мажор и больше не пересчитываются (правила подсчёта «' + esc(m.rules_version) + '», зачёт на стадии — ' + esc(m.threshold) + ' из 10).</p>';
  }
  function archiveTable(st) {
    const order = [...st.teams].sort((a, b) => (b.w - a.w) || (a.l - b.l) || a.name.localeCompare(b.name));
    const catLabel = { '3-0': '3–0', adv: 'Проход', '0-3': '0–3' };
    return '<section class="panel">' + secTitle('Итоговая таблица') + '<div class="ar-table">' + order.map((t, i) => {
      const cat = st.picks ? catOf(st.picks, t.name) : null, status = st.eval?.items?.[t.name] || '';
      return '<div class="ar-tr"><span class="pl">' + (i + 1) + '</span>' + logo(t, 'sm') + '<span class="nm">' + esc(t.name) + '<small>' + (t.w >= 3 ? 'Прошла' : 'Вылетела') + '</small></span>' +
        '<span class="rec">' + esc(t.w) + '–' + esc(t.l) + '</span>' + (cat ? badge(catLabel[cat] || cat, 'warn') + (mark(status) || '<span></span>') : '<span></span><span></span>') + '</div>';
    }).join('') + '</div></section>';
  }
  function renderArchiveStage() {
    const A2 = arState(), d = A2.major, st = d?.stages?.find((s) => s.key === A2.stageKey);
    const back = { action: 'archive-back', label: d?.major?.name || 'Мажор' };
    if (!st) return pageHead('Стадия', '', back) + '<p class="empty">Стадия не найдена.</p>';
    const done = st.end_at ? (st.kind === 'playoffs' ? 'Завершён ' : 'завершена ') + fmtDay(st.end_at) : '';
    if (st.kind === 'playoffs') {
      return pageHead(st.title, esc(done || 'Плей-офф'), back) + (st.late ? banner('warn', 'clock', 'Поздний прогноз', 'Сохранён после закрытия приёма и в зачёт не идёт.') : '') +
        renderPlayoffs(st, true);
    }
    let html = pageHead(st.title, 'Швейцарская система' + (done ? ' · ' + esc(done) : ''), back);
    if (st.picks && st.eval) {
      const ev = st.eval;
      html += '<section class="panel"><div class="score-head"><div><span class="muted">Ваш счёт</span><strong class="score-k">' + esc(ev.correct) + '<small>/10</small></strong></div><div class="pills">' +
        (st.late ? pill('поздний', 'warn') : pill(ev.passed ? 'Зачёт' : 'Без зачёта', ev.passed ? 'ok' : 'bad')) + pill(esc(ev.correct) + ' верно') + pill(esc(ev.wrong) + ' мимо') + '</div></div>' +
        (st.late ? '<p class="muted" style="margin-top:6px">Прогноз сохранён после закрытия приёма и в зачёт не идёт.</p>' : '') + '</section>' +
        '<section class="panel">' + secTitle('Ваш прогноз') + swissPickChips(st, st.picks, ev) +
        '<p class="muted" style="margin-top:8px">' + (st.saved_at ? 'Сохранён ' + esc(fmtDate(st.saved_at)) + ' · ' : '') + 'только просмотр</p></section>';
    } else html += '<section class="panel"><p class="muted">Вы не делали прогноз на эту стадию.</p></section>';
    return html + archiveTable(st);
  }
  function renderArchiveGroup() {
    const A2 = arState(), d = A2.group, m = A2.major?.major;
    const back = { action: 'archive-back', label: m?.name || 'Мажор' };
    if (!d) return pageHead('Беседа', '', back) + (A2.groupError ? (A2.groupRetry ? banner('neutral', 'info', 'Нет связи с сервером', esc(A2.groupError), actionGroup(button('archive-group-retry', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
      : banner('bad', 'alert', 'Итог беседы недоступен', esc(A2.groupError))) : '<p class="empty" role="status">Загружаем…</p>');
    const list = arStages(d), winners = d.rows.filter((r) => r.place === 1);
    let html = pageHead(d.group.title, 'Итог беседы · ' + esc(d.major.name), back);
    if (winners.length) {
      const w = winners[0];
      html += '<div class="champ won">' + icon('cup') + '<b>' + esc(winners.length > 1 ? winners.map((x) => x.name).join(', ') : w.name) + '</b><p class="muted">' +
        (winners.length > 1 ? 'Победители беседы' : 'Победитель беседы') + (winners.some((x) => x.me) ? ' · это вы' : '') + '</p></div>';
    }
    const body = d.rows.map((r) => r.points == null ? friendRow(r, { place: null, sub: 'Нет прогнозов на этот мажор', right: '—' }) :
      friendRow(r, { place: r.place, sub: 'зачётов ' + esc(r.passes) + ' из ' + esc(d.pass_total), right: esc(r.points) + '<em>' + plural(r.points, 'очко', 'очка', 'очков') + '</em>',
        ...(r.picks ? { action: 'archive-player', attrs: ' data-player="' + esc(r.key) + '"' } : {}), lines: arCells(list, r.stages) })).join('');
    return html + '<section class="panel flist">' + body + '<p class="muted fnote">Итог по прогнозам, сохранённым в срок. В таблице нынешние участники рейтинга беседы. Нажмите на игрока, чтобы открыть его прогнозы на этом мажоре.</p></section>';
  }
  function renderArchivePlayer() {
    const A2 = arState(), d = A2.player, g = A2.group;
    const back = { action: 'archive-back', label: g?.group?.title || 'Беседа' };
    if (!d) return pageHead('Прогнозы игрока', '', back) + (A2.playerError ? (A2.playerRetry ? banner('neutral', 'info', 'Нет связи с сервером', esc(A2.playerError), actionGroup(button('archive-player-retry', 'Повторить', { kind: 'secondary', icon: 'refresh' })))
      : banner('neutral', 'info', 'Прогноз недоступен', esc(A2.playerError))) : '<p class="empty" role="status">Загружаем…</p>');
    const p = d.player;
    let html = pageHead(p.name, 'Прогнозы на ' + esc(d.major?.name || g?.major?.name || 'мажор') + ' · только просмотр', back);
    if (!d.visible) return html + banner('neutral', 'info', 'Игрок показывает только счёт', 'Он не разрешил показывать участникам свой прогноз.');
    return html + d.stages.map((st) => {
      const ev = st.eval, total = st.kind === 'playoffs' ? 7 : 10;
      return '<section class="panel">' + secTitle(st.title + (ev ? ' · ' + ev.correct + ' из ' + total : '')) +
        (st.picks ? (st.kind === 'playoffs' ? playoffChips(st, st.picks, ev) : swissPickChips(st, st.picks, ev)) : '<p class="muted">Нет прогноза на эту стадию</p>') + '</section>';
    }).join('');
  }

  // Screens of the two tabs and their controls (called from render(), onViewClick() and onBack()).
  const TAB_RENDER = { ranking: renderRanking, archive: renderArchive, 'rating-full': renderRatingFull, 'rating-player': renderRatingPlayer,
    'rating-name': renderRatingName, 'archive-major': renderArchiveMajor, 'archive-stage': renderArchiveStage,
    'archive-group': renderArchiveGroup, 'archive-player': renderArchivePlayer,
    medal: renderMedal, 'medal-past': renderMedalPast, 'medal-admin': renderMedalAdmin };
  function tabClick(a, el) {
    const R = rtState(), A2 = arState();
    if (a === 'rating-reload') { R.mainError = false; fetchRatingMain(); }
    else if (a === 'rating-full') openRatingFull();
    else if (a === 'rating-scope') { const k = el.dataset.scope; if (k === 'tournament' || stages().some((s) => s.key === k)) { haptic('select'); fetchRatingFull(k); } }
    else if (a === 'rating-more') fetchRatingFull(R.scope, true);
    else if (a === 'rating-refresh') fetchRatingFull(R.scope);
    else if (a === 'rating-player') openRatingPlayer(el.dataset.player);
    else if (a === 'rating-player-back') closeRatingPlayer();
    else if (a === 'rating-back') toRanking();
    else if (a === 'rating-mine') openMine(el.dataset.stageKey);
    else if (a === 'rating-name') openRatingName('ranking');
    else if (a === 'rating-name-pick') {
      if (R.name && !R.name.saving && ['short', 'hidden', 'custom'].includes(el.dataset.choice)) { R.name.choice = el.dataset.choice; R.name.error = ''; haptic('select'); render(); }
    }
    else if (a === 'rating-name-save') saveRatingName();
    else if (a === 'rating-name-back') closeRatingName();
    else if (a === 'archive-reload') { A2.error = false; render(); fetchArchive(); }
    else if (a === 'archive-open') openArchive('major', { major: el.dataset.major });
    else if (a === 'archive-back') archiveBack();
    else if (a === 'archive-stage') {
      if (A2.major?.stages?.some((s) => s.key === el.dataset.stageKey)) {
        archiveHide(A2, 'major'); ++A2.viewEpoch;   // 1.4.1: the list of groups is asked again on return
        A2.stageKey = el.dataset.stageKey; S.scrolls[S.view] = window.scrollY; S.view = 'archive-stage'; render(); window.scrollTo(0, 0);
      }
    }
    else if (a === 'archive-group') openArchive('group', { major: A2.majorKey, chat: el.dataset.chat });
    else if (a === 'archive-player') openArchive('player', { major: A2.majorKey, chat: A2.groupChat, player: el.dataset.player });
    else if (a === 'archive-major-reload') openArchive('major', { major: A2.majorKey });
    else if (a === 'archive-player-retry' || a === 'archive-group-retry' || a === 'archive-groups-retry') archiveCheck(false);
    else if (a === 'rating-player-retry') refreshRatingPlayer();
    else return false;
    return true;
  }
  function tabBack() {
    if (MEDAL_VIEWS.has(S.view)) medalBack();
    else if (S.view === 'rating-player') closeRatingPlayer();
    else if (S.view === 'rating-name') closeRatingName();
    else if (S.view === 'rating-full') toRanking();
    else if (TAB_VIEWS.has(S.view)) archiveBack();
    else return false;
    return true;
  }
  function stageHealth(st) {
    return S.data?.match_data?.stages?.[st?.key] || S.data?.hltv || {};
  }
  const matchSource = (st) => { const h=stageHealth(st); return h.accepted_provider || (h.provenance?.length>1?'mixed':h.provenance?.[0] || h.source); };
  function sourceLine(st) {
    const h=stageHealth(st);
    const src=matchSource(st);
    const label=({hltv:'HLTV',pandascore:'PandaScore',mixed:'Два источника: HLTV + PandaScore'})[src] || 'Источник неизвестен';
    const last=h.last_accepted || h.last_success;
    if (!src && h.has_data===false) return 'Данные недоступны / обновление ожидается';
    if (!src && !S.data?.major?.updated_at && !last) return 'Данные недоступны / обновление ожидается';
    if (!src && h.has_data!==true && S.data?.match_data?.stages?.[st?.key]?.source===null) return 'Данные недоступны / обновление ожидается';
    const timestamp=last?' · обновлено '+fmtDate(last):'';
    if (h.conflict || h.partial) return label+' · данные уточняются'+timestamp;
    if (h.stale || S.readError || !S.data?.major?.updated_at) return label+' · сохранённая копия'+timestamp;
    return label+(src==='pandascore'&&S.data.match_data?.mode==='auto'?' · резерв':'')+timestamp;
  }
  // v1.3.1 fix 3: one rule for back controls. Telegram's own BackButton (6.1+) is the
  // back control; in-page "Назад"/"Назад в профиль" buttons appear only without it.
  function nativeBack(){try{return !!(inTelegram && tg?.BackButton?.show && tg.isVersionAtLeast?.('6.1'));}catch(_){return false;}}
  function renderRules() {
    const threshold=S.data?.threshold;
    const origin=S.rulesOrigin==='steam'?'Профиль':READ_VIEWS.has(S.rulesOrigin)?'Матчи':'Пики';
    return pageHead('Правила Pick’em',esc(S.data?.major?.name||''),{action:'back',label:origin})+
      '<section class="panel rules-card"><h2 class="card-title">1. Швейцарская система</h2><p class="muted" style="margin:2px 0 6px">16 команд · 10 прогнозов на каждую стадию</p>'+
      kv('3–0 · без поражений','2 команды')+kv('Проход · 3–1 или 3–2','6 команд')+kv('0–3 · без побед','2 команды')+
      '<p class="callout">'+(Number.isInteger(threshold)?'Для зачёта нужно '+esc(threshold)+' '+plural(threshold,'верный','верных','верных')+' из 10.':'Порог зачёта пока неизвестен.')+'</p>'+
      '<p class="muted" style="margin-top:8px">Победы и поражения считаются по матчам, а не по картам.</p></section>'+
      '<section class="panel rules-card"><h2 class="card-title">2. Плей-офф</h2><p class="muted" style="margin:2px 0 8px">Три отдельных зачёта:</p><ol class="steps">'+
      '<li>Не менее 2 верных прогнозов из 4 четвертьфиналов.</li><li>Не менее 1 верного прогноза из 2 полуфиналов.</li><li>Верно предсказанный чемпион.</li></ol></section>'+
      '<section class="panel rules-card"><h2 class="card-title">3. Приём прогнозов и Steam</h2><p class="muted" style="margin-top:4px">Сохранённые прогнозы можно менять до закрытия приёма стадии. После закрытия изменения запрещены.</p>'+
      '<p class="muted">Привязка Steam — только в профиле или личном чате. Сохранение в боте и синхронизация с игрой — разные действия.</p></section>'+
      // 1.5.1: «Медаль мажора»
      '<section class="panel rules-card md-rules"><h2 class="card-title">4. Медаль мажора</h2>'+
      '<p>На каждый мажор — одна медаль и 11 заданий, как в Pick’em в игре. Уровень зависит от числа выполненных заданий:</p>'+
      '<div class="md-rl">'+MD_LEVELS.slice(1).map((l)=>'<span>'+mdImg(l,1,32)+'<b>'+MD_TITLE[l]+'</b><small>'+(l==='bronze'?'1 любое задание':l==='diamond'?'все 11':mdTasksWord(MD_NEED[l]))+'</small></span>').join('')+'</div>'+
      '<ul><li>Задания по каждой стадии: все прогнозы до старта и пять верных; в плей-офф — все семь прогнозов до старта, два верных четвертьфинала, верный полуфинал и верный гранд-финал.</li>'+
      '<li>Начать можно в любой момент мажора: первое задание — прогноз на любую стадию. Задания стадий, которые уже начались, выполнить нельзя, поэтому потолок медали ниже: со Stage 1 — бриллиант, со Stage 2 — золото (до 9 заданий), со Stage 3 — золото (7), с плей-офф — серебро (5).</li>'+
      '<li>Считаются только прогнозы, сохранённые до дедлайна. Прогноз из игры через Steam тоже считается. «Пять верных» — всегда пять, какой бы ни был порог зачёта.</li>'+
      '<li>Выполненное задание не пропадает. Когда мажор уходит в архив, медаль замораживается.</li>'+
      '<li>Рисунков 20. Каждому игроку рисунок выпадает случайно с первым заданием мажора и остаётся до конца мажора на всех уровнях. В следующем мажоре — новый случайный рисунок.</li>'+
      '<li>В общем рейтинге видны медаль и число заданий, но не какие именно задания. У «Скрытого игрока» видна только медаль текущего мажора.</li></ul></section>'+
      actionGroup(button('current','К прогнозам',{kind:'secondary'}),'strict','page-actions rules-actions');
  }
  function renderPublicRead(st) {
    if(S.view==='rules') return renderRules(); // older callers
    const h=stageHealth(st), stale = S.readError || h.stale || h.partial || h.conflict || !S.data.major?.updated_at;
    const p = st.public_matches || {};
    const date = (ts, timeOnly = false) => {
      if (!Number.isFinite(ts) || ts<=0) return timeOnly?'—':'Дата уточняется';
      try { return new Intl.DateTimeFormat('ru-RU', {timeZone:displayZone(),...(timeOnly?{hour:'2-digit',minute:'2-digit'}:{day:'numeric',month:'long',year:'numeric'})}).format(new Date(ts*1000)); }
      catch (_) { return timeOnly?'—':'Дата уточняется'; }
    };
    const seen=new Set();
    // 1.4.0 fix 2: finished matches newest first (the owner's request: the latest day on top, no
    // scrolling past the first days of the Major); the schedule and LIVE stay soonest first.
    const stamp=m=>Number.isFinite(m.time)&&m.time>0?m.time:null;
    const newestFirst=(a,b)=>(stamp(b)??-Infinity)-(stamp(a)??-Infinity)||b.id-a.id;
    const soonestFirst=(a,b)=>(a.time||Infinity)-(b.time||Infinity)||a.id-b.id;
    function rows(items, kind) {
      const groups=new Map();
      for(const m of [...(items||[])].sort(kind==='results'?newestFirst:soonestFirst)) {
        if(seen.has(m.id))continue;seen.add(m.id);
        const when=date(m.time);
        if(!groups.has(when))groups.set(when,[]);
        groups.get(when).push(m);
      }
      const card=m=>{
        const t1=m.t1 || 'Команда уточняется',t2=m.t2 || 'Команда уточняется';
        const detail=kind==='results'?'Победитель: '+m.winner+(m.score?' · '+m.score:''):kind==='live'?'LIVE'+(m.score?' · '+m.score:''):kind==='pending'?'Статус уточняется':'Начало '+date(m.time,true);
        const chip=kind==='results'?(m.score||'—'):kind==='live'?(m.score||'—'):kind==='pending'?'?':date(m.time,true);
        const top=kind==='live'?'<span><span class="live-badge">LIVE</span></span><span></span>':
          kind==='results'?'<span>Завершён</span><span>Победитель: '+esc(m.winner)+'</span>':
          kind==='pending'?'<span>'+(m.last_known_live?'Последний известный статус: LIVE':'Статус уточняется')+'</span><span>уточняется</span>':'';
        // Release v1.0 (BUG-10): a match with no HLTV page of its own links the page of its stage's event.
        const url=safeMatchURL(m.url)?'<button type="button" class="link-button" data-action="match-link" aria-label="'+esc('Открыть матч на HLTV: '+t1+' — '+t2)+'" data-url="'+esc(m.url)+'">Матч на HLTV ↗</button>':
          !m.url&&safeEventURL(m.event_url)?'<button type="button" class="link-button" data-action="event-link" aria-label="'+esc('Открыть событие на HLTV: '+t1+' — '+t2)+'" data-url="'+esc(m.event_url)+'">Событие на HLTV ↗</button>':'';
        const side=(name,index)=>{
          const won=kind==='results' && m.winner_side===index, lost=kind==='results' && m.winner_side && m.winner_side!==index;
          return '<span class="match-side'+(won?' match-winner':lost?' match-loser':'')+'"'+(won?' role="group" aria-label="'+esc('Победитель: '+name)+'"':'')+'>'+logo(teamOf(st,name),'md')+'<b>'+esc(name)+'</b></span>';
        };
        return '<article class="read-match" data-match-id="'+esc(m.id)+'">'+(top?'<div class="mtop">'+top+'</div>':'')+
          '<div class="compact-match" role="group" aria-label="'+esc(t1+' — '+t2+' · '+detail)+'">'+
          side(t1,1)+'<strong class="match-score'+(kind==='upcoming'||kind==='pending'?' t':'')+'"'+(kind==='upcoming'&&chip==='—'?' aria-label="Время уточняется"':'')+'>'+esc(chip)+'</strong>'+side(t2,2)+'</div>'+
          (h.provenance?.length>1&&m.source?'<small class="match-note">Источник: '+esc(m.source==='hltv'?'HLTV':'PandaScore')+'</small>':'')+
          (url?'<div class="match-link">'+url+'</div>':'')+'</article>';
      };
      return [...groups].map(([when,ms])=>'<h3 class="dh date-group">'+esc(when)+'</h3><div class="match-grid">'+ms.map(card).join('')+'</div>').join('');
    }
    const has=h.has_match_data ?? h.has_data ?? (st.teams?.length>0 || Object.values(p).some(a=>a.length));
    let content='<div class="seg filter-bar" role="group" aria-label="Фильтр матчей" data-seg="filter">'+[['matches','Все','Все матчи'],['live','LIVE','Прямо сейчас'],['upcoming','Скоро','Предстоящие'],['results','Итоги','Завершённые']].map(([v,t,label])=>'<button type="button" data-filter="'+v+'" aria-label="'+label+'" aria-pressed="'+(v===S.view)+'" class="'+(v===S.view?'active':'')+'">'+t+'</button>').join('')+'</div>';
    const empty=text=>'<p class="empty">'+esc(h.partial?'Расписание уточняется':text)+'</p>';
    if(stale&&has)content+=banner('','alert','Данные могут быть устаревшими','Показана последняя сохранённая копия. Обновите данные кнопкой вверху.');
    if(!has&&stale)content+='<p class="empty" role="status">Не удалось загрузить матчи. Повторите позже.</p>';
    else {
    if(S.view==='matches'||S.view==='live') content+='<h2 class="dh">Прямо сейчас · LIVE</h2>'+(!stale&&rows(p.live,'live')||empty('Нет подтверждённых LIVE-матчей.'));
    if(S.view==='matches'||S.view==='upcoming') {
      if(h.pending>0)content+='<p class="note">Расписание уточняется · часть участников ещё неизвестна</p>';
      content+='<h2 class="dh">Расписание</h2>'+(rows((p.upcoming||[]).filter(m=>!Number.isFinite(m.time)||m.time>nowSec()),'upcoming')||empty('Нет предстоящих матчей.'));
    }
    if(S.view==='matches' || (S.view==='live' && p.pending?.some(m=>m.last_known_live))) {
      const pending=[...(p.pending||[]),...(stale?(p.live||[]).map(m=>({...m,last_known_live:true})):[]),...(stale?(p.upcoming||[]).filter(m=>Number.isFinite(m.time)&&m.time<=nowSec()):[])];
      if(pending.length)content+='<h2 class="dh">Статус уточняется</h2>'+rows(S.view==='live'?pending.filter(m=>m.last_known_live):pending,'pending');
    }
    if(S.view==='matches'||S.view==='results') content+='<h2 class="dh">Завершённые</h2>'+(rows((p.results||[]).filter(m=>m.winner&&[m.t1,m.t2].includes(m.winner)),'results')||empty('Нет подтверждённых результатов.'));
    }
    return '<section class="read-panel" aria-label="'+esc('Матчи · '+st.title)+'">'+content+'</section>'+
      actionGroup(button('current','К прогнозам',{kind:'secondary'}),'strict','page-actions');
  }
  // v1.3.2: match cards stay one per row on phones; two columns only when each
  // column keeps a readable card (≥ 300 px, i.e. tablets and desktop).
  const MATCH_COLUMN_MIN = 300;
  // Hotfix 1: does every team name fit beside its logo without breaking a word?
  function matchNamesFit(panel) {
    panel.classList.add('match-measure');
    const fit = [...panel.querySelectorAll('.match-side b')].every((name) => name.scrollWidth <= name.clientWidth + 1);
    panel.classList.remove('match-measure');
    return fit;
  }
  function fitMatchGrids() {
    if(!document.createElement || !document.querySelectorAll) return;
    for(const grid of document.querySelectorAll('.match-grid')) {
      if(!grid.clientWidth)continue;
      const gap=parseFloat(getComputedStyle(grid).columnGap)||0, available=(grid.clientWidth-gap)/2;
      let required=MATCH_COLUMN_MIN;
      for(const card of grid.children){
        const cs=getComputedStyle(card), row=card.querySelector('.compact-match'), chip=row?.querySelector('.match-score');
        if(!row||!chip)continue;
        const font=parseFloat(getComputedStyle(row.querySelector('.match-side b')).fontSize)||14;
        const logoWidth=row.querySelector('.logo')?.getBoundingClientRect().width||0;
        const textWidth=logoWidth+7+font*4;
        required=Math.max(required,2*textWidth+chip.getBoundingClientRect().width+
          2*(parseFloat(getComputedStyle(row).columnGap)||0)+parseFloat(cs.paddingLeft)+parseFloat(cs.paddingRight)+2);
      }
      grid.classList.toggle('two-columns',available>=required);
    }
    // Long names: one column first; if a name still does not fit, stack every card of the page.
    for(const panel of document.querySelectorAll('.read-panel')) {
      panel.classList.remove('match-stack');
      if(!panel.clientWidth || !panel.querySelector('.match-side b') || matchNamesFit(panel))continue;
      for(const grid of panel.querySelectorAll('.match-grid.two-columns'))grid.classList.remove('two-columns');
      if(!matchNamesFit(panel))panel.classList.add('match-stack');
    }
  }
  function safeMatchURL(raw) {
    try { if(typeof raw!=='string'||!/^https:\/\/(?:www\.)?hltv\.org\/matches\/[1-9]\d*\/[a-z0-9_-]+$/i.test(raw))return false; const u=new URL(raw); return u.protocol==='https:' && ['www.hltv.org','hltv.org'].includes(u.hostname) && !u.username && !u.password && !u.port && /^\/matches\/[1-9]\d*\/[a-z0-9_-]+$/i.test(u.pathname) && !u.search && !u.hash; }
    catch (_) {return false;}
  }
  // Release v1.0 (BUG-10): the HLTV page of a stage's event, by the same rules as safeMatchURL.
  function safeEventURL(raw) {
    try { if(typeof raw!=='string'||!/^https:\/\/(?:www\.)?hltv\.org\/events\/[1-9]\d*\/[a-z0-9_-]+$/i.test(raw))return false; const u=new URL(raw); return u.protocol==='https:' && ['www.hltv.org','hltv.org'].includes(u.hostname) && !u.username && !u.password && !u.port && /^\/events\/[1-9]\d*\/[a-z0-9_-]+$/i.test(u.pathname) && !u.search && !u.hash; }
    catch (_) {return false;}
  }

  function renderTabs() {
    const word = { upcoming: 'ожидается', open: 'приём открыт', live: 'идёт', finished: 'завершена' };
    const html = stages().map((s) => {
      const active = s.key === S.stageKey;
      return '<button type="button" class="tab' + (active ? ' active' : '') + '" data-stage="' + esc(s.key) + '" aria-pressed="' + active + '">' +
        '<span class="dot ' + esc(s.status) + '" aria-hidden="true"></span><span>' + esc(s.title) + '</span>' +
        (word[s.status] ? '<span class="sr-only">, ' + word[s.status] + '</span>' : '') + '</button>';
    }).join('');
    if (tabsSig !== html) { $tabs.innerHTML = html; tabsSig = html; }
  }

  // Status card: four independent facts as pills (official status, intake in the bot,
  // data freshness, Steam), then banners only for exceptional intake states.
  function officialPill(st) {
    if (st.match_status === 'uncertain' && st.status !== 'finished') return pill('Статус уточняется', 'warn');
    if (st.status === 'live') return pill('Официально: идёт' + (st.progress?.total ? ' · ' + esc(st.progress.played) + '/' + esc(st.progress.total) : ''));
    if (st.status === 'finished') return pill('Официально: завершена');
    return pill('Официально: ожидается');
  }
  function intakePill(st) {
    if (stageEditable(st)) {
      if (st.intake?.mode === 'open') return pill('Ручной приём', 'acc');
      return pill('Приём открыт' + (st.lock_at ? ' · <b data-left="' + esc(st.lock_at) + '">' + esc(fmtLeft(st.lock_at - nowSec())) + '</b>' : ''), 'acc');
    }
    // 1.5.1 (FA-01, FA-30): before the start «Авто» waits for the roster or the official bracket
    if (st.intake?.mode !== 'locked' && ['roster_incomplete', 'bracket_unconfirmed'].includes(st.intake?.reason)) return pill('Приём ещё не открыт');
    return pill(st.intake?.mode === 'locked' ? 'Закрыт вручную' : 'Приём закрыт');
  }
  function dataPill(st) {
    const kind = freshKind(st);
    if (kind === 'bad') return pill('Данные недоступны', 'bad');
    if (/сохранённая копия/.test(sourceLine(st))) return pill('Сохранённая копия', 'warn');
    if (kind === 'warn') return pill('Данные уточняются', 'warn');
    return kind === 'none' ? '' : pill('Данные актуальны', 'ok');
  }
  function statusCard(st) {
    const ik = st.intake || {}, sync = steamStage(st.key), size = st.kind === 'playoffs' ? 8 : 16;
    let pills = officialPill(st) + intakePill(st) + dataPill(st);
    if (st.status === 'upcoming' && st.teams.length < size) pills += pill('Состав: ' + st.teams.length + ' из ' + size, 'warn');
    if (sync) pills += pill('Steam: ' + esc(steamText(sync)), STEAM_LABEL[sync.status]?.[0] || '');
    let notes = '';
    if (stageEditable(st) && ik.late) {
      notes += banner('info', 'info', 'Приём открыт вручную', 'Официальный приём закрыт' + (st.lock_at ? ' (дедлайн ' + esc(fmtDate(st.lock_at)) + ')' : '') +
        '; в Steam приём закрыт. Новые прогнозы — поздние: в зачёт и рейтинг не идут.');
    } else if (stageEditable(st) && ik.mode === 'open') {
      notes += banner('info', 'info', 'Приём открыт вручную', 'Администратор открыл приём в боте. Официальный дедлайн и Steam не меняются.');
    } else if (ik.mode === 'open' && !ik.roster_ready) {
      notes += banner('', 'alert', 'Приём открыт вручную, но состав не подтверждён', 'Сохранить прогноз можно будет, когда подтвердится состав стадии.');
    } else if (ik.mode === 'locked') {
      notes += banner('neutral', 'lock', 'Приём закрыт вручную', 'Администратор закрыл приём в боте. Официальный статус и Steam не меняются.');
    } else if (ik.reason === 'bracket_unconfirmed') {
      // 1.5.1 (FA-01): pairs from the schedule of the source are no official bracket
      notes += banner('neutral', 'clock', 'Ждём официальную сетку', 'Пары четвертьфиналов известны, но сетка ещё не подтверждена в Pick\'em Steam. ' +
        'Приём откроется, когда она появится там или её подтвердит администратор.');
    } else if (ik.reason === 'roster_incomplete') {
      // 1.5.1 (FA-30): before, «Приём закрыт» without a reason
      notes += banner('neutral', 'clock', 'Ждём состав команд', (st.note ? esc(st.note) + '. ' : '') + 'Приём откроется, когда станут известны все участники стадии.');
    }
    if (st.late_pick) {
      notes += banner('', 'clock', 'Ваш прогноз сохранён поздно', 'После официального дедлайна: ' +
        (st.late_pick.has_ontime ? 'в зачёте остаётся версия до дедлайна.' : 'в зачёт и рейтинг не идёт.'));
    }
    const current = S.data?.current && S.stageKey !== S.data.current ? stages().find((s) => s.key === S.data.current) : null;
    const jump = current ? '<button type="button" class="link-btn stage-jump" data-action="active-stage">Текущая стадия: ' + esc(current.title) + icon('chev') + '</button>' : '';
    return '<section class="status-card" aria-label="Статус стадии"><div class="pills">' + pills + '</div>' + notes + jump + '</section>';
  }

  function segControl() {
    const g = S.data.group;
    if (!g) return '';
    return '<div class="seg mode-seg" role="group" aria-label="Режим просмотра" style="--seg-cols:2">' +
      '<button type="button" data-mode="mine" aria-pressed="' + (S.mode !== 'group') + '">Мой прогноз</button>' +
      '<button type="button" data-mode="group" aria-pressed="' + (S.mode === 'group') + '">Беседа · ' + esc(g.members || 0) + '</button></div>';
  }

  // ---------------------------------------------------------------- swiss
  function extraSwissTeams(st, picks) {
    const roster = new Set(st.teams.map(t => t.name));
    return [...new Set(CATS.flatMap(c => (picks[c.key] || [])))].filter(name => !roster.has(name));
  }

  function swissPickChips(st, picks, ev) {
    return forecastBlock(st, CATS.map((c) => {
      const names = picks?.[c.key] || [];
      return [c.label, names, ev ? names.map((n) => ev.items?.[n] || 'pending') : null];
    }));
  }

  function draftState(st, d) {
    if (d.dirty) return ['Черновик', 'acc'];
    if (st.picks && st.late_pick) return ['Сохранён поздно', 'warn'];
    if (st.picks) return ['Сохранён', 'ok'];
    return ['Новый', ''];
  }
  // Editor summary panel: state badge, count and deadline, undo, progress, slots, footer.
  function editorPanel(st, d, inner = '') {
    const n = pickCount(st, d.picks), total = pickTotal(st), [label, kind] = draftState(st, d);
    const meta = 'Выбрано ' + n + ' из ' + total + (st.lock_at && !st.intake?.late && st.intake?.mode !== 'open' ? ' · до ' + esc(fmtDate(st.lock_at)) : '');
    return '<section class="panel slot-panel' + (st.kind === 'playoffs' ? ' playoff-summary' : '') + '">' +
      '<div class="row2 draft-toolbar"><h2>Мой прогноз</h2>' + badge(label, kind) + '</div>' +
      '<div class="panel-meta"><span class="muted">' + meta + '</span>' +
      (d.undo?.length ? '<button type="button" class="link-btn" data-action="undo">' + icon('undo') + '<span>Отменить</span></button>' : '') + '</div>' +
      '<div class="progress-track" role="progressbar" aria-label="Заполнено прогнозов" aria-valuemin="0" aria-valuemax="' + total + '" aria-valuenow="' + n + '"><i style="width:' + (n / total * 100) + '%"></i></div>' +
      inner + editorFooter(st, d.picks) + '</section>';
  }
  function slotGroups(st, picks) {
    return CATS.map((c) => {
      const list = picks[c.key] || [];
      return '<div class="slot-group' + (c.need > 4 ? ' c6' : '') + '"><b>' + esc(c.title) + '<small>' + list.length + '/' + c.need + '</small></b><div class="slots">' +
        Array.from({ length: c.need }, (_, i) => list[i]
          ? '<button type="button" class="slot filled" data-action="remove-pick" data-team="' + esc(list[i]) + '" aria-label="' + esc('Убрать ' + list[i] + ' из «' + c.label + '»') + '">' +
            logo(teamOf(st, list[i]), 'xs') + '<span>' + esc(list[i]) + '</span><span class="x" aria-hidden="true">' + icon('x') + '</span></button>'
          : '<button type="button" class="slot' + (S.cat === c.key ? ' active' : '') + '" data-cat-slot="' + c.key + '" aria-label="' + esc('Выбрать команду: ' + c.title) + '">' +
            icon('plus') + '<span>команда</span></button>').join('') + '</div></div>';
    }).join('');
  }
  // Server version and local draft differ: the user chooses explicitly, saving waits.
  function conflictView(st, d) {
    const block = (p) => st.kind === 'playoffs' ? playoffChips(st, p, null) : swissPickChips(st, p, null);
    return banner('', 'alert', 'Прогноз изменился на другом устройстве', 'Сохранённая версия или состав стадии изменились. Выберите, какую версию оставить. До выбора сохранение недоступно.') +
      '<section class="panel">' + secTitle('Сохранено') + (st.picks ? block(st.picks) : '<p class="muted">Сохранённого прогноза нет.</p>') + '</section>' +
      '<section class="panel">' + secTitle('Ваш черновик · не сохранён') + block(d.picks) + '</section>' +
      actionGroup(button('discard', 'Взять сохранённый', { kind: 'secondary' }) + (safeDraft(st, d.picks) ? button('rebase', 'Оставить черновик') : ''), 'strict', 'page-actions');
  }
  const closedDraftNote = () => banner('neutral', 'lock', 'Черновик сохранён только на устройстве', 'Приём закрыт, поэтому отправить его нельзя.');

  function renderSwiss(st) {
    const threshold = S.data.threshold || 5;
    let html = statusCard(st) + segControl();
    if (st.status === 'upcoming') {
      html += '<section class="panel"><div class="row2"><h2>Приём ещё не открыт</h2>' + icon('lock') + '</div>' +
        '<p class="muted">' + esc(st.note || 'Приём откроется, когда подтвердится состав из 16 команд.') + '</p></section>';
      if (st.picks) html += '<section class="panel">' + secTitle('Мой прогноз') + swissPickChips(st, st.picks, st.eval) + '</section>';
      return html + upcomingTeams(st) + matchesList(st, 'Ближайшие матчи');
    }
    if (!stageEditable(st)) return html + (draft(st).dirty ? closedDraftNote() : '') + swissResults(st);
    const d = draft(st), picks = d.picks;
    if (d.conflict) return html + conflictView(st, d);
    html += editorPanel(st, d, slotGroups(st, picks));
    html += '<div class="seg cats" role="group" aria-label="Категория прогноза">' + CATS.map((c) => {
      const n = picks[c.key].length, on = S.cat === c.key;
      return '<button type="button" class="cat ' + c.cls + (on ? ' active' : '') + (n === c.need ? ' full' : '') + '" data-cat="' + c.key + '" aria-pressed="' + on + '">' +
        esc(c.label) + '<small>' + n + '/' + c.need + '</small></button>';
    }).join('') + '</div>';
    const c = CAT[S.cat], left = c.need - picks[c.key].length;
    html += '<p class="hint">' + (left > 0 ? 'Выберите ещё ' + left + ' ' + plural(left, 'команду', 'команды', 'команд') + ', которые ' + esc(c.hint) :
      'Категория «' + esc(c.label) + '» заполнена. Нажмите на выбранную команду, чтобы убрать её.') + '</p>';
    html += '<div class="grid tg">' + st.teams.map((t) => swissCard(st, t, picks)).join('') + '</div>';
    const extra = extraSwissTeams(st, picks);
    if (extra.length) {
      html += '<h2 class="dh">Прогнозы из Steam</h2><div class="grid tg">' + extra.map((name) => swissCard(st, { name }, picks)).join('') + '</div>' +
        '<p class="note">Эти команды сохранены в игре. Чтобы отправить новый прогноз, выберите команды текущего состава стадии.</p>';
    }
    html += '<p class="note">Для зачёта нужно ' + esc(threshold) + ' ' + plural(threshold, 'верный', 'верных', 'верных') + ' из 10.</p>';
    return html + matchesList(st, 'Ближайшие матчи');
  }

  function checkpoint(st) {
    const d=draft(st); (d.undo ||= []).push(clone(d.picks)); if(d.undo.length>20)d.undo.shift();
  }
  function swissCard(st, team, picks) {
    const k = catOf(picks, team.name), c = k ? CAT[k] : null;
    const cls = 'card tile' + (c ? (k === S.cat ? ' on' : ' dim') + ' picked ' + c.cls : '') + (S.pop === team.name ? ' pop' : '');
    const label = c ? 'Убрать ' + team.name + ' из «' + c.label + '»' : 'Добавить ' + team.name + ' в «' + CAT[S.cat].label + '»';
    return '<button type="button" class="' + cls + '" data-team="' + esc(team.name) + '" aria-pressed="' + !!c + '" aria-label="' + esc(label) + '">' +
      logo(team, 'lg') + '<span class="n">' + esc(team.name) + '</span>' + (c ? '<span class="tag">' + esc(c.label) + '</span>' : '') + '</button>';
  }
  const shareReady = (st) => !!(st.picks && st.share_allowed && inTelegram && !S.readError);

  // Swiss score: big number, marks as pills, progress to the pass and its state.
  function swissScorePanel(ev, title, mine) {
    const threshold = ev.threshold || S.data.threshold || 5;
    const progress = ev.pass_progress ?? Math.min(ev.correct, threshold);
    const remaining = ev.pass_remaining ?? Math.max(0, threshold - ev.correct);
    const state = ev.passed ? 'Зачёт получен' : ev.failed ? 'Зачёт не получен' :
      'До зачёта: ещё ' + remaining + ' ' + plural(remaining, 'верный', 'верных', 'верных') + ' (нужно ' + threshold + ' из 10)';
    return '<section class="panel' + (mine ? ' swiss-progress' : '') + (ev.passed ? ' passed' : '') + '"><div class="score-head"><div><span class="muted">' + esc(title) + '</span>' +
      '<strong class="score-k' + (mine ? ' correct-total' : '') + '">' + esc(ev.correct) + '<small>/10</small></strong></div><div class="pills">' +
      pill(esc(ev.correct) + ' верно', 'ok') + pill(esc(ev.wrong) + ' мимо', 'bad') + pill(esc(ev.pending) + ' ' + plural(ev.pending, 'ждёт', 'ждут', 'ждут')) + '</div></div>' +
      '<div class="progress-track' + (ev.passed ? ' ok' : '') + '" role="img" aria-label="Прогресс до зачёта: ' + progress + '/' + threshold + '"><i style="width:' + (progress / threshold * 100) + '%"></i></div>' +
      '<p class="muted">' + state + '</p></section>';
  }
  function swissResults(st) {
    let html = '';
    // Release v1.0 (BUG-63): the score and «Мой прогноз» show the version that counts; a late
    // version follows in its own panel. The card publishes the version whose panel has the button.
    const { picks, eval: ev } = counted(st);
    const share = shareReady(st) ? actionGroup(button('share-preview', 'Поделиться прогнозом', { kind: 'secondary', icon: 'share' })) : '';
    if (picks) {
      if (ev) html += swissScorePanel(ev, 'Мой счёт на стадии', true);
      html += '<section class="panel">' + secTitle('Мой прогноз') + swissPickChips(st, picks, ev) + share + '</section>';
    } else if (!st.picks) {
      html += '<p class="empty">Вы не сделали прогноз на эту стадию</p>';
    }
    if (st.late_pick && st.picks) html += '<section class="panel">' + secTitle(LATE_TITLE) + swissPickChips(st, st.picks, st.eval) + (picks ? '' : share) + '</section>';
    const teams = [...st.teams].sort((a, b) => (b.w - a.w) || (a.l - b.l) || a.name.localeCompare(b.name));
    const rounds = Math.max(0, ...st.teams.map((t) => (Number(t.w) || 0) + (Number(t.l) || 0)));
    html += '<section class="panel">' + secTitle('Таблица стадии' + (rounds ? ' · после ' + rounds + ' ' + plural(rounds, 'раунда', 'раундов', 'раундов') : '')) +
      '<div class="result-grid">' + teams.map((t, i) => resultCard(st, t, i + 1)).join('') + '</div></section>';
    return html + matchesList(st, 'Ближайшие матчи');
  }

  function resultCard(st, team, rank) {
    const { picks, eval: ev } = counted(st);
    const k = picks ? catOf(picks, team.name) : null;
    const status = k ? (ev?.items?.[team.name] || 'pending') : '';
    const state = team.state === 'advanced' ? 'Прошла' : team.state === 'eliminated' ? 'Вылетела' : 'В игре';
    return '<article class="result-card ' + esc(team.state || '') + '"><span class="rk">' + esc(rank) + '</span>' + logo(team, 'sm') +
      '<div class="tinfo"><span class="tname">' + esc(team.name) + '</span><span class="tstate ' + esc(team.state || '') + '">' + state + '</span></div>' +
      '<div class="tright"><span class="sr-only">Счёт </span><span class="team-record">' + esc(team.w) + '–' + esc(team.l) + '</span>' +
      (k ? '<span class="tcat"><span class="badge cat team-category">' + esc(CAT[k].label) + '</span>' + mark(status) + '</span>' : '') + '</div></article>';
  }

  function matchesList(st, title) {
    const list = (st.upcoming || []).filter((m) => m.t1 && m.t2);
    if (!list.length) return '';
    return '<h2 class="dh">' + esc(title) + '</h2><div class="mlist">' + list.map((m) => {
      const live = !stageHealth(st).stale && !stageHealth(st).partial && !S.readError && (m.confirmed_live === true || (m.confirmed_live === undefined && m.live === true && (m.time == null || m.time <= nowSec() + 600)));
      const when = live ? '<span class="live-badge">LIVE</span>' : (m.time ? esc(fmtDate(m.time)) : 'vs');
      return '<div class="mline"><div class="tm r"><span class="tm-name">' + esc(m.t1) + '</span>' + logo(teamOf(st, m.t1), 'xs') + '</div>' +
        '<div class="vs">' + when + '</div><div class="tm">' + logo(teamOf(st, m.t2), 'xs') + '<span class="tm-name">' + esc(m.t2) + '</span></div></div>';
    }).join('') + '</div>';
  }

  function upcomingTeams(st) {
    if (!st.teams.length) return '';
    const size = st.kind === 'playoffs' ? 8 : 16, missing = Math.max(0, size - st.teams.length);
    return '<section class="panel">' + secTitle('Уже известны · ' + st.teams.length + ' из ' + size) + '<div class="tg">' +
      st.teams.map((t) => '<div class="tile static">' + logo(t, 'lg') + '<span class="n">' + esc(t.name) + '</span></div>').join('') +
      Array.from({ length: missing }, () => '<div class="tile tbd" aria-hidden="true"><span class="logo lg q"><span class="ini">?</span></span><span class="n">Уточняется</span></div>').join('') +
      '</div></section>';
  }

  function reviewNote(st) {
    const s = S.data.steam || {};
    const steam = s.linked ? (s.autosync ? ' С автосинхронизацией прогноз встанет в очередь Steam.' : ' Автосинхронизация Steam выключена: отправить прогноз в игру можно в профиле.') : '';
    return '<section class="panel"><p class="muted">' + (st.lock_at && !st.intake?.late && st.intake?.mode !== 'open' ? 'Менять можно до ' + esc(fmtDate(st.lock_at)) + ' (' + esc(zoneNote(st.lock_at)) + '). ' : '') +
      'Сохранение в боте и отправка в Steam — разные шаги.' + steam + '</p></section>';
  }
  function renderReview(st) {
    const picks = draft(st).picks;
    let html = pageHead('Проверка прогноза', esc(st.title) + ' · ' + esc(S.data.major?.name || '') + ' · черновик, ' + pickCount(st, picks) + ' из ' + pickTotal(st), { action: 'edit', label: 'Редактор' });
    for (const c of CATS) {
      html += '<section class="panel">' + secTitle(c.title + ' · ' + picks[c.key].length) +
        picks[c.key].map((name) => listRow({ lead: logo(teamOf(st, name), 'md'), title: esc(name), value: badge(c.label, 'cat') })).join('') + '</section>';
    }
    return html + reviewNote(st);
  }

  // ------------------------------------------------------------- playoffs
  // archived (v1.4.0): a frozen stage of a past Major — no status card, no drafts, read-only.
  function renderPlayoffs(st, archived = false) {
    let html = archived ? '' : statusCard(st) + segControl();
    const bracket = st.bracket || [];
    if (st.status === 'upcoming' || bracket.length !== 4) {
      return html + '<section class="panel"><div class="row2"><h2>Сетка ещё не известна</h2>' + icon('lock') + '</div>' +
        '<p class="muted">' + esc(archived ? 'Пары четвертьфиналов не успели определиться до перехода на следующий мажор.' : st.note || 'Приём откроется, когда станут известны пары четвертьфиналов.') + '</p></section>' + upcomingTeams(st);
    }
    const open = !archived && stageEditable(st);
    const d = open ? draft(st) : null;
    if (open && d.conflict) return html + conflictView(st, d);
    if (!open && !archived && draft(st).dirty) html += closedDraftNote();
    // Release v1.0 (BUG-63): a closed stage shows the version that counts (counted(); an archived
    // stage has no late_pick, so it is its own forecast); a late version follows below.
    const shown = open ? null : counted(st);
    const picks = open ? d.picks : shown.picks;
    const ev = open ? null : shown.eval;
    const R = st.results || { qf: [], sf: [null, null], final: null, sf_pairs: [[null, null], [null, null]] };
    const P = picks || emptyPicks(st);
    if (!open) {
      if (picks && ev) {
        const s = ev.score, ch = ev.challenges, wrong = (a) => (a || []).filter((x) => x === 'wrong').length;
        const chal = [['1/4 финала', s.qf, 4, ch.qf, wrong(ev.qf) > 2], ['1/2 финала', s.sf, 2, ch.sf, wrong(ev.sf) > 1], ['Чемпион', s.final, 1, ch.final, ev.final === 'wrong']];
        html += '<section class="panel playoff-score"><div class="score-head"><div><span class="muted">Мой счёт в плей-офф</span>' +
          '<strong class="score-k">' + esc(s.total) + '<small>/7</small></strong></div>' + pill('Зачётов: ' + esc(ev.challenges_done) + ' из 3', ev.challenges_done ? 'ok' : '') + '</div>' +
          '<div class="chal">' + chal.map(([t, got, of, ok, lost]) => '<div class="' + (ok ? 'ok' : lost ? 'bad' : '') + '">' + t + '<b>' + esc(got) + '/' + of + '</b>' +
            mark(ok ? 'correct' : lost ? 'wrong' : 'pending') + '</div>').join('') + '</div></section>';
      } else if (!st.picks) {
        html += '<p class="empty">Вы не сделали прогноз на плей-офф</p>';
      }
      if (R.final) html += '<div class="champ won">' + icon('cup') + '<b>' + esc(R.final) + '</b><p class="muted">Чемпион мажора' +
        (P.final ? ' · ваш прогноз: ' + esc(P.final) + ' ' + markWord(ev ? ev.final : 'pending') : '') + '</p></div>';
    } else {
      html += editorPanel(st, d) + '<p class="hint">Нажмите на команду, которая выиграет матч. Выбрано ' + pickCount(st, P) + ' из 7.</p>';
    }
    html += '<h2 class="dh">Четвертьфиналы</h2>';
    bracket.forEach((pair, i) => {
      html += matchCard({ title: 'Четвертьфинал ' + (i + 1), teams: pair, slot: 'qf', idx: i, open, st, pick: P.qf[i], winner: R.qf[i] || null, mark: ev ? ev.qf[i] : null, placeholders: ['', ''] });
    });
    html += '<h2 class="dh">Полуфиналы</h2>';
    for (let i = 0; i < 2; i++) {
      const teams = open ? [P.qf[2 * i], P.qf[2 * i + 1]] : (R.sf_pairs && R.sf_pairs[i]) || [null, null];
      html += matchCard({ title: 'Полуфинал ' + (i + 1), teams, slot: 'sf', idx: i, open, st, pick: P.sf[i], winner: (R.sf && R.sf[i]) || null, mark: ev ? ev.sf[i] : null,
        placeholders: ['Победитель ЧФ ' + (2 * i + 1), 'Победитель ЧФ ' + (2 * i + 2)] });
    }
    html += '<h2 class="dh">Финал</h2>';
    const finalTeams = open ? [P.sf[0], P.sf[1]] : [R.sf ? R.sf[0] : null, R.sf ? R.sf[1] : null];
    html += matchCard({ title: 'Гранд-финал', teams: finalTeams, slot: 'final', idx: 0, open, st, pick: P.final, winner: R.final || null, mark: ev ? ev.final : null,
      placeholders: ['Победитель ПФ 1', 'Победитель ПФ 2'] });
    if (open) {
      html += P.final ? '<div class="champ won">' + icon('cup') + '<b>' + esc(P.final) + '</b><p class="muted">Ваш чемпион</p></div>'
        : '<div class="champ">' + icon('cup') + '<p class="muted">Выберите победителя финала</p></div>';
    } else if (!R.final) {
      html += '<div class="champ">' + icon('cup') + '<p class="muted">Чемпион ещё не определён' + (P.final ? ' · ваш прогноз: ' + esc(P.final) : '') + '</p></div>';
    }
    if (!open && !archived && st.late_pick && st.picks) html += '<section class="panel">' + secTitle(LATE_TITLE) + playoffChips(st, st.picks, st.eval) + '</section>';
    return html;
  }

  function renderPlayoffReview(st) {
    const p = draft(st).picks;
    const rows = (title, items) => '<section class="panel">' + secTitle(title + ' · ' + items.filter(Boolean).length) +
      items.filter(Boolean).map((n) => listRow({ lead: logo(teamOf(st, n), 'md'), title: esc(n) })).join('') + '</section>';
    return pageHead('Проверка прогноза', esc(st.title) + ' · ' + esc(S.data.major?.name || '') + ' · черновик, ' + pickCount(st, p) + ' из 7', { action: 'edit', label: 'Редактор' }) +
      rows('Четвертьфиналы', p.qf) + rows('Полуфиналы', p.sf) + rows('Чемпион', [p.final]) + reviewNote(st);
  }

  function matchCard(o) {
    const rows = o.teams.map((name, j) => {
      if (!name) {
        return '<div class="pr mrow tbd"><span class="logo sm q"><span class="ini" aria-hidden="true">?</span></span><span class="name">' + esc(o.placeholders[j] || 'Уточняется') + '</span></div>';
      }
      const isPick = o.pick === name, isWin = o.winner === name, isLost = !!o.winner && !isWin;
      if (o.open) {
        return '<button type="button" class="pr mrow' + (isPick ? ' picked' : '') + '" data-slot="' + o.slot + '" data-idx="' + o.idx + '" data-team="' + esc(name) + '" aria-pressed="' + isPick + '">' +
          logo(teamOf(o.st, name), 'sm') + '<span class="name">' + esc(name) + '</span><span class="ck" aria-hidden="true">' + (isPick ? icon('check') : '') + '</span></button>';
      }
      // 1.5.4 patch (Xel: «достаточно одной галочки»): the winner's check only where «ваш пик ✓» is not already
      // on the row; there the word stays for screen readers. A pick without its ✓ (no evaluation in the data)
      // does not hide the winner.
      return '<div class="pr mrow' + (isWin ? ' win' : '') + (isLost ? ' lost' : '') + (isPick ? ' mine-row' : '') + '">' + logo(teamOf(o.st, name), 'sm') + '<span class="name">' + esc(name) + '</span>' +
        (isWin ? (isPick && o.mark === 'correct' ? '<span class="sr-only">Победитель</span>'
          : '<svg class="wm" viewBox="0 0 24 24" role="img" aria-label="Победитель" focusable="false">' + ICONS.check + '</svg>') : '') +
        '<span class="tagx">' + (isPick ? '<span class="mine">ваш пик' + mark(o.mark || 'pending') + '</span>' : '') + '</span></div>';
    }).join('');
    const extra = !o.open && o.pick && !o.teams.includes(o.pick) ? '<p class="pnote">Ваш пик: ' + esc(o.pick) + ' ' + markWord(o.mark || 'pending') + '</p>' : '';
    return '<div class="pm match"><div class="pmh">' + esc(o.title) + '</div>' + rows + extra + '</div>';
  }

  // ---------------------------------------------------------------- group
  // v1.3.2 «Пики друзей»: one view for bot groups and card-connected groups.
  // The server applies the visibility rule (your own forecast always; others'
  // after the stage starts, or before it when SHOW_PICKS_BEFORE_LOCK is on;
  // scores-only members never expose picks). The client only arranges rows:
  // results — places, score and marks; open — saved forecasts, no places;
  // hidden — who has saved, own forecast only; tournament — points and stages.
  const membersText = (n) => esc(n) + ' ' + plural(n, 'участник', 'участника', 'участников') + ' Pick’em';
  const byName = (a, b) => String(a.name).localeCompare(String(b.name), 'ru') || (a.me ? 1 : 0) - (b.me ? 1 : 0);
  function groupSource(from) { return from === 'main' ? S.data?.group : S.groupDetail; }
  function friendsMode(st, rows, g) {
    if (['live', 'finished'].includes(st.status) || rows.some((r) => r.eval)) return 'results';
    return g.picks_before_lock === false ? 'hidden' : 'open';
  }
  // Same team in the same category (Swiss) or the same round (playoffs).
  function samePicks(st, a, b) {
    if (!a || !b) return null;
    const both = (x, y) => (x || []).filter((t) => t && (y || []).includes(t)).length;
    if (st.kind === 'playoffs') return both(a.qf, b.qf) + both(a.sf, b.sf) + (a.final && a.final === b.final ? 1 : 0);
    return CATS.reduce((n, c) => n + both(a[c.key], b[c.key]), 0);
  }
  // Team token: logo, a ring and a check/cross badge; the word is in the label, not only the colour.
  function friendToken(st, name, status) {
    const ring = status === 'correct' ? ' ok' : status === 'wrong' ? ' bad' : '';
    const label = esc(name + (MARKS[status] ? ', ' + MARKS[status][2].toLowerCase() : ''));
    return '<span class="ftk' + ring + '" role="img" aria-label="' + label + '" title="' + label + '">' + logo(teamOf(st, name), 'sm') +
      (ring ? '<i aria-hidden="true">' + icon(status === 'correct' ? 'check' : 'x') + '</i>' : '') + '</span>';
  }
  function friendLines(st, picks, ev) {
    const rounds = st.kind === 'playoffs'
      ? [['1/4 финала', picks.qf || [], ev?.qf], ['1/2 финала', picks.sf || [], ev?.sf], ['Чемпион', [picks.final], ev ? [ev.final] : null]]
      : CATS.map((c) => [c.label, picks[c.key] || [], null]);
    return rounds.map(([label, names, marks]) => '<div class="fln"><span class="flb">' + esc(label) + '</span><span class="fts">' +
      names.map((n, i) => n ? friendToken(st, n, st.kind === 'playoffs' ? (marks?.[i] || '') : (ev?.items?.[n] || '')) : '').join('') + '</span></div>').join('');
  }
  function friendHead(o) {
    const tag = o.action ? 'button' : 'div', ranked = o.place !== undefined;
    return '<' + tag + ' class="fph' + (ranked ? '' : ' nr') + '"' + (o.action ? ' type="button" data-action="' + o.action + '"' + (o.attrs || '') : '') + '>' +
      (ranked ? '<span class="pl">' + esc(o.place ?? '—') + '</span>' : '') +
      '<span class="av" aria-hidden="true">' + esc(personInitials(o.name)) + '</span>' +
      '<span class="nm">' + (o.medal ? '<span class="md-nm">' + esc(o.name) + mdRow(o.medal) + '</span>' : esc(o.name)) + (o.me ? '<span class="me-t">это вы</span>' : '') + (o.sub ? '<small>' + o.sub + '</small>' : '') + '</span>' +
      '<span class="pt">' + (o.right || '') + '</span>' + (o.action ? icon('chev') : '<span aria-hidden="true"></span>') + '</' + tag + '>';
  }
  const friendRow = (r, o) => '<div class="fpl' + (r.me ? ' me' : '') + '">' + friendHead({ name: r.name, me: r.me, medal: r.medal, ...o }) + (o.lines || '') + '</div>';
  // Own row opens «Пики» on that stage; a visible forecast opens the player's card.
  function rowAction(st, r, from) {
    if (r.me) return { action: 'group-mine', attrs: ' data-stage-key="' + esc(st.key) + '"' };
    if (!r.picks) return {};
    return { action: 'group-player', attrs: ' data-player="' + esc(r.key) + '" data-stage-key="' + esc(st.key) + '" data-from="' + from + '"' };
  }
  function friendScore(st, ev) {
    if (!ev) return '';
    if (st.kind === 'playoffs') return esc(ev.correct) + '<small>/7</small><em class="' + (ev.challenges_done ? 'ok' : '') + '">зачёты ' + esc(ev.challenges_done || 0) + '/3</em>';
    return esc(ev.correct) + '<small>/10</small><em class="' + (ev.passed ? 'ok' : ev.failed ? 'bad' : '') + '">' +
      (ev.passed ? 'зачёт' : ev.failed ? 'без зачёта' : 'ждут ' + esc(ev.pending)) + '</em>';
  }
  function friendsList(st, g, from) {
    const rows = (g.stages && g.stages[st.key]) || [], mine = rows.find((r) => r.me), total = st.kind === 'playoffs' ? 7 : 10;
    const mode = friendsMode(st, rows, g), lock = st.lock_at ? fmtDate(st.lock_at) : '';
    const saved = (r, cap) => (cap ? 'Прогноз сохранён' : 'сохранён') + (r.saved_at ? ' ' + esc(fmtDate(r.saved_at)) : '');
    const who = g.inline_context ? 'Только игроки, которые подключились к рейтингу.' : 'Участники беседы, которые делали прогнозы в Pick’em.';
    const note = (text) => '<p class="muted fnote">' + text + '</p>';
    const keep = ' Видны сохранённые прогнозы, черновики остаются на телефоне игрока.';
    if (!rows.length) return '<section class="panel flist"><p class="empty">' + (g.inline_context ? 'Пока никто не подключился.' : 'Из беседы пока никто не сделал прогноз.') + '</p></section>';
    if (mode === 'results') {
      const body = rows.map((r) => {
        if (!r.saved) return friendRow(r, { place: null, sub: 'Нет прогноза на ' + esc(st.title) });
        const same = !r.me && r.picks && mine?.picks ? samePicks(st, r.picks, mine.picks) : null;
        const sub = r.me ? 'ваш прогноз' : r.private ? 'делится только счётом' :
          st.kind === 'playoffs' && r.eval ? 'ждут ' + esc(r.eval.pending) + ' · мимо ' + esc(r.eval.wrong) :
          same !== null ? 'совпадает ' + same + ' из ' + total : saved(r);
        return friendRow(r, { place: r.rank, sub, right: friendScore(st, r.eval), ...rowAction(st, r, from), lines: r.picks ? friendLines(st, r.picks, r.eval) : '' });
      }).join('');
      return '<section class="panel flist">' + body + note(who + keep + (st.kind === 'playoffs' ? ' Зачёты плей-офф: 2 из 4 четвертьфиналов, 1 из 2 полуфиналов и чемпион.' : '')) + '</section>';
    }
    if (mode === 'open') {
      const list = rows.filter((r) => r.saved).sort((a, b) => (b.me ? 1 : 0) - (a.me ? 1 : 0) || byName(a, b)), none = rows.filter((r) => !r.saved);
      const body = list.map((r) => friendRow(r, {
        sub: r.private ? saved(r, true) + ' · делится только счётом' : saved(r), ...rowAction(st, r, from),
        right: r.picks ? '' : '<span class="flk" role="img" aria-label="Пики скрыты">' + icon('lock') + '</span>',
        lines: r.picks ? friendLines(st, r.picks, null) : '' })).join('') +
        (none.length ? '<div class="fpl fnone"><span class="muted">Ещё нет прогноза: ' + none.sort(byName).map((r) => esc(r.name) + (r.me ? ' (вы)' : '')).join(', ') + '</span></div>' : '');
      const when = st.status === 'upcoming' ? 'Приём ещё не открыт. Здесь сохранённые прогнозы, они ещё могут измениться.' :
        (lock ? 'До ' + esc(lock) : 'Пока приём открыт,') + ' прогнозы можно менять, здесь последняя сохранённая версия.';
      return '<section class="panel flist">' + body + note(when + ' Пики видны до дедлайна, потому что так настроено в боте.') + '</section>';
    }
    const until = lock ? 'до ' + esc(lock) : 'до старта стадии';
    const me = mine ? friendRow(mine, { sub: mine.saved ? 'видно только вам ' + until : 'Ещё нет прогноза', ...rowAction(st, mine, from),
      lines: mine.picks ? friendLines(st, mine.picks, null) : '' }) : '';
    const others = rows.filter((r) => !r.me).sort((a, b) => (a.saved ? 0 : 1) - (b.saved ? 0 : 1) || byName(a, b)).map((r) => friendRow(r, {
      sub: r.saved ? saved(r, true) : 'Ещё нет прогноза',
      right: r.saved ? '<span class="flk" role="img" aria-label="' + esc('Скрыт ' + (lock ? 'до ' + lock : 'до старта стадии')) + '">' + icon('lock') + '</span>' : '' })).join('');
    return banner('info', 'lock', 'Пики друзей откроются ' + (lock || 'после старта стадии'),
      'Когда закроется приём, все увидят прогнозы друг друга. До этого видно только, кто уже сохранил свой.') +
      '<section class="panel flist">' + me + others + note(who + keep) + '</section>';
  }
  function tournamentList(g) {
    const board = g.leaderboard || [], total = g.pass_total ?? summary().passTotal, list = stages();
    if (!board.length) return '<section class="panel flist"><p class="empty">' + (g.inline_context ? 'Пока никто не подключился.' : 'Из беседы пока никто не сделал прогноз.') + '</p></section>';
    const cell = (r, s) => {
      const c = r.stages?.[s.key], row = (g.stages?.[s.key] || []).find((x) => x.key === r.key);
      const cls = s.key === S.data.current && s.status === 'live' ? 'cur' : !c ? '' : s.kind === 'playoffs' ? (c.challenges_done ? 'ok' : '') : c.passed ? 'ok' : c.failed ? 'bad' : '';
      const value = c ? esc(c.correct) + '/' + esc(c.total) : '—', inner = esc(s.title) + '<b>' + value + '</b>';
      if (!row?.picks) return '<span class="' + cls + '">' + inner + '</span>';
      return '<button type="button" class="' + cls + '" data-action="' + (row.me ? 'group-mine' : 'group-player') + '" data-player="' + esc(r.key) + '" data-stage-key="' + esc(s.key) +
        '" data-from="group-detail" aria-label="' + esc(r.name + ': ' + s.title + ', ' + (c ? c.correct + ' из ' + c.total : 'результатов пока нет')) + '">' + inner + '</button>';
    };
    const body = board.map((r) => r.points == null
      ? friendRow(r, { place: null, sub: 'Нет прогнозов', right: '—' })
      : friendRow(r, { place: r.rank ?? '—', sub: 'зачётов ' + esc(r.passes ?? 0) + ' из ' + esc(total),
          right: esc(r.points) + '<em>' + plural(r.points, 'очко', 'очка', 'очков') + '</em>',
          lines: '<div class="fst" style="--fst-cols:' + list.length + '">' + list.map((s) => cell(r, s)).join('') + '</div>' })).join('');
    return '<section class="panel flist">' + body + '<p class="muted fnote">Очки — все верные пики за турнир. Зачёт — ' + esc(S.data.threshold || 5) +
      ' из 10 на стадии Swiss и испытания плей-офф, всего ' + esc(total) + '. Нажмите на стадию у игрока, чтобы открыть его прогноз.</p></section>';
  }
  // «Пики» in group mode (bot group launch): the same list as the group rating.
  function renderGroup(st, g = S.data.group) {
    return friendsList(st, g, 'main') + '<section class="panel">' +
      listRow({ action: 'group-open', attrs: 'data-chat="' + esc(g.chat_id) + '" data-origin="main" data-scope="tournament"', lead: lead('chart'), title: 'Рейтинг беседы', sub: 'Очки и зачёты за весь турнир' }) + '</section>';
  }
  function groupTabs(st) {
    const tour = S.groupScope === 'tournament';
    return '<div class="stabs group-tabs" role="group" aria-label="Период рейтинга">' +
      '<button type="button" class="tab' + (tour ? ' active' : '') + '" data-action="group-scope" data-scope="tournament" aria-pressed="' + tour + '"><span>Турнир</span></button>' +
      stages().map((s) => {
        const on = !tour && s.key === st.key;
        return '<button type="button" class="tab' + (on ? ' active' : '') + '" data-action="group-stage" data-stage-key="' + esc(s.key) + '" aria-pressed="' + on + '">' +
          '<span class="dot ' + esc(s.status) + '" aria-hidden="true"></span><span>' + esc(s.title) + '</span></button>';
      }).join('') + '</div>';
  }
  function groupBody(st, g) {
    if (S.groupScope === 'tournament') return (S.readError ? '<p class="note">Данные уточняются: показана сохранённая копия.</p>' : '') + tournamentList(g);
    return '<div class="pills">' + officialPill(st) + intakePill(st) + dataPill(st) + '</div>' + friendsList(st, g, 'group-detail');
  }

  function renderGroupList() {
    const list = S.groupList, enabled = !!S.data.group_connect?.enabled;
    let html = pageHead('Мои беседы', 'Сравнивайте прогнозы с друзьями', { action: 'profile', label: 'Профиль' });
    if (S.groupError) html += banner('bad', 'alert', 'Не удалось загрузить беседы', esc(S.groupError), actionGroup(button('my-groups', 'Повторить', { kind: 'secondary', icon: 'refresh' })));
    else if (list === null) html += '<p class="empty" role="status">Загружаем беседы…</p>';
    else if (!list.length) html += '<p class="empty">Нет подключённых бесед.</p>';
    else html += list.map((g) => {
      const out = g.inline_context && !g.consent;
      return '<section class="panel group-item"><div class="row2"><h2>' + esc(g.title) + '</h2><span class="pill group-tag' + (out ? '' : ' ok') + '"><span>' + (out ? 'Не участвуете' : 'Подключена') + '</span></span></div>' +
        (g.members != null ? '<p class="muted">' + membersText(g.members) + '</p>' : '') +
        listRow({ action: 'group-open', attrs: 'data-chat="' + esc(g.chat_id) + '"', lead: lead('chart'), title: 'Открыть рейтинг' }) + '</section>';
    }).join('');
    return html + '<section class="panel">' + actionGroup(button('group-pick', 'Подключить беседу', { icon: 'plus', disabled: !enabled })) +
      '<p class="muted" style="margin-top:8px">' + (enabled ? 'Откроется выбор беседы в Telegram. Бот ничего не отправит сам.' :
        'Подключение недоступно: владелец бота не настроил Inline Mode или прямую ссылку Mini App.') + '</p>' +
      listRow({ action: 'group-help', lead: lead('info'), title: 'Как это работает' }) + '</section>';
  }
  // v1.3.1: numbered, platform-neutral instructions. The upper inline button
  // opens the personal app (no group context); only the «Подключить беседу»
  // button inside the card posted IN the group carries signed group context.
  function groupHowTo() {
    const bot = S.data?.inline?.username;
    const query = bot ? '@' + bot + ' group_connect' : '@<бот> group_connect';
    return '<ol class="steps howto"><li>Откройте нужную групповую беседу в Telegram.</li>' +
      '<li>Введите в поле сообщения запрос ниже и выберите карточку «Pick’em для беседы». Верхнюю кнопку «Открыть» не нажимайте.</li>' +
      '<li>Нажмите «Подключить беседу» <b>в отправленной карточке</b> внутри этой беседы.</li>' +
      '<li>Проверьте название, отметьте согласие и подтвердите.</li></ol><code class="share-query">' + esc(query) + '</code>';
  }
  function renderGroupHelp() {
    return pageHead('Как подключить беседу', '', { action: 'my-groups', label: 'Мои беседы' }) +
      '<section class="panel">' + groupHowTo() + actionGroup(button('group-copy-query', 'Скопировать запрос', { icon: 'copy' })) + '</section>' +
      '<section class="panel">' + secTitle('Если не получается') +
      '<p class="muted">Карточку можно переслать в другую беседу, но подключится только та беседа, в которой нажата кнопка. Бот ничего не публикует сам.</p>' +
      '<p class="muted">Если на iPhone приложение пишет, что карточка открыта как личный чат, подключите беседу один раз через Telegram Desktop или web.telegram.org. После этого она будет видна в «Мои беседы» на всех устройствах.</p></section>';
  }
  function renderGroupConnect() {
    const j = S.groupJoin, retryPrepare = S.groupErrorRetry === 'prepare';
    let html = pageHead('Подключение беседы', !S.groupError && j ? 'Подтвердите участие' : '', { action: 'my-groups', label: 'Мои беседы' });
    if (S.groupError) {
      html += banner('bad', 'alert', 'Не удалось подтвердить беседу', esc(S.groupError)) +
        (S.groupErrorCode ? '<p class="foot">Код для поддержки: ' + esc(S.groupErrorCode) + '</p>' : '');
      return html + (retryPrepare ? actionGroup(button('group-prepare', 'Проверить снова', { icon: 'refresh' }), 'strict', 'page-actions') :
        '<section class="panel">' + secTitle('Как подключить') + groupHowTo() + actionGroup(button('group-copy-query', 'Скопировать запрос', { icon: 'copy' })) + '</section>');
    }
    if (!j) return html + '<p class="empty" role="status">Проверяем контекст беседы…</p>';
    // v1.3.2: the consent covers scores and saved forecasts; the join request says so ("picks").
    const when = j.picks_before_lock === false ? 'после закрытия приёма на стадию' : 'сразу после сохранения, ещё до дедлайна';
    return html + '<section class="panel"><p class="ok-h">' + icon('check') + '<span>Беседа найдена</span></p>' +
      '<div class="fld"><label for="groupAlias">Название для себя</label><input id="groupAlias" class="inp" maxlength="48" autocomplete="off" value="' + esc(j.alias) + '"></div>' +
      // Release v1.0 (BUG-57): a player already in the rating keeps the forecast visibility they chose.
      '<label class="tgl"><span>Участвовать в рейтинге<small>' + (j.already_connected && j.consent && j.share_picks === false ?
        'Участники беседы видят ваши очки. Показ прогноза выключен, его можно включить в рейтинге беседы' : 'Участники беседы увидят ваши очки и прогнозы') + '</small></span>' +
      '<input type="checkbox" class="switch-input" id="groupConsent"' + (j.consent ? ' checked' : '') + '></label></section>' +
      '<p class="foot">Сохранённые прогнозы видны участникам рейтинга ' + when + '. Черновики не видны никому. Показ прогноза можно выключить в рейтинге беседы, выйти — в любой момент. ' +
      'Inline-контекст не подтверждает текущее членство в Telegram. Бот ничего не публикует в беседу автоматически.</p>' +
      actionGroup(button('group-join', 'Подключить', { disabled: S.groupBusy }) + button('my-groups', 'Отмена', { kind: 'secondary' }), 'strict', 'page-actions');
  }
  function groupBack() {
    return S.groupOrigin === 'ranking' ? { action: 'ranking-back', label: 'Рейтинг' } :
      S.groupOrigin === 'main' ? { action: 'group-back-main', label: 'Пики' } : { action: 'my-groups', label: 'Мои беседы' };
  }
  function renderGroupDetail(st) {
    const g = S.groupDetail;
    const refresh = g ? '<button type="button" class="ib" data-action="group-refresh" aria-label="Обновить рейтинг" title="Обновить рейтинг">' + icon('refresh') + '</button>' : '';
    const sub = g ? 'Рейтинг беседы' + (g.members != null ? ' · ' + membersText(g.members) : '') : esc(S.data.major?.name || '');
    let html = pageHead(g?.title || 'Рейтинг беседы', sub, groupBack(), refresh);
    if (S.groupError) return html + (S.groupRetry ? banner('neutral', 'info', 'Нет связи с сервером', esc(S.groupError), actionGroup(button('group-refresh', 'Повторить', { kind: 'secondary', icon: 'refresh' }) + button('my-groups', 'К списку бесед', { kind: 'secondary' })))
      : banner('bad', 'alert', 'Рейтинг недоступен', esc(S.groupError), actionGroup(button('my-groups', 'К списку бесед', { kind: 'secondary' }))));
    if (!g) return html + '<p class="empty" role="status">Загружаем рейтинг…</p>';
    if (!g.inline_context) return html + groupTabs(st) + groupBody(st, g);
    if (!g.consent) {
      return html + banner('info', 'info', 'Вы не участвуете в рейтинге', 'Чтобы участвовать, отправьте карточку в эту беседу, нажмите в ней «Подключить беседу» и отметьте «Участвовать в рейтинге».') +
        '<section class="panel">' + actionGroup(button('group-pick', 'Отправить карточку в беседу', { icon: 'share' }) + button('group-disconnect', 'Отключить беседу', { kind: 'danger' })) +
        '<p class="muted" style="margin-top:8px">Отключение убирает беседу из вашего списка. Подтверждение спросим отдельно.</p></section>';
    }
    return html + groupTabs(st) + groupBody(st, g) + '<section class="panel">' +
      '<label class="tgl"><span>Показывать мой прогноз<small>' + (g.share_picks ? 'Участники рейтинга видят ваш сохранённый прогноз. Черновики не видны.' :
        'Сейчас участники видят только ваш счёт. Включите, чтобы показывать и пики.') + '</small></span>' +
      '<input type="checkbox" class="switch-input" data-action="group-share-picks"' + (g.share_picks ? ' checked' : '') + (S.groupBusy ? ' disabled' : '') + '></label>' +
      actionGroup(button('group-leave', 'Покинуть рейтинг', { kind: 'secondary' }) + button('group-disconnect', 'Отключить беседу', { kind: 'danger' })) +
      '<p class="muted" style="margin-top:8px">Оба действия спросят подтверждение. Прогнозы не удаляются.</p></section>';
  }
  function friendScorePanel(st, ev) {
    if (st.kind === 'playoffs') {
      const done = ev.challenges_done || 0;
      return '<section class="panel"><div class="score-head"><div><span class="muted">Счёт в плей-офф</span><strong class="score-k">' + esc(ev.correct) + '<small>/7</small></strong></div>' +
        '<div class="pills">' + pill('Зачётов: ' + esc(done) + ' из 3', done ? 'ok' : '') + pill(esc(ev.pending) + ' ' + plural(ev.pending, 'ждёт', 'ждут', 'ждут')) + '</div></div></section>';
    }
    return swissScorePanel(ev, 'Счёт на стадии', false);
  }
  // Furthest round a playoff forecast sends the team to.
  function playoffReach(picks, ev, team) {
    if (picks.final === team) return ['Чемпион', ev ? ev.final : ''];
    let i = (picks.sf || []).indexOf(team);
    if (i >= 0) return ['Финал', ev?.sf?.[i] || ''];
    i = (picks.qf || []).indexOf(team);
    return i >= 0 ? ['Полуфинал', ev?.qf?.[i] || ''] : null;
  }
  function comparePanel(st, row, mine) {
    if (row.me) return '';
    const head = '<section class="panel">' + secTitle('Сравнение с вашим прогнозом');
    if (!mine?.picks) return head + '<p class="muted">У вас нет сохранённого прогноза на эту стадию, сравнивать не с чем.</p></section>';
    const total = st.kind === 'playoffs' ? 7 : 10, same = samePicks(st, row.picks, mine.picks);
    const place = st.kind === 'playoffs' ? playoffReach : (p, ev, t) => { const k = catOf(p, t); return k ? [CAT[k].label, ev?.items?.[t] || ''] : null; };
    const flat = (p) => st.kind === 'playoffs' ? [p.final, ...(p.sf || []), ...(p.qf || [])] : CATS.flatMap((c) => p[c.key] || []);
    const diff = [...new Set([...flat(row.picks), ...flat(mine.picks)])].filter((t) => t && place(row.picks, null, t)?.[0] !== place(mine.picks, null, t)?.[0]);
    const value = (p, ev, t) => { const v = place(p, ev, t); return v ? '<span class="fdv">' + esc(v[0]) + mark(v[1]) + '</span>' : '<span class="fdv no">—</span>'; };
    const table = diff.length ? '<div class="fdiff" role="table" aria-label="Команды, где прогнозы расходятся"><div class="fdr fdh" role="row"><span role="columnheader">Команда</span>' +
      '<span role="columnheader">' + esc(row.name) + '</span><span role="columnheader">Вы</span></div>' +
      diff.map((t) => '<div class="fdr" role="row"><span class="fdt" role="cell">' + logo(teamOf(st, t), 'xs') + '<span>' + esc(t) + '</span></span>' +
        '<span role="cell">' + value(row.picks, row.eval, t) + '</span><span role="cell">' + value(mine.picks, mine.eval, t) + '</span></div>').join('') + '</div>' : '';
    return head + '<p class="muted">' + (same === total ? 'Прогнозы совпадают полностью.' : 'Совпадает ' + same + ' из ' + total + '. Ниже только команды, где вы разошлись.') + '</p>' + table + '</section>';
  }
  // Player card: score, full forecast with team names, differences from yours.
  function renderGroupPlayer() {
    const p = S.groupPlayer || {}, g = groupSource(p.from), st = stages().find((s) => s.key === p.stage);
    const rows = (st && g?.stages?.[st.key]) || [], row = rows.find((r) => r.key === p.key), mine = rows.find((r) => r.me);
    const back = { action: 'group-player-back', label: g?.title || 'Беседа' };
    if (!st || !row?.picks) {
      // v1.4.0: rows keep a stable key, so a missing row means the player left the rating.
      const [title, text] = !g ? ['Прогноз недоступен', S.groupRetry ? 'Прогноз скрыт, пока сервер не подтвердит доступ к нему. ' + NO_LINK : 'Не удалось обновить рейтинг беседы. Вернитесь к беседе и попробуйте ещё раз.'] :
        !row ? ['Игрок больше не в рейтинге беседы', 'Он вышел из рейтинга или из беседы. Таблица беседы уже обновлена.'] :
        row.private ? ['Игрок показывает только счёт', 'Он не разрешил показывать участникам свой прогноз.'] :
        row.hidden ? ['Прогноз откроется после старта стадии', 'До начала стадии прогнозы других участников скрыты.'] :
        !row.saved ? ['Нет прогноза на эту стадию', 'Игрок ещё не сохранил прогноз или удалил его.'] :
        ['Прогноз недоступен', 'Игрок скрыл прогноз или данные беседы обновились.'];
      return pageHead(row?.name || 'Прогноз игрока', st ? esc(st.title) : '', back) + banner('neutral', 'info', title, text) +
        actionGroup(button('group-player-back', 'Назад к беседе', { kind: 'secondary' }), 'strict', 'page-actions');
    }
    let html = pageHead(row.name, esc(st.title) + (row.saved_at ? ' · прогноз сохранён ' + esc(fmtDate(row.saved_at)) : ''), back);
    if (row.eval) html += friendScorePanel(st, row.eval);
    html += '<section class="panel">' + secTitle('Прогноз') + (st.kind === 'playoffs' ? playoffChips(st, row.picks, row.eval) : swissPickChips(st, row.picks, row.eval)) + '</section>';
    return html + comparePanel(st, row, mine);
  }
  function openGroupPlayer(el) {
    if (!stages().some((s) => s.key === el.dataset.stageKey)) return;
    S.groupPlayer = { key: el.dataset.player, stage: el.dataset.stageKey, from: el.dataset.from === 'main' ? 'main' : 'group-detail', scroll: window.scrollY };
    S.view = 'group-player'; haptic('select'); render(); window.scrollTo(0, 0);
  }
  function closeGroupPlayer() {
    const p = S.groupPlayer; S.groupPlayer = null;
    S.view = p?.from === 'main' ? 'main' : 'group-detail';
    if (S.view === 'main') S.mode = S.data.group ? 'group' : 'mine';
    render(); window.scrollTo(0, p?.scroll || 0);
  }
  function openMine(key) {
    if (stages().some((s) => s.key === key)) S.stageKey = key;
    S.groupPlayer = null;
    if (S.view === 'main') { S.mode = 'mine'; render(); window.scrollTo(0, 0); } else navigate('main');
  }
  function backToGroupMode() {
    navigate('main');
    if (S.data?.group) { S.mode = 'group'; render(); }
  }
  async function shareGroupPicks(on) {
    if (S.groupBusy || !S.groupChat || !S.groupDetail?.inline_context) return;
    const gid = S.groupChat, epoch = S.groupEpoch; S.groupBusy = true; render();
    try {
      await api('api/group-context/' + encodeURIComponent(gid) + '/picks', { method: 'POST', body: JSON.stringify({ share: on }) });
      if (epoch === S.groupEpoch && S.groupDetail) { S.groupDetail = { ...S.groupDetail, share_picks: on }; toast(on ? 'Ваш прогноз виден участникам беседы' : 'Участники видят только ваш счёт'); }
    } catch (e) {
      if (epoch === S.groupEpoch) { if (e.status === 401) { authLost(e.code); return; } toast(e.message); }
    } finally {
      S.groupBusy = false;
      if (epoch === S.groupEpoch && S.data) { render(); refreshGroup(); }
    }
  }
  function connectPicker(){
    if(!S.data?.group_connect?.enabled) {toast('Подключение недоступно: Inline Mode или прямая ссылка Mini App не настроены владельцем бота.');return;}
    try {if(tg?.switchInlineQuery && tg.isVersionAtLeast?.('6.7')){tg.switchInlineQuery('group_connect',['groups']);return;}}catch(_){}
    // Unsupported bridge/old client: explicit manual instructions, nothing is sent.
    S.groupEpoch++; S.view='group-help'; render();
  }
  async function copyGroupQuery(){
    const bot=S.data?.inline?.username; if(!/^[A-Za-z0-9_]{1,32}$/.test(bot||''))return;
    try{await navigator.clipboard.writeText('@'+bot+' group_connect');toast('Запрос скопирован');}catch(_){toast('Скопируйте запрос вручную: @'+bot+' group_connect');}
  }
  async function prepareGroup(){
    if(S.groupBusy)return;
    const epoch=++S.groupEpoch;
    S.groupBusy=true;S.groupError='';S.groupErrorCode='';S.groupErrorRetry='';S.groupJoin=null;S.view='group-connect';render();
    try {const r=await api('api/group-context');if(epoch===S.groupEpoch)S.groupJoin={...r,consent:!!r.consent};}
    catch(e){if(epoch===S.groupEpoch){if(e.status===401){authLost(e.code);return;}S.groupError=e.message;S.groupErrorCode=(e.code||'')+(e.chatType?' · тип чата от Telegram: '+e.chatType:'');S.groupErrorRetry=e.retry||'';}}
    finally{S.groupBusy=false;if(epoch===S.groupEpoch&&S.data)render();}
  }
  async function joinGroup(){
    if(S.groupBusy||!S.groupJoin)return;
    const epoch=S.groupEpoch, j=S.groupJoin;S.groupBusy=true;render();
    try {
      // v1.3.2: "picks" confirms that the consent text named forecasts, not only scores.
      await api('api/group-context/join',{method:'POST',body:JSON.stringify({intent:j.intent,alias:j.alias,consent:j.consent,picks:j.consent})});
      if(epoch===S.groupEpoch){S.groupJoin=null; toast('Беседа подключена'); await loadGroups();}
    }catch(e){if(epoch===S.groupEpoch){if(e.status===401){authLost(e.code);return;}S.groupError=e.message;S.groupErrorCode=(e.code||'')+(e.chatType?' · тип чата от Telegram: '+e.chatType:'');S.groupErrorRetry=e.retry||'';S.groupJoin=null;render();}}
    finally{S.groupBusy=false;}
  }
  async function leaveGroup(disconnect){
    if(S.groupBusy||!S.groupChat||!S.groupDetail?.inline_context)return;
    const gid=S.groupChat,epoch=S.groupEpoch;S.groupBusy=true;
    try {await api('api/group-context/'+encodeURIComponent(gid)+'/leave',{method:'POST',body:JSON.stringify({disconnect})});
      if(epoch===S.groupEpoch){toast(disconnect?'Беседа отключена':'Вы покинули рейтинг');await loadGroups();}}
    catch(e){if(epoch===S.groupEpoch)toast(e.message);}
    finally{S.groupBusy=false;}
  }
  // v1.4.0: an open friend card follows the group rating. It is refreshed like the
  // table under it (timer, return to the app, network back), not frozen at opening.
  function groupCardFromDetail(){ return S.view==='group-player' && S.groupPlayer?.from!=='main'; }
  async function refreshGroup(){
    const view=S.view;
    // 1.4.0 fix 6: a rating closed by a network or server error keeps asking and comes back.
    if(S.groupRefreshing || S.groupBusy || (view!=='group-detail' && !groupCardFromDetail()) || !S.groupChat || !(S.groupDetail || S.groupRetry))return;
    const epoch=S.groupEpoch,gid=S.groupChat;S.groupRefreshing=true;
    try {
      const response=await api('api/groups/'+encodeURIComponent(gid));
      if(epoch!==S.groupEpoch||S.view!==view)return;
      const back=!S.groupDetail;S.groupRetry=false;S.groupError='';
      if(back||JSON.stringify(response.group)!==JSON.stringify(S.groupDetail)){S.groupDetail=response.group;render();}
    }catch(e){
      if(epoch!==S.groupEpoch)return;
      if(e.status===401){authLost(e.code);return;}
      S.groupDetail=null;S.groupRetry=transient(e);
      S.groupError=S.groupRetry?'Рейтинг скрыт, пока сервер не подтвердит доступ к нему. '+NO_LINK:'Не удалось подтвердить доступ к рейтингу.';render();
    }finally{S.groupRefreshing=false;}
  }
  async function loadGroups(chat = null) {
    if (!inTelegram) return;
    if (chat && !/^(?:-[0-9]{1,19}|ig_[A-Za-z0-9_-]{24})$/.test(chat)) return;
    const epoch = ++S.groupEpoch;
    S.share=null; S.mode='mine'; S.groupError=''; S.groupDetail=null; S.groupPlayer=null; S.groupRetry=false;
    S.view=chat?'group-detail':'group-list';
    if(!chat) S.groupList=null;
    S.groupChat=chat;
    render();
    try {
      const response=await api(chat?'api/groups/'+encodeURIComponent(chat):'api/groups');
      if(epoch!==S.groupEpoch || !S.data) return;
      if(chat) S.groupDetail=response.group; else {S.groupList=response.groups;S.data.group_count=response.groups.length;}
    } catch(e) {
      if(epoch!==S.groupEpoch) return;
      if(e.status===401) {authLost(e.code);return;}
      S.groupRetry=!!chat&&transient(e);
      S.groupError=S.groupRetry?'Не удалось загрузить рейтинг беседы. '+NO_LINK:e.message;S.groupDetail=null;S.groupList=[];
    }
    if(epoch===S.groupEpoch) render();
  }
  function renderShared() {
    const p = S.data.shared;
    return pageHead('Общий прогноз', p ? 'Автор: ' + esc(p.author) + ' · только просмотр' : 'Только просмотр') +
      (p ? renderSharePayload(p, stages().find((s) => s.key === p.stage_key)) + '<p class="foot">Это снимок на момент публикации, он не меняется. Ссылка действует 30 дней.</p>'
        : banner('neutral', 'info', 'Прогноз недоступен', 'Срок ссылки истёк или автор отозвал её.')) +
      actionGroup(button('current', 'Мой Pick’em'), 'strict', 'page-actions');
  }
  // Shared snapshot card: the same forecast block as the app, words instead of emoji.
  function renderSharePayload(p, st) {
    if (!p || !Array.isArray(p.rounds)) return '';
    const ev = p.evaluation || {}, remain = Number.isInteger(p.threshold) ? Math.max(0, p.threshold - p.correct) : null;
    // Release v1.0 (BUG-64): the card of a late forecast says so and claims no pass.
    const late = p.late === true;
    const suffix = late ? ' · поздний, не в зачёт' : remain === null ? (Number.isInteger(ev.challenges_done) ? ' · зачётов: ' + ev.challenges_done + ' из 3' : '') :
      remain === 0 ? ' · зачёт получен' : p.finished || ev.failed ? ' · зачёт не получен' : ' · ещё ' + remain + ' до зачёта';
    const counts = Number.isInteger(ev.pending) ? '<p>' + [['correct', ev.correct, 'верно'], ['wrong', ev.wrong, 'мимо'], ['pending', ev.pending, plural(ev.pending, 'ждёт', 'ждут', 'ждут')]]
      .map(([s, n, w]) => '<span>' + mark(s) + esc(n) + ' ' + w + '</span>').join('') + '</p>' : '';
    const outcome = p.correct === null || p.correct === undefined ? '<span>Результаты пока недоступны</span>' :
      '<strong>Угадано: ' + esc(p.correct) + '/' + esc(p.total) + esc(suffix) + '</strong>' + counts;
    return '<div class="share-snapshot"><div class="row2"><div><div class="sct">Pick’em — ' + esc(p.author) + '</div><div class="muted">' + esc(p.stage) + ' · ' + esc(p.major) + '</div></div>' +
      (late ? pill('Поздний', 'warn') : pill(p.locked ? 'Зафиксирован' : 'Сохранён', p.locked ? '' : 'ok')) + '</div>' +
      forecastBlock(st, p.rounds.map((r) => [r.label, r.teams || [], null])) +
      '<div class="share-outcome">' + outcome + '</div>' +
      (p.published_at ? '<small class="muted">Снимок: ' + esc(fmtDate(p.published_at)) + ' · ' + esc(zoneLabel(p.published_at)) + '</small>' : '') + '</div>';
  }
  function inlineShareAvailable() {
    try {return !!(tg?.switchInlineQuery && tg.isVersionAtLeast?.('6.7'));}catch(_){return false;}
  }
  function renderShare() {
    const x = S.share, busy = !!(S.shareBusy || x?.nativeInFlight);
    const st = stages().find((s) => s.key === x?.stage) || stage();
    const copy = x?.preview ? button('share-copy', x?.query ? 'Копировать' : 'Копировать текст', { kind: 'secondary', icon: 'copy', disabled: busy || S.shareCopyBusy }) : '';
    const cancel = button('share-cancel', x?.query ? 'Готово' : 'Отмена', { kind: 'secondary', disabled: busy });
    const plain = x?.preview ? '<details class="plain-preview"><summary>Текст для копирования</summary><div class="share-text">' + esc(x.preview) + '</div></details>' : '';
    const head = pageHead('Поделиться прогнозом', esc(st?.title || '') + ' · ' + (x?.query ? 'прогноз подготовлен' : 'сохранённая версия'), { action: 'share-back', label: 'Пики' });
    if (x?.query) {
      const native = x.prepared_id && nativeShareAvailable() ? button('share-native', 'Отправить в Telegram', { icon: 'share', disabled: busy }) : '';
      const inline = inlineShareAvailable() ? button('share-inline', 'Отправить через inline', { kind: native ? 'secondary' : '', disabled: busy }) : '';
      const revoke = button('share-revoke', 'Отозвать ссылку', { kind: 'danger', disabled: busy, attrs: 'aria-label="Отозвать ссылку (сообщения не удаляются)"' });
      return head + (x.sent ? banner('okb', 'check', 'Telegram подтвердил отправку', 'Можно отправить ещё раз в другой чат.') :
          banner('info', 'info', x.format === 'image' ? 'Карточка готова' : 'Прогноз готов к отправке', 'Сообщение ещё не отправлено. Выберите способ и подтвердите отправку в Telegram. При отмене ничего не отправляется.')) +
        '<section class="panel">' + secTitle('Отправка') + '<div class="share-actions share-post" data-action-group="post">' +
        (native || inline ? '<div class="action-pair">' + native + inline + '</div>' : '') +
        '<div class="action-pair">' + copy + revoke + '</div><div class="action-pair">' + cancel + '</div></div>' + plain + '</section>' +
        '<details class="manual-share"' + (!native && !inline ? ' open' : '') + '><summary>Ручная отправка</summary><p class="muted">Введите в нужном чате и выберите прогноз:</p>' +
        '<code class="share-query">' + esc('@' + x.username + ' ' + x.query) + '</code></details>' +
        '<p class="foot">Отзыв ссылки не удаляет уже отправленные сообщения и фото.</p>';
    }
    const format = x?.format || 'text';
    const selector = x?.token && S.data.share_image_enabled ? '<div class="seg share-format" role="group" aria-label="Формат прогноза" style="--seg-cols:2">' +
      '<button type="button" data-action="share-image" aria-pressed="' + (format === 'image') + '"' + (busy ? ' disabled' : '') + '>Карточка</button>' +
      '<button type="button" data-action="share-text" aria-pressed="' + (format === 'text') + '"' + (busy ? ' disabled' : '') + '>Текст</button></div>' : '';
    // The picture font has no emoji and some scripts: say how the name will look on the card.
    const author = x?.preview_payload?.author, drawn = typeof x?.card_author === 'string' ? x.card_author : author;
    const nameNote = format === 'image' && selector && author && drawn !== author ?
      '<p class="muted card-name-note">На картинке имя будет «' + esc(drawn) + '»: эмодзи и символы, которых нет в шрифте карточки, не рисуются. В формате «Текст» имя остаётся полным.</p>' : '';
    const preview = x?.preview_payload ? renderSharePayload(x.preview_payload, st) + nameNote + plain : x?.preview ? '<div class="share-text">' + esc(x.preview) + '</div>' :
      '<p class="empty" role="status">' + (S.shareBusy ? 'Готовим предпросмотр…' : 'Предпросмотр недоступен') + '</p>';
    return head + '<section class="panel"><p class="muted">Публикуется только сохранённый прогноз, не черновик. Получатели увидят ваше имя и команды, сообщение можно переслать; любой получатель ссылки увидит этот неизменяемый снимок.</p></section>' +
      selector + (x?.error ? banner('bad', 'alert', 'Не удалось подготовить прогноз', esc(x.error)) : '') + preview +
      '<section class="panel">' + (format === 'image' && selector ? '<p class="muted">Первая подготовка карточки может временно загрузить фото в закрытый служебный канал, доступный операторам. Отправленное фото можно сохранить и переслать; отзыв ссылки его не удаляет.</p>' : '') +
      (!S.data.share_enabled ? '<p class="muted">Inline Mode или HTTPS недоступны. Можно скопировать текст вручную.</p>' : '') +
      actionGroup((S.data.share_enabled ? button('share-confirm', 'Подтвердить публикацию', { disabled: !x?.token || busy || S.readError }) : '') + copy + cancel) + '</section>';
  }
  async function previewShare(st) {
    if (!st?.picks || !st.share_allowed || !inTelegram || S.shareBusy || S.readError) return;
    S.shareBusy=true; S.share=null; S.view='share-preview'; S.mode='mine'; render();
    try {
      const r=await api('api/share/preview',{method:'POST',body:JSON.stringify({major:S.data.major.key,stage:st.key})});
      if(S.view==='share-preview' && S.data) S.share={...r,major:S.data.major.key,stage:st.key,format:S.data.share_image_enabled?'image':'text'};
    } catch(e) {if(e.status===401)authLost(e.code);else toast(e.message);}
    finally {S.shareBusy=false; if(S.data)render();}
  }
  function nativeShareAvailable() {
    try {return !!(tg?.shareMessage && tg.isVersionAtLeast?.('8.0'));}catch(e){return false;}
  }
  function fallbackShare(x) {
    if(!x?.query || !/^[A-Za-z0-9_]{1,32}$/.test(x.username || '') || !/^share pickem [A-Za-z0-9_-]{32}$/.test(x.query)) return;
    try {if(tg?.switchInlineQuery && tg.isVersionAtLeast?.('6.7')){tg.switchInlineQuery(x.query,['users','groups']);return;}}catch(e){}
    const disclosure=document.querySelector?.('.manual-share');if(disclosure)disclosure.open=true;
    toast('Введите указанную команду в нужном чате и выберите карточку.');
  }
  async function confirmShare() {
    const x=S.share;
    if(!x?.token || S.shareBusy || S.readError || !inTelegram) return;
    S.shareBusy=true; render();
    try {
      const r=await api('api/share/confirm',{method:'POST',body:JSON.stringify({major:x.major,token:x.token,prepared:nativeShareAvailable(),...(x.format==='image'?{format:'image',consent:true}:{})})});
      if(S.view!=='share-preview' || S.share!==x || !S.data) return;
      S.share={...x,...r,token:null};
      // A separate user gesture is required after async preparation.

    } catch(e) {if(e.status===401)authLost(e.code);else {toast(e.message);if(x.format!=='image')S.share=null;else{x.error=e.message;}}}
    finally {S.shareBusy=false;if(S.data)render();}
  }

  function openNativeShare() {
    const x=S.share;
    if(!x?.prepared_id || !nativeShareAvailable() || S.shareBusy || x.nativeInFlight) return;
    if(!x.expiration_date || nowSec()>=x.expiration_date){if(x.format==='image'){renewShare(x);return;}toast('Карточка истекла. Создайте новый предпросмотр.');return;}
    x.nativeInFlight=true;render();
    try {tg.shareMessage(x.prepared_id, sent=>{
      x.nativeInFlight=false;
      if(S.share===x){render();if(sent===true){x.sent=true;render();toast('Telegram подтвердил отправку');}else toast('Отправка отменена или не подтверждена.');}
    });}catch(e){x.nativeInFlight=false;render();toast('Используйте резервный inline.');}
  }
  async function renewShare(x){
    if(S.shareBusy)return;S.shareBusy=true;render();
    try{const r=await api('api/share/renew',{method:'POST',body:JSON.stringify({major:x.major,token:x.query.split(' ').at(-1),prepared:nativeShareAvailable()})});
      if(S.share===x){S.share={...x,...r};toast('Карточка обновлена. Нажмите отправить.');}
    }catch(e){if(e.status===401)authLost(e.code);else toast(e.message);}finally{S.shareBusy=false;if(S.data)render();}
  }
  async function copyShare() {
    if(!S.share?.preview||S.shareCopyBusy)return;
    S.shareCopyBusy=true;
    try {await navigator.clipboard.writeText(S.share.preview);toast('Текст скопирован');}
    catch(e){const details=document.querySelector?.('.plain-preview');if(details)details.open=true;toast('Копирование недоступно. Выделите текст вручную.');}
    finally{S.shareCopyBusy=false;}
  }
  async function revokeShare() {
    const x=S.share;
    if(!x?.query || S.shareBusy || x.nativeInFlight)return;
    S.shareBusy=true; render();
    try {
      const r=await api('api/share/revoke',{method:'POST',body:JSON.stringify({major:x.major,token:x.query.split(' ').at(-1)})});
      if(S.share===x){S.share=null;toast(r.revoked?'Ссылка отозвана. Отправленные сообщения и фото не удалены.':'Ссылка уже недоступна.');}
    } catch(e){if(e.status===401)authLost(e.code);else toast(e.message);}
    finally{S.shareBusy=false;if(S.data)render();}
  }

  // ---------------------------------------------------------------- steam
  // Release v1.0 hotfix (Xel 2026-12-08): the player gives a link to the Steam profile, never a SteamID, and the
  // linked account is shown with a link to its profile. Only a SteamID64 sent as a string of 17 ASCII digits makes a
  // link (a JSON number of 17 digits has lost its last digits).
  function steamProfileURL(id) { return typeof id === 'string' && /^[0-9]{17}$/.test(id) ? 'https://steamcommunity.com/profiles/' + id + '/' : ''; }
  function renderSteam() {
    const s = (S.data && S.data.steam) || {};
    const back = { action: 'steam-close', label: 'Профиль' };
    if (!s.enabled) {
      return pageHead('Steam', 'Pick’em в CS2', back) +
        banner('neutral', 'info', 'Синхронизация недоступна', 'Синхронизация со Steam не настроена владельцем бота (нужен STEAM_API_KEY).');
    }
    if (!s.linked) {
      // v1.4.0: a code works for one Major; after the switch the profile field keeps the player's profile:
      // the link to it since the Release v1.0 hotfix (before, the bare SteamID).
      if (s.relink && !S.steamForm.steam && steamProfileURL(s.previous_steamid)) S.steamForm.steam = steamProfileURL(s.previous_steamid);
      return pageHead('Привязать Steam', 'Прогнозы из бота появятся в игре, а из игры — здесь', back) +
        (s.relink ? banner('info', 'refresh', 'Нужен новый код Steam', 'Код Steam действует только для одного мажора. Для «' + esc(S.data.major?.name || 'нового мажора') +
          '» создайте новый код и привяжите профиль заново. Код прошлого мажора бот не использует.') : '') +
        '<section class="panel">' + secTitle('Как получить код') + '<ol class="steps"><li>Откройте страницу поддержки Steam и войдите в аккаунт.</li>' +
        '<li>Найдите «Управление прогнозами на ' + esc(S.data.major?.name || 'мажор') + '» и нажмите «Создать код».</li>' +
        '<li>Откройте свой профиль в Steam и скопируйте ссылку на него.</li><li>Вставьте ссылку на профиль и код ниже.</li></ol>' +
        actionGroup(button('open-help', 'Открыть поддержку Steam', { kind: 'secondary', icon: 'ext' })) + '</section>' +
        '<section class="panel">' + secTitle('Данные для привязки') +
        '<div class="fld"><label for="steamInput">Ссылка на профиль Steam</label><input id="steamInput" class="inp" type="text" inputmode="url" autocomplete="off" placeholder="https://steamcommunity.com/id/…" value="' + esc(S.steamForm.steam) + '"></div>' +
        '<div class="fld"><label for="codeInput">Код</label><input id="codeInput" class="inp" type="password" autocomplete="off" autocapitalize="characters" placeholder="XXXX-XXXXX-XXXX" value="' + esc(S.steamForm.code) + '"></div></section>' +
        banner('info', 'lock', 'Код даёт доступ только к прогнозам', 'Не к аккаунту и не к инвентарю. Valve закрывает прогнозы стадии с началом её первого матча: после этого можно импортировать сохранённые прогнозы, но нельзя изменить их в игре.');
    }
    const report = (s.report && s.report.stages) || {};
    let html = pageHead('Steam', 'Pick’em в CS2', back) +
      '<section class="panel"><div class="prof"><span class="avatar steam-avatar" aria-hidden="true">' + icon('pad') + '</span><div class="who"><b>' + esc(s.persona || 'Аккаунт Steam') + '</b>' +
      (steamProfileURL(s.steamid) ? '<button type="button" class="link-button" data-action="steam-profile" aria-label="' + esc('Открыть профиль в Steam' + (s.persona ? ': ' + s.persona : '')) + '">Профиль в Steam ↗</button>' : '') + (s.code_hint ? '<span class="muted">Код доступа ' + esc(s.code_hint) + '</span>' : '') + '</div></div>' +
      '<label class="tgl"><span>Автосинхронизация<small>' + (s.autosync ? 'Раз в 30 минут сверяю прогнозы с игрой, после сохранения отправляю прогноз в игру, на старте стадии сверяю финальный' : 'Выключена: синхронизация только по вашим кнопкам ниже') + '</small></span>' +
      '<input type="checkbox" class="switch-input" data-action="autosync"' + (s.autosync ? ' checked' : '') + (S.steamBusy ? ' disabled' : '') + '></label>' +
      actionGroup(button('steam-sync', 'Синхронизировать', { icon: 'refresh', disabled: S.steamBusy })) + '</section>';
    html += '<section class="panel">' + secTitle('Стадии') + stages().map((st) => {
      const r = report[st.key], job = s.jobs && s.jobs[st.key], imported = s.imports && s.imports[st.key], lab = r ? STEAM_LABEL[r.status] : null;
      const status = r ? pill(esc(lab ? lab[1] : steamText(r)), lab ? lab[0] : '') : pill('Не проверено');
      let sub = r ? esc(steamText(r)) : 'Ещё не проверялось';
      if (job && steamWaits(job)) sub += '<br>Очередь: ждёт открытия · проверено ' + esc(fmtDate(job.updated_at)) + ' · проверю ' + esc(fmtDate(job.next_attempt_at));
      else if (job) sub += '<br>Очередь: ' + esc(plainText(STEAM_STATUS[steamConflict(job) ? 'conflict' : job.status] || job.status)) + ' · ' + esc(fmtDate(job.updated_at)) + (job.status === 'retry_wait' ? ' · повтор ' + esc(fmtDate(job.next_attempt_at)) : '');
      if (imported) sub += '<br>Импорт ' + esc(fmtDate(imported.time)) + (imported.mismatches.length ? ' · не сопоставлены: ' + esc(imported.mismatches.join(', ')) : '');
      const data = 'data-stage="' + esc(st.key) + '"';
      // Release v1.0 (Xel 2026-12-04): after the close a forecast of the bot that does not match the game stays
      // as it is, «Взять из игры» would change nothing. Before the close each choice is explained.
      const frozen = steamKept(r) && st.picks && !(st.intake && st.intake.official_open);
      if (r && r.status === 'conflict' && st.open && st.picks) sub += '<br>«Взять из игры»: прогноз в боте заменится прогнозом из игры. «Отправить в игру»: прогноз в игре заменится прогнозом из бота. Если не выбрать до закрытия стадии, в зачёт пойдёт прогноз из бота.';
      const actions = (st.status !== 'upcoming' || st.picks) && !frozen ? actionGroup(button('pull', 'Взять из игры', { kind: 'secondary', icon: 'download', attrs: data, disabled: S.steamBusy }) +
        (st.open && st.picks && r && ['conflict', 'failed', 'cancelled', 'error', 'expired'].includes(r.status) ? button('push', 'Отправить в игру', { kind: 'secondary', icon: 'upload', attrs: data, disabled: S.steamBusy }) : '')) : '';
      return '<div class="srow"><div class="row2"><b>' + esc(st.title) + '</b>' + status + '</div><p class="muted s">' + sub + '</p>' + actions + '</div>';
    }).join('') + '</section>';
    return html + '<section class="panel">' + kv('Последняя проверка', s.last_success ? fmtDate(s.last_success) : 'Ещё не было') + (s.event ? kv('Pick’em в игре', s.event) : '') +
      actionGroup(button('unlink', 'Отвязать Steam', { kind: 'danger', disabled: S.steamBusy })) + '</section>';
  }

  async function steamCall(action, body, okText) {
    if (S.steamBusy || S.busy) return;
    cancelRead();
    S.steamBusy = true;
    updateMainButton();
    mainProgress(true);
    const notifyGen = S.notifyGen;
    let refreshAfter = false;
    try {
      {
        const res = await api(`api/steam/${action}`, { method: 'POST', body: JSON.stringify({ ...(body || {}), major: S.data.major.key }) });
        // Явно импортированный пик — актуальная версия из игры, старый черновик
        // не должен маскировать её при возвращении на вкладку стадии.
        for (const [key, result] of Object.entries((res.report && res.report.stages) || {})) {
          if (result.status === 'pulled' && (!body || !body.stage || body.stage === key) && !S.drafts[key]?.dirty) { const st=stages().find(s=>s.key===key); if(st)forgetDraft(st); }
        }
        // 1.5.1 (FA-10): the action is done even when the server could not add the state («state»: null).
        if (res.state) applyState(res.state, notifyGen); else refreshAfter = true;
        if (action === 'sync' && Object.values((res.report && res.report.stages) || {}).some(r => ['queued','running','retry_wait'].includes(r.status))) {
          okText = 'Задание запланировано. Статус обновится автоматически.';
        }
        if (action === 'sync'  && body && body.stage) {
          const result = res.report && res.report.stages && res.report.stages[body.stage];
          if (result) {
            okText = result.text;
            if (['error', 'unmapped', 'empty', 'game_empty', 'kept', 'conflict', 'failed', 'expired', 'cancelled'].includes(result.status)) {
              haptic('error');
              toast(okText);
              return;
            }
          }
        } else if (action === 'sync' && res.report) {
          const stages = Object.values(res.report.stages || {});
          if (stages.some(r => ['error', 'unmapped', 'kept', 'conflict'].includes(r.status))) {
            okText = 'Проверка завершена. Есть проблемы — см. статусы стадий.';
          }
        }
      }
      haptic('success');
      if (okText) toast(okText);
      if (action === 'link') S.steamForm = { steam: '', code: '' };
    } catch (e) {
      haptic('error');
      toast(e.message || 'Ошибка Steam');
      if ([401,403].includes(e.status)) authLost(e.code);
      else if (e.status === 409) refreshAfter = true;      // 1.5.1 (FA-11): the link changed meanwhile
    } finally {
      S.steamBusy = false;
      mainProgress(false);
      render();
      if (refreshAfter) reload(true);
    }
  }

  function steamLink() {
    const steam = (S.steamForm.steam || '').trim();
    const code = (S.steamForm.code || '').trim();
    if (!steam || !code) {
      haptic('warning');
      toast('Вставьте ссылку на профиль Steam и код управления прогнозами');
      return;
    }
    steamCall('link', { steam, code }, 'Steam привязан');

  }

  // Confirmations: Telegram's own dialog (Bot API 6.2+), otherwise an in-app dialog
  // in the same design. window.confirm is never used inside the WebView.
  function nativeConfirm() {
    try { return !!(tg && inTelegram && typeof tg.showConfirm === 'function' && (!tg.isVersionAtLeast || tg.isVersionAtLeast('6.2'))); } catch (_) { return false; }
  }
  function askConfirm(message, done, o = {}) {
    if (nativeConfirm()) { try { tg.showConfirm(message, (ok) => done(!!ok)); return; } catch (_) { /* fall back to the in-app dialog */ } }
    showDialog(o.title || 'Подтвердите действие', message, o.ok || 'Подтвердить', !!o.danger, done);
  }
  function confirmAction(message, run, o = {}) { askConfirm(message, (ok) => { if (ok) run(); }, o); }
  let dialogDone = null, dialogFocus = null;
  function showDialog(title, message, okLabel, danger, done) {
    closeDialog(false);
    if (typeof document.createElement !== 'function' || !document.body) { done(false); return; }
    const host = document.createElement('div');
    host.className = 'ovl'; host.id = 'confirmDialog';
    host.innerHTML = '<div class="dlg" role="alertdialog" aria-modal="true" aria-labelledby="dlgTitle" aria-describedby="dlgText"><h2 id="dlgTitle">' + esc(title) + '</h2>' +
      '<p id="dlgText">' + esc(message) + '</p>' + actionGroup(button('dlg-cancel', 'Отмена', { kind: 'secondary' }) + button('dlg-ok', okLabel, { kind: danger ? 'danger' : '' })) + '</div>';
    host.addEventListener('click', (e) => {
      const b = e.target.closest('[data-action]');
      if (b) closeDialog(b.dataset.action === 'dlg-ok');
      else if (e.target === host) closeDialog(false);
    });
    dialogDone = done; dialogFocus = document.activeElement;
    document.body.appendChild(host);
    S.dialog = true;
    fitActions();
    host.querySelector('[data-action="dlg-cancel"]')?.focus();
  }
  function closeDialog(ok) {
    const host = typeof document.getElementById === 'function' ? $('confirmDialog') : null;
    if (!host || !host.remove) return false;
    host.remove();
    S.dialog = false;
    const done = dialogDone; dialogDone = null;
    try { dialogFocus?.focus?.({ preventScroll: true }); } catch (_) {}
    dialogFocus = null;
    if (done) done(!!ok);
    return true;
  }
  function openLink(url) {
    if (tg && tg.openLink) tg.openLink(url); else window.open(url, '_blank', 'noopener,noreferrer');
  }

  // -------------------------------------------------------------- actions
  function toggleSwiss(name, card) {
    const st = stage();
    if (!st || !stageEditable(st) || S.readError || S.editorConfirm || st.kind !== 'swiss' || S.busy) return;
    const picks = draft(st).picks;
    const current = catOf(picks, name);
    if (current) {
      checkpoint(st);
      picks[current] = picks[current].filter((x) => x !== name);
      haptic('light');
    } else {
      if (!st.teams.some(t => t.name === name)) return;
      const c = CAT[S.cat];
      if (picks[c.key].length >= c.need) {
        card.classList.remove('shake');
        void card.offsetWidth;
        card.classList.add('shake');
        haptic('error');
        toast(`В «${c.label}» уже ${c.need}. Уберите команду или выберите другую категорию`);
        return;
      }
      checkpoint(st);
      picks[c.key].push(name);
      S.pop = name;
      haptic('select');
      if (picks[c.key].length === c.need) {
        const next = CATS.find((x) => picks[x.key].length < x.need);
        if (next) S.cat = next.key;
      }
    }
    markDirty(st);
    render();
  }

  function pickPlayoff(slot, idx, name) {
    const st = stage();
    if (!st || !stageEditable(st) || S.readError || S.editorConfirm || st.kind !== 'playoffs' || S.busy) return;
    const p = draft(st).picks;
    if (slot === 'qf' ? !st.bracket?.[idx]?.includes(name) : slot === 'sf' ? !p.qf.slice(idx*2,idx*2+2).includes(name) : slot !== 'final' || !p.sf.includes(name)) return;
    checkpoint(st);
    if (slot === 'qf') {
      const old = p.qf[idx];
      p.qf[idx] = name;
      if (old && old !== name) {
        const s = idx >> 1;
        if (p.sf[s] === old) p.sf[s] = null;
        if (p.final === old) p.final = null;
      }
    } else if (slot === 'sf') {
      const old = p.sf[idx];
      p.sf[idx] = name;
      if (old && old !== name && p.final === old) p.final = null;
    } else {
      p.final = name;
    }
    haptic('select');
    markDirty(st);
    render();
  }

  async function save(st) {
    const d = draft(st);
    let steamNote = '', refreshAfter = false;
    if (S.busy || S.steamBusy || S.readError || d.conflict || !stageEditable(st) || !safeDraft(st,d.picks) || pickCount(st,d.picks)!==pickTotal(st)) return;
    cancelRead();
    S.busy = true;
    updateEditorUI();
    updateMainButton();
    mainProgress(true);
    const notifyGen = S.notifyGen;
    try {
      {
        const res = await api('api/picks', { method: 'POST', body: JSON.stringify({ stage: st.key, picks: d.picks, major: S.data.major.key, ...(Number.isInteger(d.revision)?{revision:d.revision}:{}) }) });
        forgetDraft(st);
        // Release v1.0 (BUG-88): the forecast is saved even when the server could not add the state
        // to the answer («state»: null); the state is asked for again right after.
        if (res.state) applyState(res.state, notifyGen); else refreshAfter = true;
        if (res.steam) steamNote = res.steam.text || STEAM_STATUS[res.steam.status] || '';
      }
      if (S.view === 'review') S.view = 'main';
      haptic('success');
      const saved = 'Прогноз сохранён';
      toast(steamNote ? saved + '\nSteam: ' + plainText(steamNote) : saved);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (e) {
      haptic('error');
      toast(e.message || 'Не удалось сохранить');
      if (e.status === 409) {d.conflict = true; S.view='main'; refreshAfter=true;}
      if ([401,403].includes(e.status)) authLost(e.code);
      else if(e.status===400)refreshAfter=true;
      persistDraft(st);
    } finally {
      S.busy = false;
      mainProgress(false);
      updateClosingConfirmation();
      render();
      if(refreshAfter) reload(true);
    }
  }

  function onMain() {
    if (READ_VIEWS.has(S.view) || TAB_PAGES.has(S.view) || EXTRA_VIEWS.has(S.view)) return;
    if (S.view === 'steam') {
      const s = S.data.steam || {};
      if (!s.enabled) return;
      if (s.linked) steamCall('sync', { mode: 'auto' }, 'Проверка запрошена');
      else steamLink();
      return;
    }
    if (S.mode === 'group') return;
    const st = stage();
    if (!st || !stageEditable(st) || S.readError || S.editorConfirm || S.busy) return;
    const d = draft(st);
    if (st.kind === 'swiss' && extraSwissTeams(st, d.picks).length) {
      toast('Для нового прогноза выберите команды текущей стадии');
      return;
    }
    if (pickCount(st, d.picks) < pickTotal(st)) {
      haptic('warning');
      toast(`Выбрано ${pickCount(st, d.picks)} из ${pickTotal(st)}`);
      return;
    }
    if (d.conflict || !safeDraft(st,d.picks)) { toast('Проверьте конфликт или состав команд'); return; }
    if (S.view !== 'review') {
      S.view = 'review';
      render();
      window.scrollTo(0, 0);
      return;
    }
    save(st);
  }

  function onBack() {
    if (S.dialog) { closeDialog(false); return; }
    if (S.view === 'admin') { adminBack(); return; }
    if (tabBack()) return;
    if (S.view === 'review') { S.view = 'main'; render(); window.scrollTo(0, 0); }
    else if (S.view === 'rules') { const origin = S.rulesOrigin || 'main'; navigate(origin); S.rulesOrigin = 'main'; }
    else if (S.view === 'diagnostics' || S.view === 'about') navigate('steam');
    else if (S.view === 'steam' && S.steamExpanded) { S.steamExpanded = false; render(); window.scrollTo(0, 0); }
    else if (S.view === 'group-player') closeGroupPlayer();
    else if (S.view === 'group-detail') { if (S.groupOrigin === 'ranking') navigate('ranking'); else if (S.groupOrigin === 'main') backToGroupMode(); else loadGroups(); }
    else if (S.view === 'group-help' || S.view === 'group-connect') loadGroups();
    else if (S.view === 'group-list') navigate('steam');
    else if (S.view !== 'main') navigate('main');
  }

  // ----------------------------------------------- main/back buttons
  // Telegram's native chrome takes hex colours: read them from the same CSS
  // tokens as the page (style.css :root), with the «Графит» values as fallback.
  const tokenCache = {};
  function cssToken(name, fallback) {
    if (tokenCache[name]) return tokenCache[name];
    let v = '';
    try { v = getComputedStyle(document.documentElement).getPropertyValue(name).trim(); } catch (_) { /* no CSSOM */ }
    return /^#[0-9a-f]{6}$/i.test(v) ? (tokenCache[name] = v) : fallback;
  }
  function setMain(text, active, visible) {
    if (tg && inTelegram && tg.MainButton?.setParams && tg.MainButton?.hide) {
      const mb = tg.MainButton;
      if (!visible) { mb.hide(); return; }
      mb.setParams({
        text,
        color: active ? cssToken('--accent', '#F5A34B') : cssToken('--surface-control', '#303030'),
        text_color: active ? cssToken('--on-accent', '#17120D') : cssToken('--disabled-text', '#8C8C8C'),
        is_active: active && !S.busy && !S.steamBusy,
        is_visible: true,
      });
      return;
    }
    document.body.classList.add('fallback-main');
    document.body.classList.toggle('has-dock', !!visible);

    $main.textContent = text;
    $main.disabled = !active || S.busy || S.steamBusy;
    $main.classList.toggle('inactive', !active);
    $main.classList.toggle('visible', !!visible);
  }

  function mainProgress(on) {
    if (tg && inTelegram) {
      try { if (on) tg.MainButton.showProgress(false); else tg.MainButton.hideProgress(); } catch (e) { /* ignore */ }
    } else if (on) {
      $main.textContent = 'Сохраняю…';
    }
  }

  function updateMainButton() {
    if (READ_VIEWS.has(S.view) || TAB_PAGES.has(S.view) || EXTRA_VIEWS.has(S.view)) { setMain('', false, false); return; }
    if (S.view === 'steam') {
      const s = (S.data && S.data.steam) || {};
      if (!S.steamExpanded || s.linked) {setMain('',false,false);return;}
      if (!s.enabled) setMain('', false, false);
      else if (s.linked) setMain('Синхронизировать', true, true);
      else setMain('Привязать Steam', !!(S.steamForm.steam && S.steamForm.code), true);
      return;
    }
    if (S.mode === 'group') { setMain('', false, false); return; }
    const st = stage();
    if (!st || !stageEditable(st)) { setMain('', false, false); return; }
    const d = draft(st);
    const n = pickCount(st, d.picks);
    const total = pickTotal(st);
    const saved = !!st.picks && !d.dirty;
    if (!safeDraft(st,d.picks) && !d.conflict && !st.picks) { setMain('Проверьте выбор',false,true); return; }
    if (d.conflict || S.busy || S.steamBusy || S.readError || S.editorConfirm) { setMain(d.conflict?'Разрешите конфликт':'Подождите…',false,true); return; }
    if (st.kind === 'swiss') {
      if (extraSwissTeams(st, d.picks).length) {
        if (saved) setMain('', false, false);
        else setMain('Выберите команды текущей стадии', false, true);
      } else if (S.view === 'review') setMain('Сохранить Pick\'em', true, true);
      else if (n < total) setMain(`Выбрано ${n} из ${total}`, false, true);
      else if (saved) setMain('', false, false);
      else setMain('Проверить Pick\'em', true, true);
    } else if (n < total) {
      setMain(`Заполните сетку · ${n}/${total}`, false, true);
    } else if (saved) {
      setMain('', false, false);
    } else {
      setMain(S.view==='review'?'Сохранить прогноз':'Проверить прогноз', true, true);
    }
  }

  function updateBackButton() {
    const show = S.view === 'review' || S.view === 'steam' || READ_VIEWS.has(S.view) || TAB_PAGES.has(S.view) || EXTRA_VIEWS.has(S.view);
    if (tg && inTelegram && tg.isVersionAtLeast && tg.isVersionAtLeast('6.1')) {
      if (show) tg.BackButton.show(); else tg.BackButton.hide();
    }
  }

  // -------------------------------------------------------- screens
  const AUTH_TEXT = {
    auth_expired: 'Сессия истекла. Закройте и откройте Mini App заново через бота.',
    auth_missing: 'Откройте приложение в Telegram: Telegram не передал данные входа.',
    auth_future: 'Время устройства расходится с сервером. Проверьте дату и время и откройте Mini App заново.',
    auth_malformed: 'Данные входа повреждены. Закройте и откройте Mini App заново через бота.',
    auth_invalid: 'Не удалось подтвердить вход. Закройте и откройте Mini App заново через бота.',
  };
  function authLost(code) {
    adminAbort();A.data=null;A.busy=false;A.detail=null;
    clearTimeout(deadlineTimer);deadlineTimer=null;
    S.groupEpoch++;S.groupDetail=null;S.groupPlayer=null;S.groupList=null;S.share=null;S.editorConfirm=null;S.rt=null;S.ar=null;
    S.data=null; S.manualRead=null; S.refreshFeedback=null; S.rulesOrigin='main'; S.drafts={}; S.steamForm={steam:'',code:''}; S.lastRender=''; S.launchApplied=false;
    $('majorName').textContent='CS2 Major';
    const line=$('groupLine'); if(line){line.innerHTML='';line.hidden=true;}
    if($('freshLine'))$('freshLine').textContent='';
    avatarImage=null;avatarKey=null;S.avatarFailed=null;S.groupJoin=null;
    S.groupListEpoch++;S.groupListLoading=false;S.groupListError=false;S.groupOrigin='';S.steamExpanded=false;
    closeDialog(false);
    $('shareBtn').hidden=true; if($('personalShareBtn'))$('personalShareBtn').hidden=true; if($('steamBtn'))$('steamBtn').hidden=true; $('bottomNav').hidden=true;
    renderAuthRequired(AUTH_TEXT[code] || AUTH_TEXT.auth_expired);
  }
  function botLink() {
    const bot = META('pickem-bot');
    return /^[A-Za-z0-9_]{5,32}$/.test(bot) ? 'https://t.me/' + bot : '';
  }
  function reopenAction() {
    const link = botLink();
    return link ? '<a class="btn" href="'+esc(link)+'" target="_blank" rel="noopener noreferrer">Открыть бота в Telegram</a>' : '';
  }
  // No retry loop with the same (expired/invalid) signature: a fresh Telegram
  // launch is the only valid recovery. Private data is already cleared.
  // Full-screen states (no header, tabs or bottom navigation): one icon, title, text, actions.
  function stateScreen(ic, title, text, extra = '', cls = '') {
    hideHeader(); clearTabs();
    $tabs.classList?.add?.('hidden');
    document.body?.classList?.add('no-nav');
    const nav = $('bottomNav'); if (nav) nav.hidden = true;
    $view.innerHTML = '<div class="screen' + (cls ? ' ' + cls : '') + '"><div class="ico">' + icon(ic) + '</div><h2>' + esc(title) + '</h2>' + (text ? '<p>' + text + '</p>' : '') + extra + '</div>';
    S.lastRender = '';
    fitActions();
  }
  function renderAuthRequired(message) {
    stateScreen('lock', 'Нужен вход через Telegram', esc(message), actionGroup(reopenAction()));
    setMain('', false, false); hideLoader();
  }
  function renderError(message) {
    stateScreen('alert', 'Не удалось загрузить', esc(message),
      actionGroup('<button type="button" id="snapshotRefresh" class="btn" data-action="refresh">' + icon('refresh') + '<span>Повторить</span></button>') +
      '<p class="refresh-feedback" role="status"></p><p class="muted">Если ошибка повторяется, закройте Mini App и откройте её заново через бота.</p>', 'bad');
    setMain('', false, false);
  }

  // v1.3.1: no demo link or fixture fallback in production.
  // v1.3.1 fix 3: Telegram opens the button above inline results ("Открыть Pick'em",
  // InlineQueryResultsButton.web_app) as an inline-mode Mini App WITHOUT sign-in data.
  // Such a page is inside Telegram (launch parameters, known platform) but has no
  // tgWebAppData. Instead of the browser stub, show a launcher that opens the full
  // app through its direct link, where Telegram does pass sign-in data.
  function telegramLaunchWithoutData() {
    try {
      const h = new URLSearchParams(String(location.hash || '').slice(1));
      if (h.has('tgWebAppData')) return false;
      return h.has('tgWebAppPlatform') || h.has('tgWebAppVersion') || !!(tg && tg.platform && tg.platform !== 'unknown');
    } catch (_) { return false; }
  }
  function renderInlineLauncher() {
    const link = /^https:\/\/t\.me\/[A-Za-z0-9_]{5,32}(\/[A-Za-z0-9_]{1,64})?\?(startapp|start)=[A-Za-z0-9_-]{1,64}$/.test(META('pickem-open')) ? META('pickem-open') : '';
    let canCard = false;
    try { canCard = !!(tg && tg.switchInlineQuery && tg.isVersionAtLeast && tg.isVersionAtLeast('6.7')); } catch (_) {}
    stateScreen('target', 'Откройте Pick’em полностью', 'Это окно только для запуска: прогнозы здесь не видны. Нажмите «Открыть Pick’em», чтобы открыть приложение полностью.',
      actionGroup((link ? '<button class="btn" type="button" data-launch="open">' + icon('ext') + '<span>Открыть Pick’em</span></button>' : '') +
        (canCard ? '<button class="btn secondary" type="button" data-launch="card">' + icon('share') + '<span>Отправить карточку в чат</span></button>' : '')) +
      (link ? '' : actionGroup(reopenAction())) +
      (canCard ? '<p class="muted">Карточку вы выберете сами в этом чате. Бот ничего не публикует.</p>' : ''));
    $view.querySelector('[data-launch="open"]')?.addEventListener('click', () => {
      try { if (tg && tg.openTelegramLink) { tg.openTelegramLink(link); return; } } catch (_) {}
      location.href = link;
    });
    $view.querySelector('[data-launch="card"]')?.addEventListener('click', () => {
      try { tg.switchInlineQuery('share'); } catch (_) {}
    });
    hideLoader();
  }
  function renderNoTelegram() {
    stateScreen('target', 'Откройте Pick’em в Telegram', 'Это мини-приложение бота. Откройте его кнопкой «Открыть Pick’em» в чате с ботом. В обычном браузере данные не показываются.',
      actionGroup(reopenAction()));
    hideLoader();
  }
  function renderConnecting() {
    stateScreen('target', 'Подключаем Telegram…', '');
    const ico = $view.querySelector?.('.ico');
    if (ico) ico.outerHTML = '<div class="spinner" aria-hidden="true"></div>';
  }
  // Production DTO gate: never render anything that is not a real authenticated
  // production state (e.g. an old cached fixture or an incompatible response).
  function validState(data) {
    // Only the separate developer harness page (never served by the bot) may
    // render fixture data, and it is visibly marked there.
    const mode = data?.data_mode;
    const allowed = mode === undefined || mode === 'production' || (mode === 'dev_fixture' && META('pickem-harness') === '1');
    const ok = data && data.ok === true && allowed &&
      data.major && typeof data.major.key === 'string' && Array.isArray(data.stages) && data.user && data.user.id != null;
    if (!ok) { const e = new Error('Сервер вернул неожиданный ответ. Обновите Mini App.'); e.status = 0; throw e; }
    return data;
  }
  let reloadedForBuild = false;
  function updateBanner() {
    const d = S.data;
    if (!d) return '';
    const again = actionGroup(button('reload-app', 'Обновить', { kind: 'secondary', icon: 'refresh' }));
    if (Number.isInteger(d.protocol) && d.protocol !== PROTOCOL)
      return '<div class="update-banner">' + banner('bad', 'alert', 'Обновите Mini App', 'Эта версия приложения устарела для сервера.', again) + '</div>';
    if (d.build && PAGE_BUILD && d.build !== PAGE_BUILD)
      return '<div class="update-banner" role="status">' + banner('info', 'info', 'Доступна новая версия Mini App', 'Обновите страницу, чтобы получить исправления.', again) + '</div>';
    return '';
  }
  function reloadApp() {
    // One bounded user-initiated reload per page; never an automatic loop.
    if (reloadedForBuild) { toast('Закройте Mini App и откройте её заново через бота.'); return; }
    reloadedForBuild = true;
    try { location.reload(); } catch (_) {}
  }

  function tick() {
    const st = stage();
    document.querySelectorAll('[data-left]').forEach((el) => {
      el.textContent = fmtLeft(Number(el.dataset.left) - nowSec());
    });
    if(S.view==='admin')return;
    if (!document.hidden && S.view === 'ranking') { fetchRatingMain(true); return; }   // places move after each match
    if (!document.hidden && S.view === 'rating-player') { refreshRatingPlayer(); return; }    // 1.4.0 fix 5
    if (!document.hidden && archiveCheck(true)) return;   // 1.4.0 fix 5, 1.4.1: the archive screens with group data
    if (document.hidden || S.busy || S.steamBusy || S.groupBusy || S.view==='rules' || TAB_PAGES.has(S.view) || TAB_VIEWS.has(S.view)) return;
    if(groupCardFromDetail()||S.view==='group-detail'){refreshGroup();return;}
    if (st && st.open && st.lock_at && !st.intake?.late && nowSec() >= st.lock_at) {render();reload(true);}
    else if (!S.busy && !S.steamBusy && !document.hidden &&
      (S.view === 'main' || S.view === 'group-player' || READ_VIEWS.has(S.view) || S.view === 'steam' || Object.values(S.data?.steam?.jobs || {}).some(steamActive))) reload(true);
  }

  // ---------------------------------------------------------- events
  // One delegate for the screen and the app header (refresh, invite, share preview).
  function onViewClick(e) {
    const action = e.target.closest('[data-action]');
    if (action) {
      if (action.disabled) return;
      const a = action.dataset.action;
      if (a === 'autosync') { steamCall('autosync', { on: action.checked }, action.checked ? 'Автосинхронизация включена: раз в 30 минут' : 'Автосинхронизация выключена: только по вашим кнопкам'); return; }
      if (a === 'notify') { setNotify(action.checked); return; }   // 1.4.0 fix 10
      if (a === 'group-share-picks') { shareGroupPicks(action.checked); return; }
      e.preventDefault();
      if (a.startsWith('admin-')) { adminClick(action); return; }
      if ((a.startsWith('rating-') || a.startsWith('archive-')) && tabClick(a, action)) return;
      if (a.startsWith('medal-') && medalClick(a, action)) return;
      if (a === 'refresh') reload(true, true);
      else if (a === 'invite') sharePickem();
      else if (a === 'my-groups') { S.groupOrigin = 'group-list'; loadGroups(); }
      else if (a === 'group-pick') connectPicker();
      else if (a === 'group-help') { S.groupEpoch++; S.view = 'group-help'; render(); window.scrollTo(0, 0); }
      else if (a === 'group-prepare') prepareGroup();
      else if (a === 'group-copy-query') copyGroupQuery();
      else if (a === 'groups-reload') { S.groupListError = false; S.groupList = null; render(); fetchGroupList(); }
      else if (a === 'ranking-back') navigate('ranking');
      else if (a === 'reload-app') reloadApp();
      else if (a === 'copy-diagnostics') copyDiagnostics();
      else if (a === 'diagnostics') navigate('diagnostics');
      else if (a === 'about') navigate('about');
      else if (a === 'group-join') joinGroup();
      else if (a === 'group-scope') { S.groupScope = action.dataset.scope === 'tournament' ? 'tournament' : 'stage'; haptic('select'); render(); }
      else if (a === 'group-stage') { if (stages().some((s) => s.key === action.dataset.stageKey)) { S.stageKey = action.dataset.stageKey; S.groupScope = 'stage'; haptic('select'); render(); } }
      else if (a === 'group-player') openGroupPlayer(action);
      else if (a === 'group-player-back') closeGroupPlayer();
      else if (a === 'group-mine') openMine(action.dataset.stageKey);
      else if (a === 'group-back-main') backToGroupMode();
      else if (a === 'group-leave') confirmAction('Покинуть рейтинг? Связь с беседой сохранится, прогнозы не удаляются.', () => leaveGroup(false), { title: 'Покинуть рейтинг беседы?', ok: 'Покинуть' });
      else if (a === 'group-disconnect') confirmAction('Отключить свою связь с беседой? Прогнозы не удаляются.', () => leaveGroup(true), { title: 'Отключить беседу?', ok: 'Отключить', danger: true });
      else if (a === 'steam-manage') { S.steamExpanded = true; render(); window.scrollTo(0, 0); }
      else if (a === 'steam-close') { S.steamExpanded = false; render(); window.scrollTo(0, 0); }
      else if (a === 'steam-sync') steamCall('sync', { mode: 'auto' }, 'Проверка запрошена');
      else if (a === 'group-open') {
        S.groupOrigin = action.dataset.origin || (S.view === 'ranking' ? 'ranking' : 'group-list');
        S.groupScope = action.dataset.scope === 'tournament' ? 'tournament' : 'stage';
        loadGroups(action.dataset.chat);
      }
      else if (a === 'group-refresh') loadGroups(S.groupChat);
      else if (a === 'profile') navigate('steam');
      else if (a === 'share-preview') previewShare(stage());
      else if (a === 'share-confirm') confirmShare();
      else if (['share-image', 'share-text'].includes(a) && S.share?.token && !S.shareBusy) { S.share.format = a === 'share-image' ? 'image' : 'text'; S.share.error = ''; render(); }
      else if (a === 'share-inline' && !S.shareBusy && !S.share?.nativeInFlight) fallbackShare(S.share);
      else if (a === 'share-native') openNativeShare();
      else if (a === 'share-copy') copyShare();
      else if (a === 'share-revoke' && !S.shareBusy && !S.share?.nativeInFlight) {
        const x = S.share; confirmAction('Отозвать ссылку? Уже отправленные сообщения и фото не удалятся.', () => { if (S.share === x) revokeShare(); }, { title: 'Отозвать ссылку?', ok: 'Отозвать', danger: true });
      }
      else if ((a === 'share-cancel' || a === 'share-back') && !S.shareBusy) navigate('main');
      else if (a === 'current') navigate('main');
      else if (a === 'active-stage') { S.stageKey = S.data.current; S.mode = 'mine'; S.view = 'main'; render(); window.scrollTo(0, 0); }
      else if (a === 'rules') navigate('rules');
      else if (a === 'match-link' && safeMatchURL(action.dataset.url)) openLink(action.dataset.url);
      else if (a === 'event-link' && safeEventURL(action.dataset.url)) openLink(action.dataset.url);
      else if (a === 'random-picks' || a === 'clear-picks') bulkEdit(a);
      else if (a === 'remove-pick') toggleSwiss(action.dataset.team, action);
      else if (['undo', 'discard', 'rebase'].includes(a) && !S.busy && !S.loading && stageEditable(stage()) && !S.editorConfirm) {
        const st = stage(), d = draft(st);
        if (a === 'undo' && d.undo?.length) { d.picks = d.undo.pop(); markDirty(st); }
        if (a === 'discard') forgetDraft(st);
        if (a === 'rebase' && safeDraft(st, d.picks)) { d.revision = st.pick_revision; d.conflict = false; markDirty(st); }
        S.view = 'main'; render();
      }
      else if (a === 'edit' || a === 'back') onBack();
      else if (a === 'steam-profile') { const url = steamProfileURL(S.data?.steam?.steamid); if (url) openLink(url); }
      else if (a === 'open-help') { const raw = S.data.steam?.help_url; let url = 'https://help.steampowered.com/'; try { const u = new URL(raw); if (u.protocol === 'https:' && u.hostname === 'help.steampowered.com' && !u.username && !u.password && !u.port) url = u.href; } catch (_) {} openLink(url); }
      else if (a === 'pull') confirmAction('Импортировать прогноз из игры? Сохранённый прогноз в боте может измениться.', () => steamCall('sync', { mode: 'pull', stage: action.dataset.stage }, 'Импорт запрошен'), { title: 'Взять прогноз из игры?', ok: 'Импортировать' });
      else if (a === 'push') confirmAction('Отправить сохранённый прогноз в игру?', () => steamCall('sync', { mode: 'push', stage: action.dataset.stage }, 'Отправка запрошена'), { title: 'Отправить в игру?', ok: 'Отправить' });
      else if (a === 'unlink') { const mark = (S.data.steam && S.data.steam.mark) || '-'; confirmAction('Отвязать Steam? Прогнозы в боте останутся.', () => steamCall('unlink', { mark }, 'Steam отвязан'), { title: 'Отвязать Steam?', ok: 'Отвязать', danger: true }); }
      return;
    }
    const filter = e.target.closest('[data-filter]'); if (filter) { navigate(filter.dataset.filter); return; }
    const slot = e.target.closest('[data-cat-slot]'); if (slot) { S.cat = slot.dataset.catSlot; haptic('select'); render(); return; }
    const seg = e.target.closest('.seg [data-mode]');
    if (seg) { S.mode = seg.dataset.mode; haptic('select'); render(); return; }
    const cat = e.target.closest('.cat[data-cat]');
    if (cat) { S.cat = cat.dataset.cat; haptic('select'); render(); return; }
    const card = e.target.closest('.card[data-team]');
    if (card) { toggleSwiss(card.dataset.team, card); return; }
    const row = e.target.closest('.mrow[data-slot]');
    if (row) pickPlayoff(row.dataset.slot, Number(row.dataset.idx), row.dataset.team);
  }
  $view.addEventListener('click', onViewClick);
  $('appHeader')?.addEventListener?.('click', onViewClick);

  $tabs.addEventListener('click', (e) => {
    const tab = e.target.closest('.tab[data-stage]');
    if (!tab || tab.dataset.stage === S.stageKey) return;
    S.stageKey = tab.dataset.stage; S.refreshFeedback=null; S.editorConfirm=null;
    if ($('freshLine')) $('freshLine').textContent=sourceLine(stage());
    if (!READ_VIEWS.has(S.view) && S.view!=='group-detail') S.view = 'main';
    const st = stage();
    if (!READ_VIEWS.has(S.view) && st && st.kind === 'swiss' && st.open) {
      const picks = draft(st).picks;
      const next = CATS.find((c) => picks[c.key].length < c.need);
      S.cat = next ? next.key : '3-0';
    }
    haptic('select');
    render();
    window.scrollTo(0, 0);
  });

  $main.addEventListener('click', onMain);

  $view.addEventListener('input', (e) => {
    if (e.target.id==='groupAlias' && S.groupJoin){S.groupJoin.alias=e.target.value;return;}
    if(e.target.id==='groupConsent' && S.groupJoin){S.groupJoin.consent=e.target.checked;return;}
    if (e.target.id === 'ratingNick') { const n = rtState().name; if (n) n.nick = e.target.value; return; }
    if (e.target.id === 'steamInput') S.steamForm.steam = e.target.value;
    else if (e.target.id === 'codeInput') S.steamForm.code = e.target.value;
    else return;
    updateMainButton();
  });

  // Only an explicit tap can switch to inline mode. No sendData or automatic post.
  function sharePickem(bridge = tg, info = S.data?.inline, authorized = inTelegram) {
    if (!authorized || !info?.enabled || !/^[A-Za-z0-9_]{1,32}$/.test(info.username || '')) return false;
    try {
      if (bridge && typeof bridge.switchInlineQuery === 'function' &&
          typeof bridge.isVersionAtLeast === 'function' && bridge.isVersionAtLeast('6.7')) {
        bridge.switchInlineQuery('share', ['users', 'bots', 'groups', 'channels']);
        return true;
      }
    } catch (e) { /* unsupported launch context or old bridge */ }
    toast(`Введите @${info.username} share в нужном чате и выберите карточку.`);
    return false;
  }

  function observeLayouts() {
    if (!layoutObserver) return;
    layoutObserver.disconnect();
    for (const node of document.querySelectorAll('[data-action-group],.seg,.stabs,.match-grid,#view')) layoutObserver.observe(node);
  }
  // Natural (max-content) widths of a group's children, measured on a hidden clone.
  function naturalWidths(row, extra) {
    const probe = row.cloneNode(true);
    probe.classList.add('action-measure'); probe.classList.remove('action-row', 'compact', 'natural');
    if (extra) probe.classList.add(extra);
    probe.removeAttribute('data-fit'); probe.setAttribute('inert', ''); probe.setAttribute('aria-hidden', 'true');
    probe.removeAttribute('id'); probe.style.width = ''; probe.style.maxWidth = ''; probe.style.minWidth = '';
    probe.querySelectorAll('[id]').forEach((n) => n.removeAttribute('id'));
    row.parentNode.append(probe);
    const widths = [...probe.children].filter((b) => !b.hidden).map((b) => b.getBoundingClientRect().width);
    probe.remove();
    return widths;
  }
  const setAttr = (el, name, value) => { if (el.getAttribute(name) !== value) el.setAttribute(name, value); };
  const setVar = (el, name, value) => { if (el.style.getPropertyValue(name) !== value) el.style.setProperty(name, value); };
  // ActionGroup contract (v1.3.2): equal widths and an 8px gap.
  // strict/editor: up to 3 in one row, 4–5 in two columns, otherwise a stack;
  // segmented controls and stage tabs: one row, then two columns, then a stack
  // (tabs first try a compact row and a row of natural widths);
  // post: every pair of the group fits on its own: two equal columns or a stack.
  function fitActions() {
    if (typeof document.createElement !== 'function' || typeof document.querySelectorAll !== 'function' || typeof getComputedStyle !== 'function') return;
    for (const group of document.querySelectorAll('[data-action-group],.seg,.stabs')) {
      if (!group.clientWidth || group.closest('[hidden]')) continue;
      const mode = group.classList.contains('stabs') ? 'tabs' : group.classList.contains('seg') ? 'seg' : group.dataset.actionGroup || 'strict';
      const gap = parseFloat(getComputedStyle(group).columnGap) || 8, avail = group.clientWidth;
      if (mode === 'post') {
        // Each pair decides on its own (design «Графит»: the send actions stack on
        // phones, «Копировать» and «Отозвать ссылку» stay side by side when both fit).
        let rows = 0, stacked = 0;
        for (const row of group.children) {
          const pair = [...row.children].filter((b) => !b.hidden).length >= 2;
          const fits = pair && Math.ceil(2 * Math.max(108, ...naturalWidths(row)) + gap) <= avail;
          row.classList.toggle('action-row', fits);
          if (pair) fits ? rows++ : stacked++;
        }
        group.classList.toggle('action-row', !stacked);
        setAttr(group, 'data-fit', !stacked ? 'row' : rows ? 'mixed' : 'stack');
        continue;
      }
      const n = [...group.children].filter((b) => !b.hidden).length;
      if (!n) continue;
      const need = (widths, cols) => Math.ceil(cols * Math.max(...widths) + gap * (cols - 1));
      let widths = naturalWidths(group), fit, compact = false, natural = false;
      const inRow = mode === 'tabs' || mode === 'seg' || n <= 3;
      if (n === 1) fit = 'row';
      else if (inRow && need(widths, n) <= avail) fit = 'row';
      else if (mode === 'tabs' && need(widths = naturalWidths(group, 'compact'), n) <= avail) { fit = 'row'; compact = true; }
      // Tabs only: one row of natural widths (free space shared equally) before two columns.
      else if (mode === 'tabs' && Math.ceil(widths.reduce((a, b) => a + b, 0) + gap * (n - 1)) <= avail) { fit = 'row'; compact = natural = true; }
      else if (n >= 4 && need(widths, 2) <= avail) fit = 'grid2';
      else fit = 'stack';
      setAttr(group, 'data-fit', fit);
      group.classList.toggle('action-row', fit !== 'stack');
      if (mode === 'tabs') { group.classList.toggle('compact', compact); group.classList.toggle('natural', natural); setVar(group, '--tab-cols', String(n)); }
      else if (mode === 'seg') setVar(group, '--seg-cols', String(n));
      else setVar(group, '--action-cols', String(n));
    }
    document.body?.classList?.toggle('has-dock', !!$main?.classList?.contains('visible'));
  }
  $('bottomNav').addEventListener('click', e=>{const b=e.target.closest('[data-page]');if(b)navigate(b.dataset.page);});

  // ------------------------------------------------------------ init
  // ------------------------------------------------------------ lifecycle
  // v1.3.1: idempotent start/stop. pagehide stops timers and requests;
  // pageshow (incl. BFCache restore), visibility, Telegram "activated" and
  // network "online" trigger ONE controlled revalidation of server state.
  const life = { running: false, timer: null, fit: null };
  function revalidate() {
    if (!S.data || document.hidden) return;
    if (S.view === 'admin') { adminLoad(); return; }
    if (S.view === 'group-detail' || groupCardFromDetail()) { refreshGroup(); return; }
    if (S.view === 'ranking') { fetchRatingMain(true); fetchGroupList(); return; }
    if (S.view === 'rating-full') { fetchRatingFull(rtState().scope); return; }
    if (S.view === 'rating-player') { refreshRatingPlayer(); return; }
    if (archiveCheck(false)) return;   // 1.4.1 (UI-01): hidden until the server answers
    if (S.view !== 'rules' && !TAB_PAGES.has(S.view) && !TAB_VIEWS.has(S.view)) reload(true);
  }
  function lifecycleStart() {
    if (life.running) return;
    life.running = true;
    life.timer = setInterval(tick, 30000);
    if (layoutObserver) observeLayouts();
    if (life.fit) window.addEventListener('resize', life.fit);
  }
  function lifecycleStop() {
    if (!life.running) return;
    life.running = false;
    clearInterval(life.timer); life.timer = null;
    clearTimeout(deadlineTimer); deadlineTimer = null;
    cancelRead();
    layoutObserver?.disconnect();
    if (life.fit) window.removeEventListener('resize', life.fit);
  }
  function onVisibility() {
    if (S.view === 'admin') { if (document.hidden) { adminAbort(); A.data = null; S.lastRender = ''; renderAdmin(); } else adminLoad(); return; }
    if (document.hidden) cancelRead(); else revalidate();
  }
  function onPageShow(e) { lifecycleStart(); if (e && e.persisted) revalidate(); }
  function onPageHide() { lifecycleStop(); }
  function onOnline() { if (life.running) revalidate(); }

  function init() {
    if (tg) {
      try {
        tg.ready();
        tg.expand();
        // «Графит» chrome colours from the CSS tokens: header and background
        // --surface-app, bottom bar --nav-bg.
        if (tg.isVersionAtLeast && tg.isVersionAtLeast('6.1')) {
          const appBg = cssToken('--surface-app', '#141414');
          try { tg.setHeaderColor(tg.isVersionAtLeast('6.9') ? appBg : 'bg_color'); } catch (_) { /* old client */ }
          try { if (typeof tg.setBackgroundColor === 'function') tg.setBackgroundColor(appBg); } catch (_) { /* old client */ }
          try { if (tg.isVersionAtLeast('7.10') && typeof tg.setBottomBarColor === 'function') tg.setBottomBarColor(cssToken('--nav-bg', '#191919')); } catch (_) { /* old client */ }
          tg.BackButton.onClick(onBack);
        }
        if (tg.isVersionAtLeast && tg.isVersionAtLeast('7.7') && tg.disableVerticalSwipes) tg.disableVerticalSwipes();
        tg.MainButton.onClick(onMain);
      } catch (e) { /* старый клиент Telegram */ }
    }
    if (!inTelegram) {
      // Bounded wait for a late bridge (no infinite spinner, no unsigned fallback),
      // only when something indicates a Telegram launch surface. A plain browser
      // gets the "open in Telegram" screen at once.
      const telegramHint = /tgWebApp/.test(location.hash || '') || !!window.TelegramWebviewProxy
        || !!(window.external && 'notify' in window.external) || window.parent !== window;
      if (telegramLaunchWithoutData()) { renderInlineLauncher(); return; }
      if (!telegramHint) { renderNoTelegram(); return; }
      renderConnecting();
      let waited = 0;
      const poll = setInterval(() => {
        waited += 250;
        if (!tg && window.Telegram && window.Telegram.WebApp) tg = window.Telegram.WebApp;
        initData = rawInitData(); inTelegram = !!initData;
        if (inTelegram) { clearInterval(poll); start(); }
        else if (waited >= 2500) { clearInterval(poll); if (telegramLaunchWithoutData()) renderInlineLauncher(); else renderNoTelegram(); }
      }, 250);
      return;
    }
    start();
  }
  function start() {
    reload(false);
    life.fit=()=>{fitActions();fitMatchGrids();};
    layoutObserver=typeof ResizeObserver==='function'?new ResizeObserver(life.fit):null;
    document.fonts?.ready.then(life.fit);
    window.addEventListener('popstate',()=>{if(S.view==='rules')onBack();});
    window.addEventListener('keydown', (e) => {
      if (S.dialog) {
        if (e.key === 'Escape') { e.preventDefault(); closeDialog(false); return; }
        if (e.key === 'Tab') {
          const items = [...($('confirmDialog')?.querySelectorAll('button:not([disabled])') || [])];
          if (items.length) { const i = items.indexOf(document.activeElement); items[e.shiftKey ? (i <= 0 ? items.length - 1 : i - 1) : (i + 1) % items.length].focus(); e.preventDefault(); }
        }
        return;
      }
      if (e.key === 'Escape' && ['rules', 'admin', 'diagnostics', 'about'].includes(S.view)) onBack();
      // 1.5.1 «Свой ник»: «Готово» on the keyboard saves, as the button does.
      if (e.key === 'Enter' && e.target && e.target.id === 'ratingNick') { e.preventDefault(); saveRatingName(); }
    });

    // Registered exactly once; pagehide/pageshow only stop/start timers.
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', onPageHide);
    window.addEventListener('pageshow', onPageShow);
    window.addEventListener('online', onOnline);
    lifecycleStart();
    // «Графит» is dark-only: Telegram's light theme does not switch the palette.
    if (document.documentElement?.dataset) document.documentElement.dataset.theme='dark';
    if(tg?.onEvent) {
      const viewport=()=>document.documentElement.style.setProperty('--tg-stable-height', (tg.viewportStableHeight || window.innerHeight)+'px');
      tg.onEvent('viewportChanged',viewport);
      viewport();
      // Bot API 8.0+: Mini App returned to foreground (minimized/background).
      try { if (tg.isVersionAtLeast?.('8.0')) tg.onEvent('activated', () => { if (life.running) revalidate(); }); } catch (_) {}
    }
  }

  init();
})();
