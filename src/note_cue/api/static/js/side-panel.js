// 右侧面板「日程概览」（仿 Gmail 右侧图标条点开的侧栏）：点图标条上的入口，把 /panel 的内容取来放进面板。
// 没有脚本时入口就是到 /panel 整页的链接。标记见 templates/base.html：
//   [data-panel-open]     入口；地址就是要取的页面，已带上当前的 QQ 筛选
//   [data-side-panel]     面板；[data-panel-content] 放内容，[data-panel-close] 收起
// 取回来的页面里只用 [data-panel-body] 那一块。面板里指向 /panel 的链接（翻月）在面板里更新，其他链接照常打开。
// 宽屏上面板与内容并排，开合记在本浏览器，下次进页面保持；1024px 及以下面板会盖住内容，所以不自动打开，也不改记住的状态。
(() => {
  "use strict";

  const OPENER_SELECTOR = "[data-panel-open]";
  const PANEL_SELECTOR = "[data-side-panel]";
  const SIDEBAR_SELECTOR = "#sidebar";
  const BODY_SELECTOR = "[data-panel-body]";
  const ERROR_SELECTOR = "[data-panel-error]";
  // 手机上面板占满屏幕，后面这些不能点，也不能用 Tab 走进去
  const BEHIND_SELECTOR = ".topbar, #main, .sidebar, .compose-fab";
  const TEXT_FIELD_SELECTOR = "input, textarea, select, [contenteditable]";
  const STORAGE_KEY = "note-cue-side-panel";
  const STATE_OPEN = "open";
  const STATE_CLOSED = "closed";
  // 与 css/shell.css、css/panel.css 一致
  const OVERLAY_QUERY = "(max-width: 1024px)";
  const FULLSCREEN_QUERY = "(max-width: 768px)";
  // js/live.js 在服务端的数据真的变了之后发出
  const SYNCED_EVENT = "note-cue:synced";
  const REFRESH_DELAY_MILLIS = 600;
  const LOADING_TEXT = "正在加载…";
  const ERROR_TEXT = "没能加载日程概览，请检查网络后重试。";
  const RETRY_TEXT = "重试";
  const MOTION_OPTIONS = { from: "right" };

  const panel = document.querySelector(PANEL_SELECTOR);
  const openers = Array.from(document.querySelectorAll(OPENER_SELECTOR));
  if (!panel || openers.length === 0) {
    return;
  }
  const content = panel.querySelector("[data-panel-content]");
  const overlayMedia = window.matchMedia(OVERLAY_QUERY);
  const fullscreenMedia = window.matchMedia(FULLSCREEN_QUERY);

  // 动效都经 js/motion.js；没有它时直接显示、直接收起
  const motion = window.noteCueMotion;

  // 滑出期间面板还显示着，是否打开以它为准，不看 panel.hidden
  let isOpen = false;
  let currentUrl = openers[0].href;
  let request = null;
  let refreshTimer = null;

  // ---------------------------------------------------------------- 记住开合

  const readState = () => {
    try {
      return window.localStorage.getItem(STORAGE_KEY);
    } catch (error) {
      console.warn("side-panel: 浏览器不让读本地存储", error);
      return null;
    }
  };

  const writeState = (state) => {
    try {
      window.localStorage.setItem(STORAGE_KEY, state);
    } catch (error) {
      console.warn("side-panel: 浏览器不让写本地存储", error);
    }
  };

  // ---------------------------------------------------------------- 内容

  const makeText = (text) => {
    const line = document.createElement("p");
    line.className = "panel-message";
    line.textContent = text;
    return line;
  };

  // 换内容会丢掉焦点：按名字找回刚才那个链接（翻月箭头），找不到就放在面板上
  const showBody = (body) => {
    const active = document.activeElement;
    const isFocusInside = content.contains(active);
    const label = isFocusInside ? active.getAttribute("aria-label") : null;
    const scrollTop = content.scrollTop;
    content.replaceChildren(document.importNode(body, true));
    content.scrollTop = scrollTop;
    if (isFocusInside) {
      const same = Array.from(content.querySelectorAll("a[aria-label]")).find(
        (link) => link.getAttribute("aria-label") === label,
      );
      (same ?? panel).focus({ preventScroll: true });
    }
  };

  // 已有的内容留着，错误说明放在最上面
  const showError = (url, text) => {
    const box = document.createElement("div");
    box.className = "panel-error";
    box.setAttribute("data-panel-error", "");
    box.setAttribute("role", "alert");
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "pk-btn";
    retry.setAttribute("data-variant", "outline");
    retry.setAttribute("data-size", "sm");
    retry.textContent = RETRY_TEXT;
    retry.addEventListener("click", () => {
      panel.focus({ preventScroll: true });
      load(url);
    });
    box.append(makeText(text), retry);
    content.querySelectorAll(`${ERROR_SELECTOR}, .panel-message`).forEach((element) => element.remove());
    content.prepend(box);
    content.scrollTop = 0;
  };

  const fetchBody = async (url, signal) => {
    // 登录过期时它抛 GateError，只在面板里说明，不刷新整页：列表里可能还有等着撤销的操作，小窗里可能有没保存的内容
    const { isOk, status, page } = await window.noteCueRequest.requestPage(url, undefined, false, signal);
    const body = page.querySelector(BODY_SELECTOR);
    if (!isOk || body === null) {
      throw new Error(`side-panel: 取不到面板内容，状态码 ${status}`);
    }
    return body;
  };

  // 连着点几次翻月时只认最后一次
  const load = async (url) => {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    content.setAttribute("aria-busy", "true");
    if (content.querySelector(BODY_SELECTOR) === null) {
      content.replaceChildren(makeText(LOADING_TEXT));
    }
    try {
      const body = await fetchBody(url, controller.signal);
      if (request === controller) {
        currentUrl = url;
        showBody(body);
      }
    } catch (error) {
      if (request === controller) {
        console.error("side-panel: 加载失败", error);
        showError(url, window.noteCueRequest.loadFailureText(error, ERROR_TEXT));
      }
    } finally {
      if (request === controller) {
        content.removeAttribute("aria-busy");
      }
    }
  };

  // ---------------------------------------------------------------- 开合

  const markBehind = () => {
    const isCovered = isOpen && fullscreenMedia.matches;
    document.querySelectorAll(BEHIND_SELECTOR).forEach((element) => {
      element.inert = isCovered;
    });
  };

  const syncState = () => {
    openers.forEach((opener) => opener.setAttribute("aria-expanded", String(isOpen)));
    markBehind();
  };

  const remember = () => {
    if (!overlayMedia.matches) {
      writeState(isOpen ? STATE_OPEN : STATE_CLOSED);
    }
  };

  const showPanel = () => {
    // 还在滑出时又打开：先让它收完，否则稍后的收尾会把面板藏起来
    motion?.settle(panel);
    isOpen = true;
    panel.inert = false;
    panel.hidden = false;
    syncState();
    load(currentUrl);
  };

  const hidePanel = () => {
    const finish = () => {
      panel.hidden = true;
      panel.inert = false;
    };
    isOpen = false;
    syncState();
    if (!motion) {
      finish();
      return;
    }
    // 滑出的这一小会儿里不能再点，也不能用 Tab 走进去
    panel.inert = true;
    motion.leave(panel, finish, MOTION_OPTIONS);
  };

  const open = () => {
    showPanel();
    motion?.enter(panel, MOTION_OPTIONS);
    remember();
    panel.focus({ preventScroll: true });
  };

  // 焦点回到图标条上的入口；手机上没有图标条，回到菜单按钮
  const close = () => {
    hidePanel();
    remember();
    const opener = openers.find((element) => !element.closest(SIDEBAR_SELECTOR) && element.checkVisibility());
    (opener ?? document.querySelector("[data-nav-toggle]"))?.focus({ preventScroll: true });
  };

  const { isPlainClick } = window.noteCueShell;

  openers.forEach((opener) => {
    opener.setAttribute("role", "button");
    opener.setAttribute("aria-controls", panel.id);
    opener.setAttribute("aria-expanded", "false");
    opener.addEventListener("click", (event) => {
      if (!isPlainClick(event)) {
        return;
      }
      event.preventDefault();
      // 手机上入口在抽屉里，先把抽屉收起
      opener.closest(SIDEBAR_SELECTOR)?.querySelector("[data-drawer-close]")?.click();
      if (isOpen) {
        close();
      } else {
        open();
      }
    });
    opener.addEventListener("keydown", (event) => {
      if (event.key === " ") {
        event.preventDefault();
        opener.click();
      }
    });
  });

  panel.querySelector("[data-panel-close]").addEventListener("click", close);

  content.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (link && isPlainClick(event) && link.pathname === new URL(currentUrl).pathname) {
      event.preventDefault();
      load(link.href);
    }
  });

  // app.js 与 calendar.js 先处理各自的菜单、卡片，收了什么就 preventDefault。
  // 焦点在别处输入时不抢；与内容并排时，焦点在内容里也不关，免得在列表里按 Esc 丢了面板。
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.isComposing || event.defaultPrevented || !isOpen) {
      return;
    }
    const active = document.activeElement;
    const isElsewhere = active !== document.body && !panel.contains(active) && !openers.includes(active);
    const isBusyElsewhere = isElsewhere && (!overlayMedia.matches || active.matches(TEXT_FIELD_SELECTOR));
    if (!isBusyElsewhere && document.querySelector("dialog[open]") === null) {
      event.preventDefault();
      close();
    }
  });

  // 在列表里确认、忽略、延后之后，「下一件事」与圆点可能变了；连着处理几条只取一次。
  // 不听 note-cue:swapped：它在打开事务、行刚收起还没提交时也会发，那时重取拿到的还是一样的内容
  document.addEventListener(SYNCED_EVENT, () => {
    window.clearTimeout(refreshTimer);
    refreshTimer = window.setTimeout(() => {
      if (isOpen) {
        load(currentUrl);
      }
    }, REFRESH_DELAY_MILLIS);
  });

  fullscreenMedia.addEventListener("change", markBehind);

  // 换页后保持打开不算「打开」，不播动效
  if (readState() === STATE_OPEN && !overlayMedia.matches) {
    showPanel();
  }
})();
