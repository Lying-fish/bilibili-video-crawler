/*
 * B站视频爬虫 · 网页版前端
 * ---------------------------------------------------------------
 * 纯原生 ES2020，无构建工具、无第三方依赖。
 * 代码按职责分层：常量 → 工具 → API → 状态 → 渲染 → 事件 → 轮询 → 启动
 *
 * 安全约定：
 *   - 所有来自接口的文本（标题 / UP主 / 简介 / 错误消息 / 路径等）
 *     一律通过 textContent 写入 DOM，绝不拼接 innerHTML。
 *   - innerHTML 仅用于本文件内定义的静态 SVG 占位图标。
 */
(() => {
  'use strict';

  /* ============================================================
   * 常量
   * ============================================================ */

  const POLL_ACTIVE_MS = 900; // 有活动任务时的轮询间隔（契约建议 800–1000ms）
  const POLL_IDLE_MS = 3000; // 无活动任务时的降频间隔
  const MAX_DOWNLOAD_BATCH = 50; // 单次批量下载上限（契约：1–50）
  const MAX_TOASTS = 5;
  const ACTIVE_STATUSES = new Set(['queued', 'downloading', 'postprocessing']);
  const FINISHED_STATUSES = new Set(['done', 'error', 'cancelled']);

  const LOGIN_POLL_MS = 1800; // 扫码登录状态轮询间隔（契约建议 1.5–2s）
  const LOGIN_QR_FALLBACK_TTL_MS = 180000; // 后端未返回 expires_in 时的二维码兜底有效期

  const STATUS_META = {
    queued: { label: '排队', cls: 'status-queued' },
    downloading: { label: '下载中', cls: 'status-downloading' },
    postprocessing: { label: '合并中', cls: 'status-postprocessing' },
    done: { label: '完成', cls: 'status-done' },
    error: { label: '失败', cls: 'status-error' },
    cancelled: { label: '已取消', cls: 'status-cancelled' },
  };

  // 契约要求的 resolution 映射
  const RESOLUTION_OPTIONS = [
    { value: 1080, label: '1080p（默认）' },
    { value: 2160, label: '4K 2160p' },
    { value: 4320, label: '8K 4320p' },
    { value: 9999, label: '最高可用' },
    { value: 720, label: '720p' },
    { value: 480, label: '480p' },
    { value: 0, label: '仅音频' },
  ];
  const RESOLUTION_VALUES = RESOLUTION_OPTIONS.map((item) => item.value);

  const ORDER_OPTIONS = [
    { value: 'totalrank', label: '综合排序' },
    { value: 'click', label: '最多播放' },
    { value: 'pubdate', label: '最新发布' },
    { value: 'stow', label: '最多收藏' },
    { value: 'dm', label: '最多弹幕' },
  ];

  // B 站排行榜分区 rid（0=全站）
  const RANK_RID_OPTIONS = [
    { value: 0, label: '全站' },
    { value: 1, label: '动画' },
    { value: 3, label: '音乐' },
    { value: 4, label: '游戏' },
    { value: 36, label: '科技' },
    { value: 160, label: '生活' },
    { value: 181, label: '影视' },
    { value: 119, label: '鬼畜' },
    { value: 129, label: '舞蹈' },
    { value: 155, label: '时尚' },
    { value: 5, label: '娱乐' },
    { value: 188, label: '数码' },
    { value: 223, label: '汽车' },
    { value: 234, label: '运动' },
  ];

  const SEARCH_PAGE_OPTIONS = [1, 2, 3, 4, 5].map((value) => ({ value, label: `${value} 页` }));
  const UP_PAGE_OPTIONS = [1, 2, 3, 5, 10].map((value) => ({ value, label: `${value} 页` }));
  const POPULAR_PAGE_OPTIONS = [1, 2, 3].map((value) => ({ value, label: `${value} 页` }));
  const CONCURRENCY_OPTIONS = [1, 2, 3, 4, 5, 6, 7, 8].map((value) => ({ value, label: `${value} 个` }));

  const FALLBACK_CONFIG = {
    download_dir: '',
    cookie: '',
    sessdata: '',
    has_cookie: false,
    has_sessdata: false,
    quality: 'best',
    resolution: 1080,
    dolby: false,
    concurrency: 3,
    default_download_dir: '',
    ffmpeg: true,
    download_dir_exists: true,
    download_dir_writable: true,
  };

  // 静态占位图标（非用户数据）
  const FALLBACK_COVER_SVG = [
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"',
    ' stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">',
    '<rect x="3" y="5" width="18" height="14" rx="2.5"></rect>',
    '<path d="m10 9.5 4.5 2.5L10 14.5z" fill="currentColor" stroke="none"></path>',
    '</svg>',
  ].join('');

  /* ============================================================
   * 通用工具
   * ============================================================ */

  /** 通过 id 取元素 */
  function byId(id) {
    return document.getElementById(id);
  }

  /**
   * 极简 DOM 构建器。
   * props 支持：class / text / html / attrs / dataset / on / 其余属性
   * 注意：html 仅用于本文件内置静态图标。
   */
  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    const { attrs, dataset, on, class: className, text, html, ...rest } = props;

    if (className) node.className = className;

    if (attrs) {
      for (const [name, value] of Object.entries(attrs)) {
        if (value === null || value === undefined || value === false) continue;
        node.setAttribute(name, value === true ? '' : String(value));
      }
    }

    if (dataset) {
      for (const [name, value] of Object.entries(dataset)) {
        if (value === null || value === undefined) continue;
        node.dataset[name] = String(value);
      }
    }

    if (on) {
      for (const [eventName, handler] of Object.entries(on)) {
        if (typeof handler === 'function') node.addEventListener(eventName, handler);
      }
    }

    if (text !== undefined && text !== null) node.textContent = String(text);
    if (html !== undefined) node.innerHTML = html;

    for (const [name, value] of Object.entries(rest)) {
      if (value === null || value === undefined) continue;
      if (name === 'hidden' && !value) continue;
      if (name in node) {
        try {
          node[name] = value;
        } catch (error) {
          node.setAttribute(name, value === true ? '' : String(value));
        }
      } else {
        node.setAttribute(name, value === true ? '' : String(value));
      }
    }

    appendChildren(node, children);
    return node;
  }

  function appendChildren(node, children) {
    for (const child of children) {
      if (child === null || child === undefined || child === false || child === '') continue;
      if (Array.isArray(child)) {
        appendChildren(node, child);
        continue;
      }
      node.append(child && child.nodeType ? child : document.createTextNode(String(child)));
    }
  }

  function clearNode(node) {
    if (node) node.replaceChildren();
  }

  function setText(node, text) {
    if (node) node.textContent = text === undefined || text === null ? '' : String(text);
  }

  function pad2(value) {
    return String(value).padStart(2, '0');
  }

  /** 秒 → mm:ss / h:mm:ss */
  function formatDuration(seconds) {
    const total = Math.round(Number(seconds));
    if (!Number.isFinite(total) || total <= 0) return '--:--';
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    return hours > 0 ? `${hours}:${pad2(minutes)}:${pad2(secs)}` : `${pad2(minutes)}:${pad2(secs)}`;
  }

  function trimFixed(value, digits) {
    return Number(value).toFixed(digits).replace(/\.0+$/, '').replace(/(\.\d*?)0+$/, '$1');
  }

  /** 数字 → 万 / 亿 格式化 */
  function formatCount(value) {
    const num = Number(value);
    if (!Number.isFinite(num) || num < 0) return '--';
    if (num >= 100000000) return `${trimFixed(num / 100000000, 1)}亿`;
    if (num >= 10000) return `${trimFixed(num / 10000, 1)}万`;
    return String(Math.round(num));
  }

  /** Unix 秒 → YYYY-MM-DD */
  function formatDate(timestamp) {
    const seconds = Number(timestamp);
    if (!Number.isFinite(seconds) || seconds <= 0) return '--';
    const date = new Date(seconds * 1000);
    if (Number.isNaN(date.getTime())) return '--';
    return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  }

  /** 字节数 → 可读字符串 */
  function formatBytes(bytes) {
    const num = Number(bytes);
    if (!Number.isFinite(num) || num <= 0) return '';
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let value = num;
    let unitIndex = 0;
    while (value >= 1024 && unitIndex < units.length - 1) {
      value /= 1024;
      unitIndex += 1;
    }
    const display = unitIndex === 0 || value >= 100 ? Math.round(value) : value.toFixed(1);
    return `${display} ${units[unitIndex]}`;
  }

  function formatBytesPair(downloaded, total) {
    const totalNum = Number(total);
    if (!Number.isFinite(totalNum) || totalNum <= 0) return '';
    const downloadedText = formatBytes(downloaded) || '0 B';
    return `${downloadedText} / ${formatBytes(totalNum)}`;
  }

  function clampPercent(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return 0;
    return Math.max(0, Math.min(100, num));
  }

  function isValidResolution(value) {
    return RESOLUTION_VALUES.includes(Number(value));
  }

  function normalizeConcurrency(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return 3;
    return Math.max(1, Math.min(8, Math.round(num)));
  }

  function isPlainObject(value) {
    return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
  }

  /** 封面统一走本地代理；协议相对地址（// 开头）原样编码传参 */
  function coverUrl(cover) {
    const raw = typeof cover === 'string' ? cover.trim() : '';
    if (!raw) return '';
    return `/api/cover?url=${encodeURIComponent(raw)}`;
  }

  function buildCoverThumb(cover, extraClass) {
    const className = `cover-thumb ${extraClass || ''}`.trim();
    const wrap = el('div', { class: className });
    wrap.appendChild(el('span', { class: 'cover-fallback', html: FALLBACK_COVER_SVG }));

    const src = coverUrl(cover);
    if (src) {
      const img = el('img', {
        attrs: { alt: '', loading: 'lazy', referrerpolicy: 'no-referrer', src },
      });
      // 加载失败：移除 img，露出底层占位块
      img.addEventListener('error', () => img.remove(), { once: true });
      wrap.appendChild(img);
    }
    return wrap;
  }

  function videoKey(video) {
    if (!video) return '';
    return video.bvid || video.url || '';
  }

  /** 没有 BV 号也没有链接的条目无法定位视频，直接丢弃（B 站搜索偶尔会返回此类结果） */
  function isUsableVideo(video) {
    return isPlainObject(video) && Boolean(video.bvid || video.url);
  }

  function prepareVideoList(videos) {
    return (Array.isArray(videos) ? videos : []).filter(isUsableVideo);
  }

  /** 详情页跳转链接：优先用接口返回的 url，否则由 BV 号拼接 */
  function resolveVideoUrl(video) {
    if (!video) return '';
    if (video.url) return video.url;
    if (video.bvid) return `https://www.bilibili.com/video/${video.bvid}`;
    return '';
  }

  function isActiveTask(task) {
    return Boolean(task) && ACTIVE_STATUSES.has(task.status);
  }

  function statusMeta(status) {
    return STATUS_META[status] || { label: status || '未知', cls: 'status-cancelled' };
  }

  /** DownloadTask 新增的 warning 字段（可能为 null / 缺省）→ 去空白后的展示文案 */
  function normalizeTaskWarning(task) {
    if (!task || typeof task.warning !== 'string') return '';
    return task.warning.trim();
  }

  /** 组合错误前缀；后端错误消息通常已带中文上下文，避免出现「xx失败：xx失败：」重复 */
  function errorMessage(error, prefix) {
    const raw = error && error.message ? String(error.message).trim() : '';
    const message = raw || '未知错误';
    if (!prefix) return message;
    if (message.startsWith(prefix)) return message;
    return `${prefix}：${message}`;
  }

  /** 按钮 loading 态：防重复点击 */
  async function withButtonLoading(button, task) {
    if (!button) return task();
    if (button.dataset.busy === '1') return undefined;
    button.dataset.busy = '1';
    const wasDisabled = button.disabled;
    button.disabled = true;
    button.classList.add('is-loading');
    try {
      return await task();
    } finally {
      delete button.dataset.busy;
      button.disabled = wasDisabled;
      button.classList.remove('is-loading');
    }
  }

  async function copyText(text, successMessage = '已复制到剪贴板') {
    const value = typeof text === 'string' ? text : '';
    if (!value) {
      toast('没有可复制的内容', 'warn');
      return false;
    }

    // 优先使用异步剪贴板 API；被浏览器拒绝（权限/焦点等原因）时降级到 execCommand
    const clipboardApi = navigator.clipboard && window.isSecureContext ? navigator.clipboard : null;
    if (clipboardApi) {
      try {
        await clipboardApi.writeText(value);
        toast(successMessage, 'success');
        return true;
      } catch (error) {
        /* 继续走降级方案 */
      }
    }

    try {
      const helper = document.createElement('textarea');
      helper.value = value;
      helper.setAttribute('readonly', '');
      helper.style.position = 'fixed';
      helper.style.top = '-1000px';
      helper.style.opacity = '0';
      document.body.appendChild(helper);
      helper.focus();
      helper.select();
      const copied = document.execCommand('copy');
      helper.remove();
      if (!copied) throw new Error('execCommand copy failed');
      toast(successMessage, 'success');
      return true;
    } catch (error) {
      toast('复制失败，请手动选中文本后复制', 'error');
      return false;
    }
  }

  /* ============================================================
   * API 层：统一封装 fetch，处理 {ok,data} / {ok:false,error} / 非 JSON
   * ============================================================ */

  class ApiError extends Error {
    constructor(message, status = 0) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
    }
  }

  const api = {
    async request(path, options = {}) {
      const { method = 'GET', body } = options;
      const init = {
        method,
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      };
      if (body !== undefined) {
        init.headers['Content-Type'] = 'application/json; charset=utf-8';
        init.body = JSON.stringify(body);
      }

      let response;
      try {
        response = await fetch(path, init);
      } catch (error) {
        throw new ApiError('无法连接到本地服务，请确认已在项目目录运行 web_app.py', 0);
      }

      const contentType = (response.headers.get('content-type') || '').toLowerCase();
      let payload = null;

      if (contentType.includes('application/json')) {
        try {
          payload = await response.json();
        } catch (error) {
          throw new ApiError('服务器返回的 JSON 无法解析', response.status);
        }
      } else {
        let text = '';
        try {
          text = await response.text();
        } catch (error) {
          text = '';
        }
        const trimmed = text.trim();
        if (!response.ok) {
          throw new ApiError(trimmed || `请求失败（HTTP ${response.status}）`, response.status);
        }
        throw new ApiError('服务器返回了非 JSON 响应，请检查后端服务版本', response.status);
      }

      if (payload && payload.ok === true) return payload.data;

      const message =
        payload && typeof payload.error === 'string' && payload.error.trim()
          ? payload.error.trim()
          : `请求失败（HTTP ${response.status}）`;
      throw new ApiError(message, response.status);
    },

    health: () => api.request('/api/health'),
    getConfig: () => api.request('/api/config'),
    saveConfig: (payload) => api.request('/api/config', { method: 'POST', body: payload }),

    search: (payload) => api.request('/api/search', { method: 'POST', body: payload }),
    upVideos: (payload) => api.request('/api/up_videos', { method: 'POST', body: payload }),
    popular: (payload) => api.request('/api/popular', { method: 'POST', body: payload }),
    ranking: (payload) => api.request('/api/ranking', { method: 'POST', body: payload }),
    videoInfo: (payload) => api.request('/api/video_info', { method: 'POST', body: payload }),
    audioFormats: (payload) => api.request('/api/audio_formats', { method: 'POST', body: payload }),

    createDownloads: (payload) => api.request('/api/downloads', { method: 'POST', body: payload }),
    getDownloads: () => api.request('/api/downloads'),
    cancelDownload: (id) =>
      api.request(`/api/downloads/${encodeURIComponent(id)}/cancel`, { method: 'POST', body: {} }),
    retryDownload: (id) =>
      api.request(`/api/downloads/${encodeURIComponent(id)}/retry`, { method: 'POST', body: {} }),
    removeDownload: (id) =>
      api.request(`/api/downloads/${encodeURIComponent(id)}/remove`, { method: 'POST', body: {} }),
    clearDownloads: () => api.request('/api/downloads/clear', { method: 'POST', body: {} }),
    reveal: (path) => api.request('/api/reveal', { method: 'POST', body: { path } }),

    // 扫码登录
    loginQrcode: () => api.request('/api/login/qrcode', { method: 'POST', body: {} }),
    loginStatus: (sessionId) =>
      api.request(`/api/login/status?session=${encodeURIComponent(sessionId)}`),
    loginAccount: () => api.request('/api/login/account'),
    loginLogout: () => api.request('/api/login/logout', { method: 'POST', body: {} }),
  };

  /* ============================================================
   * 应用状态
   * ============================================================ */

  const dom = {};
  let domReady = false;

  const state = {
    config: Object.assign({}, FALLBACK_CONFIG),
    health: null,
    serverOk: null,

    view: 'search',
    videos: [],
    videoMap: new Map(),
    selected: new Map(),
    resultsLoaded: false,
    resultsLoading: false,
    resultsLabel: '搜索结果',
    resultsMetaText: '输入关键词开始搜索',
    resultsStateText: '输入关键词后按回车开始搜索',

    tasks: [],
    summary: null,
    queueSummaryKey: '',
    taskEls: new Map(),
    taskOrderKey: '',
    warnedTaskIds: new Set(),

    queueCollapsed: false,
    pollTimer: null,
    pollBusy: false,
    pollAgain: false,

    detailVideo: null,
    audioRequestSeq: 0,
    audioCache: new Map(),

    settingsDirty: false,
    lastFocused: null,
    modalStack: [],

    login: {
      sessionId: '',
      status: 'idle', // idle | loading | waiting | scanned | success | expired | error
      message: '',
      hint: '',
      expiresAt: 0,
      qrLoading: false,
      qrRequestSeq: 0,
      pollTimer: null,
      pollBusy: false,
      countdownTimer: null,
      loggedIn: false,
      account: null,
      accountLoading: false,
      accountLoaded: false,
      loggingOut: false,
    },
  };

  /* ============================================================
   * DOM 缓存 & 初始化
   * ============================================================ */

  function cacheDom() {
    const ids = [
      // 顶栏
      'nav',
      'server-status',
      'server-status-text',
      'btn-settings',
      // 各视图表单
      'search-form',
      'search-keyword',
      'search-pages',
      'search-order',
      'search-submit',
      'up-form',
      'up-input',
      'up-pages',
      'up-submit',
      'popular-form',
      'popular-pages',
      'popular-submit',
      'ranking-form',
      'rank-rid',
      'ranking-submit',
      'single-form',
      'single-input',
      'single-submit',
      // 下载选项
      'opt-resolution',
      'opt-dolby',
      'dolby-note',
      'opt-dir',
      'btn-restore-dir',
      'btn-open-settings',
      'download-hint',
      'dolby-login-hint',
      // 结果
      'results-title',
      'results-meta',
      'selection-count',
      'btn-download-selected',
      'results-loading',
      'results-loading-text',
      'video-table',
      'select-all',
      'results-body',
      'results-state',
      'results-state-text',
      // 下载队列
      'queue-panel',
      'queue-total',
      'btn-export',
      'btn-clear-done',
      'btn-queue-toggle',
      'queue-summary',
      'queue-list',
      'queue-empty',
      // 详情弹窗
      'detail-modal',
      'detail-bv-badge',
      'detail-cover',
      'detail-video-title',
      'detail-owner',
      'detail-pubdate',
      'detail-duration',
      'detail-stats',
      'detail-bvid',
      'btn-copy-bvid',
      'detail-link',
      'btn-detail-download',
      'detail-desc',
      'audio-status',
      'btn-audio-retry',
      'audio-body',
      // 设置弹窗
      'settings-modal',
      'settings-form',
      'settings-dir',
      'btn-settings-restore-dir',
      'settings-dir-hint',
      'settings-cookie',
      'settings-sessdata',
      'settings-concurrency',
      'settings-resolution',
      'settings-dolby',
      'settings-dolby-hint',
      'settings-ffmpeg',
      'settings-dir-state',
      'settings-version',
      'btn-save-settings',
      // B站账号（设置弹窗内）
      'auth-badge',
      'auth-dot',
      'auth-status-text',
      'auth-status-hint',
      'btn-login-qr',
      'btn-logout',
      'advanced-auth',
      // 扫码登录弹窗
      'login-modal',
      'login-qr-wrap',
      'login-qr',
      'login-qr-placeholder',
      'login-qr-spinner',
      'login-qr-placeholder-text',
      'login-qr-expired',
      'login-status-text',
      'login-hint',
      'btn-login-refresh',
      // toast
      'toasts',
    ];

    const camel = (id) => id.replace(/-([a-z0-9])/g, (match, char) => char.toUpperCase());
    for (const id of ids) {
      const node = byId(id);
      if (node) dom[camel(id)] = node;
    }

    dom.navButtons = Array.from(document.querySelectorAll('.nav-btn'));
    dom.viewPanels = Array.from(document.querySelectorAll('.view-panel'));
    dom.modals = Array.from(document.querySelectorAll('.modal'));
    domReady = true;
  }

  function populateSelects() {
    fillSelect(dom.searchPages, SEARCH_PAGE_OPTIONS, 1);
    fillSelect(dom.searchOrder, ORDER_OPTIONS, 'totalrank');
    fillSelect(dom.upPages, UP_PAGE_OPTIONS, 3);
    fillSelect(dom.popularPages, POPULAR_PAGE_OPTIONS, 1);
    fillSelect(dom.rankRid, RANK_RID_OPTIONS, 0);
    fillSelect(dom.optResolution, RESOLUTION_OPTIONS, 1080);
    fillSelect(dom.settingsResolution, RESOLUTION_OPTIONS, 1080);
    fillSelect(dom.settingsConcurrency, CONCURRENCY_OPTIONS, 3);
  }

  function fillSelect(select, options, selectedValue) {
    if (!select) return;
    clearNode(select);
    for (const option of options) {
      select.appendChild(el('option', { value: String(option.value), text: option.label }));
    }
    if (selectedValue !== undefined && selectedValue !== null) {
      select.value = String(selectedValue);
    }
  }

  /* ============================================================
   * 渲染层
   * ============================================================ */

  function setServerStatus(ok, text) {
    state.serverOk = ok;
    if (!dom.serverStatus || !dom.serverStatusText) return;
    dom.serverStatus.classList.toggle('is-ok', ok === true);
    dom.serverStatus.classList.toggle('is-bad', ok === false);
    if (text) {
      dom.serverStatusText.textContent = text;
      return;
    }
    if (ok) {
      const ffmpegBroken = state.health && state.health.ffmpeg === false;
      dom.serverStatusText.textContent = ffmpegBroken ? '服务正常 · 无 ffmpeg' : '服务正常';
    } else {
      dom.serverStatusText.textContent = '服务未连接';
    }
  }

  function applyConfig(config) {
    state.config = Object.assign({}, FALLBACK_CONFIG, isPlainObject(config) ? config : {});
    const cfg = state.config;

    if (dom.optResolution) {
      dom.optResolution.value = String(isValidResolution(cfg.resolution) ? Number(cfg.resolution) : 1080);
    }
    if (dom.optDir) dom.optDir.value = cfg.download_dir || '';

    const ffmpegOk = cfg.ffmpeg !== false;
    if (dom.optDolby) {
      dom.optDolby.disabled = !ffmpegOk;
      dom.optDolby.checked = Boolean(cfg.dolby) && ffmpegOk;
    }
    if (dom.dolbyNote) dom.dolbyNote.textContent = ffmpegOk ? '' : '需 ffmpeg';

    const hints = [];
    if (!ffmpegOk) {
      hints.push('未检测到 ffmpeg：杜比全景声不可用，高清视频可能无法合并音视频。');
    }
    if (cfg.download_dir_exists === false) {
      hints.push('下载目录不存在，下载可能失败，请在「设置」中修改。');
    } else if (cfg.download_dir_writable === false) {
      hints.push('下载目录不可写，请在「设置」中修改。');
    }
    if (dom.downloadHint) {
      dom.downloadHint.textContent = hints.join(' ');
      dom.downloadHint.hidden = hints.length === 0;
    }

    // 未登录时在杜比选项旁提示会自动回退标准音频
    renderDolbyLoginHint();

    // 设置弹窗正在编辑时不覆盖用户输入
    if (dom.settingsModal && dom.settingsModal.classList.contains('open') && !state.settingsDirty) {
      fillSettingsForm(cfg);
    }
  }

  function fillSettingsForm(config) {
    const cfg = isPlainObject(config) ? config : {};
    const ffmpegOk = cfg.ffmpeg !== false;

    if (dom.settingsDir) dom.settingsDir.value = cfg.download_dir || '';
    // Cookie 是只写字段：后端不再回显明文，输入框保持为空表示「不修改」。
    if (dom.settingsCookie) {
      dom.settingsCookie.value = '';
      dom.settingsCookie.placeholder = cfg.has_cookie
        ? '已保存 Cookie（留空保持不变；填写新值将覆盖）'
        : 'SESSDATA=xxx; bili_jct=xxx; ...';
    }
    if (dom.settingsSessdata) {
      dom.settingsSessdata.value = '';
      dom.settingsSessdata.placeholder = cfg.has_sessdata
        ? '已保存 SESSDATA（留空保持不变；填写新值将覆盖）'
        : '仅填写 SESSDATA 的值即可';
    }
    if (dom.settingsConcurrency) {
      dom.settingsConcurrency.value = String(normalizeConcurrency(cfg.concurrency));
    }
    if (dom.settingsResolution) {
      dom.settingsResolution.value = String(isValidResolution(cfg.resolution) ? Number(cfg.resolution) : 1080);
    }
    if (dom.settingsDolby) {
      dom.settingsDolby.checked = Boolean(cfg.dolby) && ffmpegOk;
      dom.settingsDolby.disabled = !ffmpegOk;
    }
    if (dom.settingsDolbyHint) {
      dom.settingsDolbyHint.textContent = ffmpegOk ? '' : '未检测到 ffmpeg，暂不可用';
    }
    if (dom.settingsFfmpeg) {
      dom.settingsFfmpeg.textContent = ffmpegOk ? '可用' : '未检测到';
      dom.settingsFfmpeg.className = ffmpegOk ? 'is-good' : 'is-bad';
    }
    if (dom.settingsDirState) {
      let text = '未设置';
      let cls = '';
      if (cfg.download_dir_exists === false) {
        text = '不存在';
        cls = 'is-bad';
      } else if (cfg.download_dir_writable === false) {
        text = '不可写';
        cls = 'is-bad';
      } else if (cfg.download_dir) {
        text = '可写';
        cls = 'is-good';
      }
      dom.settingsDirState.textContent = text;
      dom.settingsDirState.className = cls;
    }
    if (dom.settingsVersion) {
      dom.settingsVersion.textContent =
        state.health && state.health.version ? String(state.health.version) : '--';
    }
    if (dom.settingsDirHint) {
      dom.settingsDirHint.textContent = cfg.default_download_dir
        ? `系统默认目录：${cfg.default_download_dir}`
        : '';
    }
  }

  /* ---------- 结果表格渲染 ---------- */

  function renderResults() {
    if (!domReady) return;
    const videos = Array.isArray(state.videos) ? state.videos : [];
    const selected = state.selected;
    setText(dom.resultsTitle, state.resultsLabel);
    setText(dom.resultsMeta, state.resultsMetaText);

    if (dom.videoTable) dom.videoTable.hidden = videos.length === 0;
    if (dom.resultsState) dom.resultsState.hidden = videos.length > 0 || state.resultsLoading;
    if (dom.resultsLoading) dom.resultsLoading.hidden = !state.resultsLoading;
    setText(dom.resultsStateText, state.resultsStateText);

    if (dom.resultsBody) {
      clearNode(dom.resultsBody);
      if (videos.length > 0) {
        const fragment = document.createDocumentFragment();
        for (const video of videos) {
          fragment.appendChild(buildVideoRow(video, selected.has(videoKey(video))));
        }
        dom.resultsBody.appendChild(fragment);
      }
    }

    updateSelectionUI();
  }

  function buildVideoRow(video, isSelected) {
    const key = videoKey(video);
    const bvid = video.bvid || '';

    const checkbox = el('input', {
      type: 'checkbox',
      class: 'row-check',
      checked: isSelected,
      dataset: { key },
      attrs: { 'aria-label': `选择 ${video.title || bvid || '视频'}` },
    });

    const titleButton = el('button', {
      type: 'button',
      class: 'link-title',
      text: video.title || '（无标题）',
      dataset: { action: 'detail', key },
      attrs: { title: video.title || '' },
    });

    const subParts = [bvid, video.owner_name].filter(Boolean);
    const subText = subParts.join(' · ');

    const row = el(
      'tr',
      { class: isSelected ? 'is-selected' : '', dataset: { key } },
      el('td', { class: 'col-check' }, checkbox),
      el('td', { class: 'col-cover' }, buildCoverThumb(video.cover)),
      el(
        'td',
        { class: 'col-title' },
        el(
          'div',
          { class: 'title-wrap' },
          titleButton,
          subText ? el('span', { class: 'video-sub', text: subText }) : null
        )
      ),
      el('td', { class: 'col-owner cell-muted', text: video.owner_name || '未知UP主' }),
      el('td', { class: 'col-duration cell-muted', text: formatDuration(video.duration) }),
      el('td', { class: 'col-views cell-muted', text: formatCount(video.view) }),
      el('td', { class: 'col-pubdate cell-muted', text: formatDate(video.pubdate) }),
      el(
        'td',
        { class: 'col-actions' },
        el(
          'div',
          { class: 'row-actions' },
          el('button', {
            type: 'button',
            class: 'btn btn-ghost btn-xs',
            text: '详情',
            dataset: { action: 'detail', key },
          }),
          el('button', {
            type: 'button',
            class: 'btn btn-primary btn-xs',
            text: '下载',
            dataset: { action: 'download', key },
          })
        )
      )
    );
    return row;
  }

  function updateSelectionUI() {
    if (!domReady) return;
    const total = state.videos.length;
    const count = state.selected.size;

    setText(dom.selectionCount, total === 0 ? '已选 0 项' : `已选 ${count} / ${total} 项`);
    if (dom.btnDownloadSelected) {
      dom.btnDownloadSelected.disabled = count === 0 || state.resultsLoading;
    }
    if (dom.selectAll) {
      dom.selectAll.disabled = total === 0;
      dom.selectAll.checked = total > 0 && count === total;
      dom.selectAll.indeterminate = count > 0 && count < total;
    }
  }

  function setResultsLoading(loading, text) {
    state.resultsLoading = Boolean(loading);
    if (text && dom.resultsLoadingText) dom.resultsLoadingText.textContent = text;
    renderResults();
  }

  function applyVideos(videos, options = {}) {
    const list = prepareVideoList(videos);
    state.videos = list;
    state.videoMap = new Map();
    for (const video of list) {
      const key = videoKey(video);
      if (key) state.videoMap.set(key, video);
    }
    state.selected.clear();
    state.resultsLoaded = true;
    if (options.label) state.resultsLabel = options.label;
    state.resultsMetaText =
      options.meta || (list.length > 0 ? `共 ${list.length} 个视频` : '没有找到视频');
    state.resultsStateText = options.emptyText || '没有找到相关视频';
    renderResults();
  }

  function showResultsError(message, label) {
    state.videos = [];
    state.videoMap = new Map();
    state.selected.clear();
    state.resultsLoaded = false;
    if (label) state.resultsLabel = label;
    state.resultsMetaText = '加载失败';
    state.resultsStateText = message;
    renderResults();
  }

  function clearSelection() {
    state.selected.clear();
    if (dom.resultsBody) {
      for (const checkbox of dom.resultsBody.querySelectorAll('input.row-check')) checkbox.checked = false;
      for (const row of dom.resultsBody.querySelectorAll('tr')) row.classList.remove('is-selected');
    }
    updateSelectionUI();
  }

  /* ---------- 下载队列渲染 ---------- */

  function getSummaryTotal() {
    const summary = state.summary;
    if (summary && Number.isFinite(Number(summary.total))) return Number(summary.total);
    return state.tasks.length;
  }

  function renderQueueSummary() {
    if (!domReady || !dom.queueSummary) return;
    const summary = state.summary;
    if (!summary) {
      if (state.queueSummaryKey !== '') {
        clearNode(dom.queueSummary);
        state.queueSummaryKey = '';
      }
      return;
    }
    const summaryKey = [
      summary.downloading, summary.queued, summary.postprocessing,
      summary.done, summary.error, summary.cancelled, summary.total,
    ].map((value) => Number(value || 0)).join(',');
    // 0.9s 轮询时大多数快照的汇总计数没变，不重复重建这一排 chip。
    if (summaryKey === state.queueSummaryKey) return;
    state.queueSummaryKey = summaryKey;
    clearNode(dom.queueSummary);

    const items = [
      { key: 'downloading', label: '下载中', cls: 'chip-active' },
      { key: 'queued', label: '排队', cls: '' },
      { key: 'postprocessing', label: '合并中', cls: 'chip-active' },
      { key: 'done', label: '完成', cls: 'chip-done' },
      { key: 'error', label: '失败', cls: 'chip-error' },
      { key: 'cancelled', label: '已取消', cls: '' },
    ];
    for (const item of items) {
      const count = Number(summary[item.key] || 0);
      if (!count) continue;
      dom.queueSummary.appendChild(
        el(
          'span',
          { class: `summary-chip ${item.cls}`.trim() },
          `${item.label} `,
          el('strong', { text: String(count) })
        )
      );
    }
    dom.queueSummary.appendChild(
      el('span', { class: 'summary-chip' }, '共 ', el('strong', { text: String(getSummaryTotal()) }), ' 个')
    );
  }

  function renderQueue() {
    if (!domReady || !dom.queueList) return;
    const tasks = (Array.isArray(state.tasks) ? state.tasks : []).filter((task) => task && task.id);
    const seen = new Set();

    for (const task of tasks) {
      seen.add(task.id);
      let card = state.taskEls.get(task.id);
      if (!card) {
        card = buildTaskCard(task);
        state.taskEls.set(task.id, card);
        dom.queueList.appendChild(card);
      }
      updateTaskCard(card, task);
    }

    for (const [id, card] of Array.from(state.taskEls.entries())) {
      if (seen.has(id)) continue;
      card.remove();
      state.taskEls.delete(id);
    }

    // 任务顺序变化时重排（后端新任务在前）
    const orderKey = tasks.map((task) => task.id).join(',');
    if (orderKey !== state.taskOrderKey) {
      for (const task of tasks) {
        const card = state.taskEls.get(task.id);
        if (card) dom.queueList.appendChild(card);
      }
      state.taskOrderKey = orderKey;
    }

    if (dom.queueEmpty) dom.queueEmpty.hidden = tasks.length > 0;
    setText(dom.queueTotal, String(getSummaryTotal()));
    if (dom.btnClearDone) {
      dom.btnClearDone.disabled = !tasks.some((task) => FINISHED_STATUSES.has(task.status));
    }
    renderQueueSummary();
  }

  function buildTaskCard(task) {
    const title = el('span', { class: 'task-title' });
    const badge = el('span', { class: 'status-badge' });
    const progressBar = el('div', { class: 'task-progress-bar' });
    const percent = el('span', { class: 'task-percent' });
    const speed = el('span', { class: 'task-speed' });
    const eta = el('span', { class: 'task-eta' });
    const bytes = el('span', { class: 'task-bytes' });
    const result = el('div', { class: 'task-result', hidden: true });
    const warningText = el('span', { class: 'task-warning-text' });
    const warning = el(
      'div',
      { class: 'task-warning', hidden: true },
      el('span', { class: 'task-warning-icon', text: '⚠', attrs: { 'aria-hidden': 'true' } }),
      warningText
    );
    const actions = el('div', { class: 'task-actions' });

    const card = el(
      'article',
      { class: 'task-card', dataset: { id: task.id, status: task.status || '' } },
      buildCoverThumb(task.cover, 'task-cover'),
      el(
        'div',
        { class: 'task-main' },
        el('div', { class: 'task-top' }, title, badge),
        el('div', { class: 'task-progress' }, progressBar),
        el('div', { class: 'task-meta' }, percent, speed, eta, bytes),
        result,
        warning,
        actions
      )
    );

    card._taskRefs = { title, badge, progressBar, percent, speed, eta, bytes, result, warning, warningText, actions };
    card._taskRenderKey = '';
    return card;
  }

  function updateTaskCard(card, task) {
    const refs = card._taskRefs;
    if (!refs) return;
    const previousStatus = card.dataset.status || '';
    const status = STATUS_META[task.status] ? task.status : 'cancelled';
    const meta = statusMeta(task.status);
    const percent = clampPercent(task.percent);
    const warningText = normalizeTaskWarning(task);
    const signature = [
      status, task.title || task.bvid || task.url || '', task.percent || 0,
      task.speed || '', task.eta || '', task.downloaded || 0, task.total_bytes || 0,
      warningText, task.path || '', task.error || '',
    ].join('\u0001');
    // 每 0.9s 的轮询会拿到整份任务快照；字段没变的卡片不做任何 DOM 写入。
    if (card._taskSignature === signature) return;
    card._taskSignature = signature;

    card.dataset.status = status;
    refs.title.textContent = task.title || task.bvid || task.url || '未命名任务';
    refs.title.setAttribute('title', refs.title.textContent);
    refs.badge.className = `status-badge ${meta.cls}`;
    refs.badge.textContent = meta.label;
    refs.progressBar.style.width = `${status === 'done' ? 100 : percent}%`;
    refs.percent.textContent = `${percent.toFixed(1)}%`;
    refs.speed.textContent = task.speed || '';
    refs.eta.textContent = task.eta ? `剩余 ${task.eta}` : '';
    refs.bytes.textContent = formatBytesPair(task.downloaded, task.total_bytes);

    // 后端警告（如杜比全景声回退）：橙色提示行，非错误样式；null / 缺省时完全隐藏
    if (refs.warning && refs.warningText) {
      refs.warning.hidden = !warningText;
      refs.warningText.textContent = warningText;
      if (warningText) refs.warning.setAttribute('title', warningText);
      else refs.warning.removeAttribute('title');
    }
    // 任务完成时对 warning 仅 toast 一次（页面加载时已存在的历史任务不弹）
    if (
      warningText &&
      status === 'done' &&
      previousStatus &&
      previousStatus !== 'done' &&
      !state.warnedTaskIds.has(task.id)
    ) {
      state.warnedTaskIds.add(task.id);
      toast(warningText, 'warn', 6500);
    }

    // 结果区 / 操作按钮只在状态、路径、错误变化时重建
    const renderKey = [status, task.path || '', task.error || '', task.title || ''].join('|');
    if (card._taskRenderKey !== renderKey) {
      card._taskRenderKey = renderKey;
      renderTaskResult(refs.result, task, status);
      renderTaskActions(refs.actions, task, status);
    }
  }

  function renderTaskResult(container, task, status) {
    clearNode(container);
    container.hidden = true;
    if (status === 'done') {
      const path = task.path || '';
      if (path) {
        container.hidden = false;
        container.className = 'task-result task-path';
        container.textContent = path;
        container.setAttribute('title', path);
      }
      return;
    }
    if (status === 'error') {
      container.hidden = false;
      container.className = 'task-result task-error';
      container.textContent = task.error || '下载失败（未知错误）';
      return;
    }
    if (status === 'cancelled') {
      container.hidden = false;
      container.className = 'task-result task-cancelled-text';
      container.textContent = '任务已取消';
      return;
    }
    container.className = 'task-result';
  }

  function renderTaskActions(container, task, status) {
    clearNode(container);

    const makeButton = (action, label, cls) =>
      el('button', {
        type: 'button',
        class: `btn btn-xs ${cls}`.trim(),
        text: label,
        dataset: { action, id: task.id },
      });

    if (ACTIVE_STATUSES.has(status)) {
      container.appendChild(makeButton('cancel', '取消', 'btn-ghost'));
      return;
    }
    if (status === 'done') {
      container.appendChild(makeButton('reveal', '在 Finder 中显示', 'btn-primary'));
      container.appendChild(makeButton('copy-path', '复制路径', 'btn-ghost'));
      container.appendChild(makeButton('remove', '移除', 'btn-ghost'));
      return;
    }
    container.appendChild(makeButton('retry', '重试', 'btn-primary'));
    container.appendChild(makeButton('remove', '移除', 'btn-ghost'));
  }

  /* ---------- 详情弹窗渲染 ---------- */

  function fillDetailModal(video) {
    if (dom.detailCover) {
      clearNode(dom.detailCover);
      dom.detailCover.appendChild(buildCoverThumb(video.cover, 'detail-cover-thumb'));
    }

    setText(dom.detailVideoTitle, video.title || '（无标题）');
    setText(dom.detailBvBadge, video.bvid || '--');
    setText(dom.detailBvid, video.bvid || '--');
    setText(dom.detailOwner, video.owner_name || '未知UP主');
    setText(dom.detailPubdate, video.pubdate ? `发布于 ${formatDate(video.pubdate)}` : '发布时间未知');
    setText(dom.detailDuration, `时长 ${formatDuration(video.duration)}`);
    setText(dom.detailDesc, video.desc ? String(video.desc) : '暂无简介');

    if (dom.detailStats) {
      clearNode(dom.detailStats);
      const stats = [
        ['播放', video.view],
        ['点赞', video.like],
        ['投币', video.coin],
        ['收藏', video.favorite],
        ['分享', video.share],
        ['弹幕', video.danmaku],
        ['评论', video.reply],
      ];
      for (const [label, value] of stats) {
        dom.detailStats.appendChild(
          el(
            'div',
            { class: 'stat-item' },
            el('span', { class: 'stat-value', text: formatCount(value) }),
            el('span', { class: 'stat-label', text: label })
          )
        );
      }
    }

    if (dom.btnCopyBvid) dom.btnCopyBvid.disabled = !video.bvid;
    if (dom.btnDetailDownload) dom.btnDetailDownload.disabled = !(video.bvid || video.url);

    if (dom.detailLink) {
      const detailUrl = resolveVideoUrl(video);
      if (detailUrl) {
        dom.detailLink.href = detailUrl;
        dom.detailLink.hidden = false;
      } else {
        dom.detailLink.removeAttribute('href');
        dom.detailLink.hidden = true;
      }
    }
    resetAudioArea();
  }

  function resetAudioArea() {
    setText(dom.audioStatus, '检测中…');
    if (dom.btnAudioRetry) dom.btnAudioRetry.hidden = true;
    if (!dom.audioBody) return;
    clearNode(dom.audioBody);
    const skeletons = el('div', { class: 'audio-skeletons' });
    for (let index = 0; index < 3; index += 1) {
      skeletons.appendChild(el('div', { class: 'skeleton' }));
    }
    dom.audioBody.appendChild(skeletons);
  }

  function renderAudioFormats(audio) {
    if (!dom.audioBody) return;
    clearNode(dom.audioBody);

    const data = isPlainObject(audio) ? audio : {};
    const allAudio = Array.isArray(data.all_audio) ? data.all_audio.filter(isPlainObject) : [];
    const dolbyList = Array.isArray(data.dolby_atmos) ? data.dolby_atmos.filter(isPlainObject) : [];
    const dtsList = Array.isArray(data.dts) ? data.dts.filter(isPlainObject) : [];
    const aac = isPlainObject(data.aac_320k) ? data.aac_320k : null;
    const hasDolby = Boolean(data.has_dolby_atmos) || dolbyList.length > 0;
    const hasDts = Boolean(data.has_dts) || dtsList.length > 0;

    dom.audioBody.appendChild(
      el(
        'div',
        { class: 'audio-tags' },
        el('span', {
          class: `audio-tag ${hasDolby ? 'is-on' : 'is-off'}`.trim(),
          text: `杜比全景声：${hasDolby ? '有' : '无'}`,
        }),
        el('span', {
          class: `audio-tag ${hasDts ? 'is-on' : 'is-off'}`.trim(),
          text: `DTS：${hasDts ? '有' : '无'}`,
        }),
        el('span', {
          class: `audio-tag ${aac ? 'is-on' : 'is-off'}`.trim(),
          text: `AAC 320K：${aac ? '有' : '无'}`,
        })
      )
    );

    if (dolbyList.length > 0) {
      dom.audioBody.appendChild(buildAudioGroup('杜比全景声音轨', dolbyList));
    }
    if (dtsList.length > 0) {
      dom.audioBody.appendChild(buildAudioGroup('DTS 音轨', dtsList));
    }
    if (aac) {
      dom.audioBody.appendChild(buildAudioGroup('AAC 320K 音轨', [aac]));
    }
    if (allAudio.length > 0) {
      dom.audioBody.appendChild(buildAudioGroup(`全部音轨（${allAudio.length}）`, allAudio));
    } else {
      dom.audioBody.appendChild(
        el('p', {
          class: 'muted small',
          text: '未检测到可用的音频格式（可能受 B 站风控限制，可在设置中填写 Cookie 后重试）',
        })
      );
    }

    setText(dom.audioStatus, allAudio.length > 0 ? `共 ${allAudio.length} 条音轨` : '未检测到');
    // 未检测到音轨时也允许用户重新检测（B 站接口偶发失败）
    if (dom.btnAudioRetry) dom.btnAudioRetry.hidden = allAudio.length > 0;
  }

  function buildAudioGroup(title, formats) {
    const list = el('ul', { class: 'audio-list' });
    for (const format of formats) {
      if (!isPlainObject(format)) continue;
      const desc = format.desc || format.format || format.codec || '音频轨道';
      list.appendChild(
        el(
          'li',
          { class: 'audio-row' },
          el('span', { class: 'audio-desc', text: String(desc) }),
          el('span', { class: 'audio-detail', text: describeAudioFormat(format) })
        )
      );
    }
    return el('div', { class: 'audio-group' }, el('h5', { text: title }), list);
  }

  function describeAudioFormat(format) {
    const parts = [];
    if (format.codec) parts.push(String(format.codec));
    if (format.ext) parts.push(String(format.ext));
    if (format.bitrate) parts.push(`${format.bitrate} kbps`);
    if (format.format_id) parts.push(`ID ${format.format_id}`);
    return parts.join(' · ') || '未知格式';
  }

  /* ---------- Toast ---------- */

  function toast(message, type = 'info', duration = 3200) {
    if (!domReady || !dom.toasts || !message) return;
    const node = el('div', {
      class: `toast toast-${type}`,
      text: String(message),
      attrs: { role: 'status' },
    });
    dom.toasts.appendChild(node);
    while (dom.toasts.children.length > MAX_TOASTS && dom.toasts.firstElementChild) {
      dom.toasts.firstElementChild.remove();
    }
    window.requestAnimationFrame(() => node.classList.add('show'));
    window.setTimeout(() => {
      node.classList.remove('show');
      window.setTimeout(() => node.remove(), 240);
    }, duration);
  }

  /* ---------- 弹窗开关 ---------- */

  function openModal(modal) {
    if (!modal || modal.classList.contains('open')) return;
    if (state.modalStack.length === 0) state.lastFocused = document.activeElement;
    state.modalStack.push(modal);
    modal.classList.add('open');
    modal.setAttribute('aria-hidden', 'false');
    document.body.classList.add('modal-open');

    const focusTarget =
      modal.querySelector('[data-autofocus]') ||
      modal.querySelector('input:not([type="hidden"]), select, textarea, button, a[href]');
    if (focusTarget) {
      window.setTimeout(() => {
        try {
          focusTarget.focus({ preventScroll: true });
        } catch (error) {
          /* 忽略聚焦失败 */
        }
      }, 40);
    }
  }

  function closeModal(modal) {
    if (!modal) return;
    modal.classList.remove('open');
    modal.setAttribute('aria-hidden', 'true');

    const stackIndex = state.modalStack.indexOf(modal);
    if (stackIndex >= 0) state.modalStack.splice(stackIndex, 1);
    // 关闭扫码登录弹窗时立即停止状态轮询与倒计时
    if (modal === dom.loginModal) stopLoginFlow();

    if (state.modalStack.length === 0) {
      document.body.classList.remove('modal-open');
      const focused = state.lastFocused;
      state.lastFocused = null;
      if (focused && typeof focused.focus === 'function' && document.contains(focused)) {
        try {
          focused.focus({ preventScroll: true });
        } catch (error) {
          /* 忽略恢复焦点失败 */
        }
      }
      return;
    }

    // 关闭上层弹窗后，把焦点还给下层弹窗
    const topModal = state.modalStack[state.modalStack.length - 1];
    const focusTarget =
      topModal.querySelector('[data-close]') ||
      topModal.querySelector('input:not([type="hidden"]), select, textarea, button, a[href]');
    if (focusTarget) {
      try {
        focusTarget.focus({ preventScroll: true });
      } catch (error) {
        /* 忽略聚焦失败 */
      }
    }
  }

  function closeAllModals() {
    for (const modal of Array.from(state.modalStack).reverse()) closeModal(modal);
  }

  /* ============================================================
   * 数据加载 / 视图切换
   * ============================================================ */

  function switchView(view, options = {}) {
    if (!view) return;
    state.view = view;
    for (const button of dom.navButtons || []) {
      const active = button.dataset.view === view;
      button.classList.toggle('is-active', active);
      if (active) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    for (const panel of dom.viewPanels || []) {
      const active = panel.dataset.viewPanel === view;
      panel.hidden = !active;
      panel.classList.toggle('is-active', active);
    }
    if (options.focus && view === 'search' && dom.searchKeyword) {
      try {
        dom.searchKeyword.focus({ preventScroll: true });
      } catch (error) {
        /* 忽略 */
      }
    }
  }

  async function checkHealth() {
    try {
      const health = await api.health();
      state.health = isPlainObject(health) ? health : {};
      setServerStatus(true);
      return state.health;
    } catch (error) {
      state.health = null;
      setServerStatus(false, '服务未连接');
      return null;
    }
  }

  async function loadConfigWithFallback() {
    try {
      const config = await api.getConfig();
      applyConfig(config);
      setServerStatus(true);
      return config;
    } catch (error) {
      applyConfig(FALLBACK_CONFIG);
      setServerStatus(false, '服务未连接');
      toast('读取配置失败，暂时使用默认设置，请确认后端服务已启动', 'error', 6000);
      return null;
    }
  }

  /* ============================================================
   * 查询动作
   * ============================================================ */

  async function runSearch(params, label) {
    setResultsLoading(true, '搜索中…');
    try {
      const data = await api.search(params);
      const videos = prepareVideoList(data && data.videos);
      applyVideos(videos, {
        label,
        meta: `共 ${videos.length} 个视频 · 关键词「${params.keyword}」`,
        emptyText: `没有找到与「${params.keyword}」相关的视频`,
      });
      if (videos.length > 0) toast(`搜索完成，共 ${videos.length} 个视频`, 'success');
      else toast('没有找到相关视频', 'warn');
    } catch (error) {
      const failure = errorMessage(error, '搜索失败');
      showResultsError(failure, label);
      toast(failure, 'error', 5000);
    } finally {
      setResultsLoading(false);
    }
  }

  async function handleSearchSubmit(event) {
    event.preventDefault();
    if (state.resultsLoading) return;
    const keyword = dom.searchKeyword ? dom.searchKeyword.value.trim() : '';
    if (!keyword) {
      toast('请输入搜索关键词', 'warn');
      if (dom.searchKeyword) dom.searchKeyword.focus();
      return;
    }
    const params = {
      keyword,
      pages: Number(dom.searchPages && dom.searchPages.value) || 1,
      order: (dom.searchOrder && dom.searchOrder.value) || 'totalrank',
    };
    await withButtonLoading(dom.searchSubmit, () => runSearch(params, `搜索结果：${keyword}`));
  }

  async function handleUpSubmit(event) {
    event.preventDefault();
    if (state.resultsLoading) return;
    const input = dom.upInput ? dom.upInput.value.trim() : '';
    if (!input) {
      toast('请输入 UP 主空间链接、UID 或视频链接', 'warn');
      if (dom.upInput) dom.upInput.focus();
      return;
    }
    const params = {
      url_or_mid: input,
      pages: Number(dom.upPages && dom.upPages.value) || 3,
    };
    await withButtonLoading(dom.upSubmit, async () => {
      setResultsLoading(true, '获取 UP 主视频…');
      try {
        const data = await api.upVideos(params);
        const videos = prepareVideoList(data && data.videos);
        const mid = data && data.mid ? String(data.mid) : '';
        const label = mid ? `UP主视频 · UID ${mid}` : 'UP主视频';
        applyVideos(videos, {
          label,
          meta: `共 ${videos.length} 个视频`,
          emptyText: '该 UP 主没有可获取的视频',
        });
        toast(videos.length > 0 ? `获取完成，共 ${videos.length} 个视频` : '没有获取到视频', videos.length > 0 ? 'success' : 'warn');
      } catch (error) {
        const failure = errorMessage(error, '获取 UP 主视频失败');
        showResultsError(failure, 'UP主视频');
        toast(failure, 'error', 5000);
      } finally {
        setResultsLoading(false);
      }
    });
  }

  async function handlePopularSubmit(event) {
    event.preventDefault();
    if (state.resultsLoading) return;
    const params = { pages: Number(dom.popularPages && dom.popularPages.value) || 1 };
    await withButtonLoading(dom.popularSubmit, async () => {
      setResultsLoading(true, '加载热门视频…');
      try {
        const data = await api.popular(params);
        const videos = prepareVideoList(data && data.videos);
        applyVideos(videos, {
          label: '热门视频',
          meta: `共 ${videos.length} 个视频`,
          emptyText: '暂时没有获取到热门视频',
        });
        toast(videos.length > 0 ? `已加载 ${videos.length} 个热门视频` : '没有获取到热门视频', videos.length > 0 ? 'success' : 'warn');
      } catch (error) {
        const failure = errorMessage(error, '加载热门视频失败');
        showResultsError(failure, '热门视频');
        toast(failure, 'error', 5000);
      } finally {
        setResultsLoading(false);
      }
    });
  }

  async function handleRankingSubmit(event) {
    event.preventDefault();
    if (state.resultsLoading) return;
    const rid = Number(dom.rankRid && dom.rankRid.value);
    const label =
      dom.rankRid && dom.rankRid.selectedIndex >= 0
        ? `排行榜 · ${dom.rankRid.options[dom.rankRid.selectedIndex].textContent}`
        : '排行榜';
    await withButtonLoading(dom.rankingSubmit, async () => {
      setResultsLoading(true, '加载排行榜…');
      try {
        const data = await api.ranking({ rid: Number.isFinite(rid) ? rid : 0 });
        const videos = prepareVideoList(data && data.videos);
        applyVideos(videos, {
          label,
          meta: `共 ${videos.length} 个视频`,
          emptyText: '暂时没有获取到排行榜视频',
        });
        toast(videos.length > 0 ? `已加载 ${videos.length} 个排行榜视频` : '没有获取到排行榜视频', videos.length > 0 ? 'success' : 'warn');
      } catch (error) {
        const failure = errorMessage(error, '加载排行榜失败');
        showResultsError(failure, label);
        toast(failure, 'error', 5000);
      } finally {
        setResultsLoading(false);
      }
    });
  }

  async function handleSingleSubmit(event) {
    event.preventDefault();
    if (state.resultsLoading) return;
    const input = dom.singleInput ? dom.singleInput.value.trim() : '';
    if (!input) {
      toast('请输入视频链接或 BV 号', 'warn');
      if (dom.singleInput) dom.singleInput.focus();
      return;
    }
    await withButtonLoading(dom.singleSubmit, async () => {
      setResultsLoading(true, '获取视频信息…');
      try {
        const data = await api.videoInfo({ url_or_bvid: input });
        const video = data && isPlainObject(data.video) ? data.video : null;
        if (!video) throw new ApiError('接口没有返回视频信息');
        applyVideos([video], {
          label: '单视频信息',
          meta: video.bvid ? `BV ${video.bvid}` : '已获取视频信息',
          emptyText: '未找到该视频',
        });
        toast('已获取视频信息', 'success');
        openDetail(video);
      } catch (error) {
        const failure = errorMessage(error, '获取视频信息失败');
        showResultsError(failure, '单视频信息');
        toast(failure, 'error', 5000);
      } finally {
        setResultsLoading(false);
      }
    });
  }

  /* ============================================================
   * 下载动作
   * ============================================================ */

  function readDownloadOptions() {
    const resolution = Number(dom.optResolution && dom.optResolution.value);
    const options = {
      resolution: isValidResolution(resolution) ? resolution : 1080,
      dolby: Boolean(dom.optDolby && dom.optDolby.checked && !dom.optDolby.disabled),
    };
    const dir = dom.optDir ? dom.optDir.value.trim() : '';
    if (dir) options.dir = dir;
    return options;
  }

  function collectDownloadItems(videos) {
    const items = [];
    for (const video of videos) {
      if (!video) continue;
      const item = {};
      if (video.bvid) item.bvid = video.bvid;
      if (video.url) item.url = video.url;
      if (!item.bvid && !item.url) continue;
      if (video.title) item.title = video.title;
      if (video.cover) item.cover = video.cover;
      items.push(item);
      if (items.length >= MAX_DOWNLOAD_BATCH) break;
    }
    return items;
  }

  async function submitDownloads(videos, trigger) {
    const items = collectDownloadItems(Array.isArray(videos) ? videos : []);
    if (items.length === 0) {
      toast('没有可下载的视频（缺少 BV 号或链接）', 'warn');
      return false;
    }
    let success = false;
    await withButtonLoading(trigger, async () => {
      try {
        const data = await api.createDownloads({ items, options: readDownloadOptions() });
        const taskIds = data && Array.isArray(data.task_ids) ? data.task_ids : [];
        success = true;
        toast(`已加入下载队列（${taskIds.length || items.length} 个任务）`, 'success');
      } catch (error) {
        toast(errorMessage(error, '加入下载队列失败'), 'error', 5000);
      }
    });
    if (success) {
      clearSelection();
      refreshDownloads();
    }
    return success;
  }

  async function downloadSelected() {
    if (state.resultsLoading) return;
    if (state.selected.size === 0) {
      toast('请先勾选要下载的视频', 'warn');
      return;
    }
    await submitDownloads(Array.from(state.selected.values()), dom.btnDownloadSelected);
  }

  async function downloadDetailVideo() {
    if (!state.detailVideo) return;
    await submitDownloads([state.detailVideo], dom.btnDetailDownload);
  }

  function restoreDefaultDirectory(target) {
    const defaultDir = (state.config && state.config.default_download_dir) || '';
    if (!defaultDir) {
      toast('暂未获取到系统默认下载目录', 'warn');
      return;
    }
    if (target === 'settings') {
      if (dom.settingsDir) dom.settingsDir.value = defaultDir;
      state.settingsDirty = true;
      toast('已填入默认下载目录，保存后生效', 'info');
    } else if (dom.optDir) {
      dom.optDir.value = defaultDir;
      toast(`已恢复默认下载目录：${defaultDir}`, 'info');
    }
  }

  /* ============================================================
   * 详情弹窗动作
   * ============================================================ */

  function openDetail(video) {
    if (!video) return;
    state.detailVideo = video;
    fillDetailModal(video);
    openModal(dom.detailModal);

    const key = videoKey(video);
    const cached = state.audioCache.get(key);
    if (cached) renderAudioFormats(cached);
    else loadAudioFormats(video);
  }

  async function loadAudioFormats(video) {
    const key = videoKey(video);
    const requestSeq = ++state.audioRequestSeq;
    resetAudioArea();

    const payload = video.bvid ? { url_or_bvid: video.bvid } : { url_or_bvid: video.url };
    try {
      const data = await api.audioFormats(payload);
      if (requestSeq !== state.audioRequestSeq) return;
      const audio = data && isPlainObject(data.audio) ? data.audio : null;
      if (audio) state.audioCache.set(key, audio);
      renderAudioFormats(audio);
    } catch (error) {
      if (requestSeq !== state.audioRequestSeq) return;
      setText(dom.audioStatus, '检测失败');
      if (dom.btnAudioRetry) dom.btnAudioRetry.hidden = false;
      if (dom.audioBody) {
        clearNode(dom.audioBody);
        dom.audioBody.appendChild(
          el('p', { class: 'audio-error', text: errorMessage(error, '音频格式检测失败') })
        );
      }
    }
  }

  /* ============================================================
   * 下载队列动作
   * ============================================================ */

  function refreshDownloads() {
    if (state.pollTimer) {
      window.clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.pollBusy) {
      state.pollAgain = true;
      return;
    }
    pollDownloads();
  }

  function schedulePoll(delay) {
    if (state.pollTimer) window.clearTimeout(state.pollTimer);
    state.pollTimer = window.setTimeout(pollDownloads, delay);
  }

  async function pollDownloads() {
    if (state.pollBusy) return;
    state.pollBusy = true;
    try {
      const data = await api.getDownloads();
      applyDownloads(data);
      setServerStatus(true);
    } catch (error) {
      // 轮询失败保持静默，仅在顶栏提示连接异常，避免 toast 刷屏
      setServerStatus(false);
    } finally {
      state.pollBusy = false;
      if (state.pollAgain) {
        state.pollAgain = false;
        schedulePoll(150);
      } else if (!document.hidden) {
        schedulePoll(hasActiveTasks() ? POLL_ACTIVE_MS : POLL_IDLE_MS);
      }
    }
  }

  function applyDownloads(data) {
    const tasks = data && Array.isArray(data.tasks) ? data.tasks : [];
    state.tasks = tasks;
    state.summary = data && isPlainObject(data.summary) ? data.summary : null;
    renderQueue();
  }

  function hasActiveTasks() {
    return state.tasks.some((task) => isActiveTask(task));
  }

  async function handleQueueAction(button) {
    const action = button.dataset.action;
    const id = button.dataset.id;
    if (!action || !id) return;
    const task = state.tasks.find((item) => item && item.id === id) || null;

    if (action === 'cancel') {
      await withButtonLoading(button, async () => {
        try {
          await api.cancelDownload(id);
          toast('已取消该任务', 'success');
          refreshDownloads();
        } catch (error) {
          toast(errorMessage(error, '取消失败'), 'error');
        }
      });
      return;
    }

    if (action === 'retry') {
      await withButtonLoading(button, async () => {
        try {
          await api.retryDownload(id);
          toast('已重新加入下载队列', 'success');
          refreshDownloads();
        } catch (error) {
          toast(errorMessage(error, '重试失败'), 'error');
        }
      });
      return;
    }

    if (action === 'remove') {
      await withButtonLoading(button, async () => {
        try {
          await api.removeDownload(id);
          toast('已移除任务记录', 'success');
          refreshDownloads();
        } catch (error) {
          toast(errorMessage(error, '移除失败'), 'error');
        }
      });
      return;
    }

    if (action === 'reveal') {
      const path = task && task.path ? task.path : '';
      if (!path) {
        toast('该任务还没有文件路径', 'warn');
        return;
      }
      await withButtonLoading(button, async () => {
        try {
          await api.reveal(path);
          toast('已在 Finder 中显示', 'success');
        } catch (error) {
          toast(errorMessage(error, '打开失败'), 'error');
        }
      });
      return;
    }

    if (action === 'copy-path') {
      await copyText(task && task.path ? task.path : '', '文件路径已复制');
    }
  }

  async function clearFinishedDownloads() {
    await withButtonLoading(dom.btnClearDone, async () => {
      try {
        const data = await api.clearDownloads();
        const removed = data && Number(data.removed) ? Number(data.removed) : 0;
        toast(
          removed > 0 ? `已清除 ${removed} 个已结束任务记录` : '没有可清除的任务记录',
          removed > 0 ? 'success' : 'info'
        );
        refreshDownloads();
      } catch (error) {
        toast(errorMessage(error, '清除失败'), 'error');
      }
    });
  }

  function exportDownloads() {
    const link = document.createElement('a');
    link.href = '/api/export';
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
    toast('正在导出已下载清单…', 'info');
  }

  /* ============================================================
   * 设置弹窗动作
   * ============================================================ */

  function openSettings() {
    state.settingsDirty = false;
    fillSettingsForm(state.config);
    renderAuthSection();
    openModal(dom.settingsModal);
    refreshLoginAccount({ silent: true });

    // 打开时静默刷新一次配置状态（后端可能已变化）
    api
      .getConfig()
      .then((config) => {
        applyConfig(config);
        if (!state.settingsDirty) fillSettingsForm(config);
      })
      .catch(() => {
        /* 忽略：保留本地缓存配置 */
      });
  }

  function handleSettingsSubmit(event) {
    event.preventDefault();
    const resolution = Number(dom.settingsResolution && dom.settingsResolution.value);
    const payload = {
      download_dir: dom.settingsDir ? dom.settingsDir.value.trim() : '',
      concurrency: normalizeConcurrency(dom.settingsConcurrency && dom.settingsConcurrency.value),
      resolution: isValidResolution(resolution) ? resolution : 1080,
      dolby: Boolean(dom.settingsDolby && dom.settingsDolby.checked && !dom.settingsDolby.disabled),
    };
    // 留空 = 不修改已保存的 Cookie；填写新值才覆盖（清除登录用「退出登录」）。
    const newCookie = dom.settingsCookie ? dom.settingsCookie.value.trim() : '';
    const newSessdata = dom.settingsSessdata ? dom.settingsSessdata.value.trim() : '';
    if (newCookie) payload.cookie = newCookie;
    if (newSessdata) payload.sessdata = newSessdata;

    withButtonLoading(dom.btnSaveSettings, async () => {
      try {
        const config = await api.saveConfig(payload);
        applyConfig(config);
        state.settingsDirty = false;
        fillSettingsForm(config);
        closeModal(dom.settingsModal);
        toast('设置已保存并即时生效', 'success');
        refreshLoginAccount({ silent: true });
      } catch (error) {
        toast(errorMessage(error, '保存设置失败'), 'error', 5000);
      }
    });
  }

  /* ============================================================
   * B站扫码登录
   * ============================================================ */

  function isLoginModalOpen() {
    return Boolean(dom.loginModal && dom.loginModal.classList.contains('open'));
  }

  /** 渲染设置弹窗里的「B站账号」状态（昵称/UID 一律 textContent，防 XSS） */
  function renderAuthSection() {
    if (!domReady) return;
    const login = state.login;
    const loading = login.accountLoading;
    const account = isPlainObject(login.account) ? login.account : null;
    const loggedIn = Boolean(login.loggedIn && account);

    if (dom.authBadge) {
      dom.authBadge.textContent = loading ? '检测中…' : loggedIn ? '已登录' : '未登录';
      dom.authBadge.className = `auth-badge ${loading ? 'is-loading' : loggedIn ? 'is-on' : 'is-off'}`;
    }
    if (dom.authDot) {
      dom.authDot.className = `auth-dot ${loading ? 'is-loading' : loggedIn ? 'is-on' : ''}`.trim();
    }
    if (dom.authStatusText) {
      if (loading) dom.authStatusText.textContent = '正在检测登录状态…';
      else if (loggedIn) dom.authStatusText.textContent = account.uname ? String(account.uname) : 'B站用户';
      else dom.authStatusText.textContent = '未登录';
    }
    if (dom.authStatusHint) {
      if (loading) dom.authStatusHint.textContent = '';
      else if (loggedIn) {
        const uid = account.mid !== undefined && account.mid !== null ? account.mid : '--';
        dom.authStatusHint.textContent = `UID ${uid}`;
      } else {
        dom.authStatusHint.textContent = '扫码登录后可提升搜索与下载成功率';
      }
    }
    if (dom.btnLogout) {
      dom.btnLogout.disabled = !loggedIn || loading || login.loggingOut;
    }
    renderDolbyLoginHint();
  }

  /** 「杜比全景声」旁提示：未登录时说明会自动回退标准音频（登录/退出后实时更新） */
  function renderDolbyLoginHint() {
    if (!domReady || !dom.dolbyLoginHint) return;
    const login = state.login;
    const ffmpegOk = state.config.ffmpeg !== false;
    const show = login.accountLoaded && !login.accountLoading && !login.loggedIn && ffmpegOk;
    dom.dolbyLoginHint.hidden = !show;
    if (show) {
      dom.dolbyLoginHint.textContent =
        '杜比全景声需要登录 B 站账号（多数需大会员），未登录将自动回退标准音频';
    }
  }

  async function refreshLoginAccount(options = {}) {
    const login = state.login;
    if (login.accountLoading) return;
    login.accountLoading = true;
    renderAuthSection();
    try {
      const data = await api.loginAccount();
      login.loggedIn = Boolean(data && data.logged_in);
      login.account = isPlainObject(data && data.account) ? data.account : null;
    } catch (error) {
      login.loggedIn = false;
      login.account = null;
      if (!options.silent) toast(errorMessage(error, '获取登录状态失败'), 'error', 5000);
    } finally {
      login.accountLoading = false;
      login.accountLoaded = true;
      renderAuthSection();
    }
  }

  function setLoginStatus(status, text, hint) {
    if (dom.loginStatusText) {
      dom.loginStatusText.textContent = text || '';
      dom.loginStatusText.className = `login-status is-${status || 'waiting'}`;
    }
    if (dom.loginHint && hint !== undefined) {
      state.login.hint = hint || '';
      dom.loginHint.textContent = state.login.hint;
    }
  }

  /** 切换二维码区域：loading（生成中）/ qr（显示图片）/ expired（已过期）/ error（加载失败） */
  function setLoginQrState(kind, message) {
    const showImage = kind === 'qr';
    if (dom.loginQr) dom.loginQr.hidden = !showImage;
    if (dom.loginQrPlaceholder) {
      dom.loginQrPlaceholder.hidden = kind !== 'loading' && kind !== 'error';
      dom.loginQrPlaceholder.classList.toggle('is-error', kind === 'error');
    }
    if (dom.loginQrSpinner) dom.loginQrSpinner.hidden = kind !== 'loading';
    if (dom.loginQrPlaceholderText) {
      dom.loginQrPlaceholderText.textContent =
        kind === 'error' ? message || '二维码加载失败' : '二维码生成中…';
    }
    if (dom.loginQrExpired) dom.loginQrExpired.hidden = kind !== 'expired';
  }

  function stopLoginPolling() {
    if (state.login.pollTimer) {
      window.clearTimeout(state.login.pollTimer);
      state.login.pollTimer = null;
    }
  }

  function stopLoginCountdown() {
    if (state.login.countdownTimer) {
      window.clearInterval(state.login.countdownTimer);
      state.login.countdownTimer = null;
    }
  }

  function stopLoginFlow() {
    stopLoginPolling();
    stopLoginCountdown();
    state.login.sessionId = '';
  }

  function updateLoginCountdown() {
    const login = state.login;
    if (!login.expiresAt || !isLoginModalOpen()) {
      stopLoginCountdown();
      return;
    }
    if (login.status === 'success' || login.status === 'expired' || login.status === 'error') {
      stopLoginCountdown();
      return;
    }
    const remaining = Math.max(0, Math.ceil((login.expiresAt - Date.now()) / 1000));
    if (remaining <= 0) {
      stopLoginFlow();
      login.status = 'expired';
      setLoginQrState('expired');
      setLoginStatus('expired', '二维码已过期', '请点击「刷新二维码」重新获取');
      return;
    }
    if (dom.loginHint) {
      dom.loginHint.textContent = `${login.hint || '请使用 B 站手机 App 扫描二维码'} · 二维码 ${remaining} 秒后过期`;
    }
  }

  function startLoginCountdown() {
    stopLoginCountdown();
    updateLoginCountdown();
    state.login.countdownTimer = window.setInterval(updateLoginCountdown, 1000);
  }

  function scheduleLoginPoll(delay = LOGIN_POLL_MS) {
    const login = state.login;
    if (!login.sessionId || !isLoginModalOpen()) return;
    stopLoginPolling();
    login.pollTimer = window.setTimeout(pollLoginStatus, delay);
  }

  function applyLoginStatus(data) {
    const login = state.login;
    const status = data && typeof data.status === 'string' ? data.status : '';
    const message = data && typeof data.message === 'string' ? data.message.trim() : '';
    const account = isPlainObject(data && data.account) ? data.account : null;

    if (status === 'waiting') {
      login.status = 'waiting';
      setLoginQrState('qr');
      setLoginStatus('waiting', '等待扫码', login.hint || '请使用 B 站手机 App 扫描二维码');
      return;
    }
    if (status === 'scanned') {
      login.status = 'scanned';
      setLoginQrState('qr');
      setLoginStatus('scanned', '已扫码，请在手机端确认登录', message || '请在手机 B 站 App 中点击确认');
      return;
    }
    if (status === 'success') {
      handleLoginSuccess(account);
      return;
    }
    if (status === 'expired') {
      login.status = 'expired';
      stopLoginFlow();
      setLoginQrState('expired');
      setLoginStatus('expired', '二维码已过期', '请点击「刷新二维码」重新获取');
      return;
    }
    if (status === 'error') {
      login.status = 'error';
      const reason = message || '登录状态获取失败，请点击「刷新二维码」重试';
      stopLoginFlow();
      setLoginQrState('error', reason);
      setLoginStatus('error', reason, '请点击「刷新二维码」重试');
      toast(reason, 'error', 5000);
      return;
    }
    // 未知状态按等待扫码处理，继续轮询
    login.status = 'waiting';
    setLoginStatus('waiting', message || '等待扫码', login.hint);
  }

  async function handleLoginSuccess(account) {
    const login = state.login;
    login.status = 'success';
    login.sessionId = '';
    login.loggedIn = true;
    login.account = account || null;
    stopLoginPolling();
    stopLoginCountdown();
    setLoginStatus('success', '登录成功');

    const name = account && account.uname ? String(account.uname) : 'B站用户';
    toast(`登录成功：${name}`, 'success', 4000);
    renderAuthSection();

    closeModal(dom.loginModal);

    // 后端已把 Cookie 写入配置：刷新配置与登录态，设置中的 Cookie 字段同步更新
    try {
      const config = await api.getConfig();
      applyConfig(config);
      if (dom.settingsModal && dom.settingsModal.classList.contains('open')) {
        state.settingsDirty = false;
        fillSettingsForm(config);
      }
    } catch (error) {
      toast(errorMessage(error, '刷新配置失败'), 'error', 5000);
    }
    await refreshLoginAccount({ silent: true });
  }

  async function pollLoginStatus() {
    const login = state.login;
    login.pollTimer = null;
    if (!login.sessionId || !isLoginModalOpen()) return;
    if (login.pollBusy) {
      scheduleLoginPoll(300);
      return;
    }
    const sessionId = login.sessionId;
    login.pollBusy = true;
    try {
      const data = await api.loginStatus(sessionId);
      if (!isLoginModalOpen() || login.sessionId !== sessionId) return;
      applyLoginStatus(data);
    } catch (error) {
      if (!isLoginModalOpen() || login.sessionId !== sessionId) return;
      login.status = 'error';
      const reason =
        error && error.status === 404 ? error.message : errorMessage(error, '登录状态获取失败');
      stopLoginFlow();
      setLoginQrState('error', reason);
      setLoginStatus('error', reason, '请点击「刷新二维码」重试');
      toast(reason, 'error', 5000);
    } finally {
      login.pollBusy = false;
      if (
        isLoginModalOpen() &&
        login.sessionId &&
        login.sessionId === sessionId &&
        login.status !== 'success' &&
        login.status !== 'expired' &&
        login.status !== 'error'
      ) {
        scheduleLoginPoll(LOGIN_POLL_MS);
      }
    }
  }

  async function requestLoginQrcode() {
    const login = state.login;
    if (login.qrLoading) return;
    login.qrLoading = true;
    const requestSeq = ++login.qrRequestSeq;
    stopLoginFlow();
    login.status = 'loading';
    login.message = '';
    login.hint = '';
    login.expiresAt = 0;
    if (dom.loginQr) dom.loginQr.removeAttribute('src');
    setLoginQrState('loading');
    setLoginStatus('loading', '正在生成二维码…', '');

    try {
      const data = await api.loginQrcode();
      if (requestSeq !== login.qrRequestSeq || !isLoginModalOpen()) return;
      const sessionId = data && data.session_id ? String(data.session_id) : '';
      const qr = data && typeof data.qr === 'string' ? data.qr : '';
      if (!sessionId || !qr) throw new ApiError('二维码数据缺失，请点击「刷新二维码」重试');

      login.sessionId = sessionId;
      login.status = 'waiting';
      login.hint =
        data && typeof data.hint === 'string' && data.hint.trim()
          ? data.hint.trim()
          : '请使用 B 站手机 App 扫描二维码';
      const expiresIn = Number(data && data.expires_in);
      login.expiresAt =
        Number.isFinite(expiresIn) && expiresIn > 0
          ? Date.now() + expiresIn * 1000
          : Date.now() + LOGIN_QR_FALLBACK_TTL_MS;

      if (dom.loginQr) {
        dom.loginQr.src = qr; // data:image/png;base64 直接赋值，不做二次编码
        dom.loginQr.hidden = false;
      }
      setLoginQrState('qr');
      setLoginStatus('waiting', '等待扫码', login.hint);
      startLoginCountdown();
      scheduleLoginPoll(LOGIN_POLL_MS);
    } catch (error) {
      if (requestSeq !== login.qrRequestSeq) return;
      login.status = 'error';
      const reason = errorMessage(error, '获取登录二维码失败');
      if (isLoginModalOpen()) {
        setLoginQrState('error', reason);
        setLoginStatus('error', reason, '请点击「刷新二维码」重试');
      }
      toast(reason, 'error', 5000);
    } finally {
      login.qrLoading = false;
    }
  }

  async function openLoginModal() {
    if (!dom.loginModal || isLoginModalOpen()) return;
    const login = state.login;
    login.status = 'loading';
    login.sessionId = '';
    login.expiresAt = 0;
    login.hint = '';
    setLoginQrState('loading');
    setLoginStatus('loading', '正在生成二维码…', '');
    openModal(dom.loginModal);
    await requestLoginQrcode();
  }

  async function handleLogout() {
    const login = state.login;
    if (!login.loggedIn || login.loggingOut) return;
    login.loggingOut = true;
    renderAuthSection();

    await withButtonLoading(dom.btnLogout, async () => {
      try {
        const data = await api.loginLogout();
        login.loggedIn = Boolean(data && data.logged_in);
        login.account = null;
        toast('已退出登录', 'success');
        renderAuthSection();

        // 同步清空设置里的 Cookie / SESSDATA 字段
        try {
          const config = await api.getConfig();
          applyConfig(config);
          state.settingsDirty = false;
          fillSettingsForm(config);
        } catch (error) {
          /* 忽略：配置刷新失败不影响退出结果 */
        }
        await refreshLoginAccount({ silent: true });
      } catch (error) {
        toast(errorMessage(error, '退出登录失败'), 'error', 5000);
      }
    });

    login.loggingOut = false;
    renderAuthSection();
  }


  /* ============================================================
   * 事件绑定
   * ============================================================ */

  function bindEvents() {
    // 导航
    for (const button of dom.navButtons || []) {
      button.addEventListener('click', () => switchView(button.dataset.view, { focus: true }));
    }

    // 查询表单
    if (dom.searchForm) dom.searchForm.addEventListener('submit', handleSearchSubmit);
    if (dom.upForm) dom.upForm.addEventListener('submit', handleUpSubmit);
    if (dom.popularForm) dom.popularForm.addEventListener('submit', handlePopularSubmit);
    if (dom.rankingForm) dom.rankingForm.addEventListener('submit', handleRankingSubmit);
    if (dom.singleForm) dom.singleForm.addEventListener('submit', handleSingleSubmit);

    // 结果表格：事件委托（行内按钮 / checkbox）
    if (dom.resultsBody) {
      dom.resultsBody.addEventListener('click', (event) => {
        const button = event.target.closest('button[data-action]');
        if (!button) return;
        const key = button.dataset.key;
        const video = key ? state.videoMap.get(key) : null;
        if (!video) return;
        if (button.dataset.action === 'detail') openDetail(video);
        else if (button.dataset.action === 'download') submitDownloads([video], button);
      });
      dom.resultsBody.addEventListener('change', (event) => {
        const checkbox = event.target.closest('input.row-check');
        if (!checkbox) return;
        const key = checkbox.dataset.key;
        const video = key ? state.videoMap.get(key) : null;
        const row = checkbox.closest('tr');
        if (checkbox.checked && video && key) {
          state.selected.set(key, video);
          if (row) row.classList.add('is-selected');
        } else {
          state.selected.delete(key);
          if (row) row.classList.remove('is-selected');
        }
        updateSelectionUI();
      });
    }

    if (dom.selectAll) {
      dom.selectAll.addEventListener('change', () => {
        const checked = Boolean(dom.selectAll.checked);
        if (checked) {
          for (const video of state.videos) {
            const key = videoKey(video);
            if (key) state.selected.set(key, video);
          }
        } else {
          state.selected.clear();
        }
        if (dom.resultsBody) {
          for (const checkbox of dom.resultsBody.querySelectorAll('input.row-check')) {
            checkbox.checked = checked;
          }
          for (const row of dom.resultsBody.querySelectorAll('tr')) {
            row.classList.toggle('is-selected', checked);
          }
        }
        updateSelectionUI();
      });
    }

    if (dom.btnDownloadSelected) {
      dom.btnDownloadSelected.addEventListener('click', downloadSelected);
    }

    // 下载选项
    if (dom.btnRestoreDir) dom.btnRestoreDir.addEventListener('click', () => restoreDefaultDirectory('options'));
    if (dom.btnOpenSettings) dom.btnOpenSettings.addEventListener('click', openSettings);
    if (dom.btnSettings) dom.btnSettings.addEventListener('click', openSettings);

    // 下载队列
    if (dom.queueList) {
      dom.queueList.addEventListener('click', (event) => {
        const button = event.target.closest('button[data-action]');
        if (!button) return;
        handleQueueAction(button);
      });
    }
    if (dom.btnClearDone) dom.btnClearDone.addEventListener('click', clearFinishedDownloads);
    if (dom.btnExport) dom.btnExport.addEventListener('click', exportDownloads);
    if (dom.btnQueueToggle) {
      dom.btnQueueToggle.addEventListener('click', () => {
        state.queueCollapsed = !state.queueCollapsed;
        if (dom.queuePanel) dom.queuePanel.classList.toggle('is-collapsed', state.queueCollapsed);
        dom.btnQueueToggle.textContent = state.queueCollapsed ? '展开' : '收起';
        dom.btnQueueToggle.setAttribute('aria-expanded', String(!state.queueCollapsed));
      });
    }

    // 设置弹窗
    if (dom.settingsForm) {
      dom.settingsForm.addEventListener('submit', handleSettingsSubmit);
      dom.settingsForm.addEventListener('input', () => {
        state.settingsDirty = true;
      });
    }
    if (dom.btnSettingsRestoreDir) {
      dom.btnSettingsRestoreDir.addEventListener('click', () => restoreDefaultDirectory('settings'));
    }

    // B站账号 / 扫码登录
    if (dom.btnLoginQr) {
      dom.btnLoginQr.addEventListener('click', () => {
        openLoginModal();
      });
    }
    if (dom.btnLogout) dom.btnLogout.addEventListener('click', handleLogout);
    if (dom.btnLoginRefresh) {
      dom.btnLoginRefresh.addEventListener('click', () => {
        withButtonLoading(dom.btnLoginRefresh, () => requestLoginQrcode());
      });
    }

    // 详情弹窗
    if (dom.btnCopyBvid) {
      dom.btnCopyBvid.addEventListener('click', () => {
        if (state.detailVideo && state.detailVideo.bvid) copyText(state.detailVideo.bvid, 'BV 号已复制');
      });
    }
    if (dom.btnDetailDownload) dom.btnDetailDownload.addEventListener('click', downloadDetailVideo);
    if (dom.btnAudioRetry) {
      dom.btnAudioRetry.addEventListener('click', () => {
        if (!state.detailVideo) return;
        state.audioCache.delete(videoKey(state.detailVideo));
        loadAudioFormats(state.detailVideo);
      });
    }

    // 弹窗关闭：关闭按钮 / 背景遮罩
    document.addEventListener('click', (event) => {
      const closer = event.target.closest ? event.target.closest('[data-close]') : null;
      if (closer) {
        const modal = closer.closest('.modal');
        if (modal) closeModal(modal);
        return;
      }
      if (event.target && event.target.classList && event.target.classList.contains('modal-backdrop')) {
        const modal = event.target.closest('.modal');
        if (modal) closeModal(modal);
      }
    });

    // Esc 关闭弹窗（只关闭最上层弹窗，避免登录弹窗盖在设置弹窗上时关错）
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' && event.key !== 'Esc') return;
      const opened = state.modalStack.length > 0 ? state.modalStack[state.modalStack.length - 1] : null;
      if (opened) {
        event.preventDefault();
        closeModal(opened);
      }
    });

    // 页面隐藏时暂停轮询，恢复时立即刷新
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        if (state.pollTimer) {
          window.clearTimeout(state.pollTimer);
          state.pollTimer = null;
        }
        return;
      }
      refreshDownloads();
      checkHealth();
    });
  }

  /* ============================================================
   * 启动
   * ============================================================ */

  async function maybeSearchFromUrlParam() {
    let keyword = '';
    try {
      const params = new URLSearchParams(window.location.search);
      keyword = (params.get('q') || '').trim();
    } catch (error) {
      return;
    }
    if (!keyword) return;

    switchView('search');
    if (dom.searchKeyword) dom.searchKeyword.value = keyword;
    const params = {
      keyword,
      pages: Number(dom.searchPages && dom.searchPages.value) || 1,
      order: (dom.searchOrder && dom.searchOrder.value) || 'totalrank',
    };
    await runSearch(params, `搜索结果：${keyword}`);
  }

  async function init() {
    cacheDom();
    populateSelects();
    bindEvents();

    renderResults();
    renderQueue();
    switchView('search');

    // 健康检查 + 配置并行加载（两者互不阻塞）
    const healthPromise = checkHealth();
    await loadConfigWithFallback();
    await healthPromise;

    // 后台检查登录状态（不阻塞首屏）
    refreshLoginAccount({ silent: true });

    // 支持 ?q=关键词 自动搜索
    await maybeSearchFromUrlParam();

    // 首次拉取下载队列，之后进入自适应轮询
    refreshDownloads();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else {
    init();
  }
})();
