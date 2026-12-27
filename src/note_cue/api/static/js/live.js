// 看板的就地更新（仿 Gmail）：处理一条事务后只换掉变了的几块，不整页刷新，滚动位置、筛选与勾选都留着。
// 约定（没有 JS 时表单照常整页提交，功能不缺）：
//   data-live="名字"        可以单独替换的一块；拿到新页面后按名字对号入座，只换内容
//   data-live-form="item"   单条「确认 / 忽略」：先收起这一行，左下角出现「已忽略 · 撤销」，过了撤销时间或离开页面时才提交
//   data-live-form="state"  星标、已读、延后，按提交的字段区分（is_starred / is_read / preset）。星标、已读先改界面再提交，
//                           失败时改回来；延后与单条确认一样先收起、过后提交，所以同样能撤销
//   data-live-form="bulk"   批量操作与批量撤销：立即提交（服务端自己能撤销）
//   data-live-form="save"   保存类表单：立即提交，成功后提示 data-saved-text，失败时把原因写在 data-form-error 里，已填内容不动
// 属性写在表单上；几个按钮合用一个表单时写在按钮上，以按钮的为准（见 lists/_row.html）。
// item 与 state 另要 data-item-id、data-item-title；事务所在的行或详情容器带 data-item，data-unread / data-starred 记当前状态。
// 单条操作延后提交而不是「提交后再反向操作」：服务端没有把单条反馈退回「待确认」的接口，
// 而改走批量接口虽然能撤销，这条反馈就不再作为学习样例了（见 consts/bulk_consts.FeedbackSource）；
// 延后也一样，反向操作恢复不了原来的延后时间。
(function () {
  "use strict";

  const REGION_SELECTOR = "[data-live]";
  const REGION_ATTRIBUTE = "data-live";
  const PANE_REGION = "pane";
  const NAV_REGION = "nav";
  const FORM_SELECTOR = "form[data-live-form]";
  const BULK_FORM_SELECTOR = "form[data-live-form='bulk']";
  const ITEM_SELECTOR = "[data-item]";
  const ROW_LINK_SELECTOR = "[data-row-link], .agenda-title, .pending-title";
  const PANE_ROW_SELECTOR = "[data-row-link]";
  const CURRENT_LINK_SELECTOR = "[data-row-link][aria-current]";
  const PANE_SELECTOR = "[data-pane]";
  const MENU_SELECTOR = "details[data-menu]";
  const TOAST_SELECTOR = "[data-toast]";
  const FORM_ERROR_SELECTOR = "[data-form-error]";
  const TEXT_FIELD_SELECTOR = "input:not([type='hidden']):not([type='checkbox']):not([type='radio']), textarea, select";
  const KIND_ITEM = "item";
  const KIND_STATE = "state";
  const KIND_BULK = "bulk";
  const KIND_SAVE = "save";
  const KIND_ATTRIBUTE = "data-live-form";
  const FIELD_STARRED = "is_starred";
  const FIELD_READ = "is_read";
  const FIELD_PRESET = "preset";
  const FIELD_UNTIL = "until";
  // 这两个预设都是去掉延后时间，提示与菜单里的说法一致
  const UNSNOOZE_TEXTS = { none: "已取消延后", dismiss: "已移出「延后到点」" };
  const ACTED_SNOOZE = "snooze";
  const ACTED_UNSNOOZE = "unsnooze";
  const ACTED_UNSTAR = "unstar";
  const ITEM_PARAM = "item";
  const RETURN_ITEM_FIELD = "return_item";
  const VERDICT_RELEVANT = "relevant";
  const INBOX_COUNT_SELECTOR = "[data-inbox-count]";
  const TOTAL_SELECTOR = "[data-live-total]";
  // 分组标题里的条数，与它数的那些行在同一个分组里
  const SECTION_SELECTOR = ".mail-section";
  const SECTION_COUNT_SELECTOR = "[data-section-count]";
  // 「1–50 / 共 57」，三个数另写在 data-first、data-last、data-total 上（templates/_macros.html 的 pager）
  const RANGE_SELECTOR = ".pager-range";
  // 页面内容换过、或行的显示变过；不代表服务端的数据变了
  const SWAPPED_EVENT = "note-cue:swapped";
  // 服务端的数据可能变了：操作提交成功、或重新取过页面。要另外取数据的脚本（js/side-panel.js）听它
  const SYNCED_EVENT = "note-cue:synced";
  const BUSY_EVENT = "note-cue:busy";
  // 别的脚本（js/compose.js）存好了东西：更新页面，并显示 detail 里的文字
  const CHANGED_EVENT = "note-cue:changed";
  const CSRF_FIELD = "csrf_token";
  // 没有副作用、又一定带 CSRF token 的页面
  const TOKEN_PAGE_PATH = "/items/new";
  // 头像菜单里的账号名：换 token 前用它确认登录的还是同一个账号
  const ACCOUNT_NAME_SELECTOR = ".account-name";
  const HTTP_FORBIDDEN = 403;
  // 被服务端带到这些页面（含子路径，如 /login/totp），说明请求没有执行；与 consts/web_consts.py 的同名路径一致
  const GATE_REASONS = {
    "/login": "登录已过期，需要重新登录",
    "/account/password": "需要先修改登录口令",
    "/account/totp": "需要先开启二步验证",
  };
  const INBOX_PATH = "/inbox";
  // 这些参数只是「上一次操作的提示」，留在地址里会让刷新和收藏重复显示它
  const NOTICE_PARAMS = ["bulk", "bulk_notice", "select", "notice", "done", "done_tier"];
  // 详情页地址里记着的上一条 / 下一条（consts/web_consts.py 的 DETAIL_*_PARAM）：服务端处理完才加上，不算换了一页
  const NEIGHBOR_PARAMS = ["prev", "next"];
  // 让服务端在返回的页面里写上结果；有脚本时由提示条说，不能再说一遍
  const RETURN_NOTICE_FIELD = "return_notice";
  const UNDO_MILLIS = 8000;
  const NOTICE_MILLIS = 20000;
  const MESSAGE_MILLIS = 6000;
  const TITLE_LIMIT = 20;
  // 与 css/list.css 一致：这个宽度以下只显示列表或详情中的一个
  const SINGLE_PANE_QUERY = "(max-width: 900px)";
  const OFFLINE_TEXT = "没连上服务器，刚才的操作没有保存。请检查网络后再试一次。";
  const FAILED_TEXT = "刚才的操作没有成功，列表已经换成最新的。";
  const DISCARD_TEXT = "改的内容还没有保存，要放弃吗？";
  // 动效（js/motion.js）：没有它时各处照常立即生效。<html> 上有这个标记才会真的播
  const motion = window.noteCueMotion;
  const MOTION_ATTRIBUTE = "data-motion";
  const DURATION_TOKEN = "--duration-base";
  const MILLIS_PER_SECOND = 1000;
  const LIST_REGION = "list";
  // 写在提示条上：正在倒计时，样式里的细进度条跟着走、跟着停（css/front.css）
  const COUNTDOWN_ATTRIBUTE = "data-countdown";
  const COUNTDOWN_RUNNING = "running";
  const COUNTDOWN_PAUSED = "paused";
  // 写在换过的一块上：还是原来那条，只是更新了内容，不必再淡入一次（css/detail.css）
  const REFRESHED_ATTRIBUTE = "data-refreshed";
  const EMPTY_SELECTOR = ".empty-state";
  // 空状态的图标带着它就会动一次（templates/lists/_empty.html）
  const PLAYING_CLASS = "is-playing";

  // ---------------------------------------------------------------- 请求（js/compose.js、js/side-panel.js 也用）

  class GateError extends Error {
    constructor(reason) {
      super(reason);
      this.name = "GateError";
      this.reason = reason;
    }
  }

  // fetch 会自己跟着跳转走，登录页、改口令页回的也是 200：只看状态码会把没执行的操作当成成功
  function checkGate(response) {
    const path = new URL(response.url).pathname;
    const gate = Object.keys(GATE_REASONS).find(function (prefix) {
      return path === prefix || path.startsWith(prefix + "/");
    });
    if (gate) {
      throw new GateError(GATE_REASONS[gate]);
    }
  }

  async function send(url, body, isKeptAlive, signal) {
    const options = { credentials: "same-origin", headers: { Accept: "text/html" }, signal: signal };
    if (body !== undefined) {
      options.method = "POST";
      options.body = body;
      options.keepalive = Boolean(isKeptAlive);
    }
    const response = await window.fetch(url, options);
    checkGate(response);
    return response;
  }

  function parse(html) {
    return new DOMParser().parseFromString(html, "text/html");
  }

  function accountName(root) {
    const name = root.querySelector(ACCOUNT_NAME_SELECTOR);
    return name ? name.textContent.trim() : "";
  }

  // 在别的标签页重新登录后，这一页上的 CSRF token 就作废了：换成新的，填好的内容才不用重填。换了返回 true。
  // 重新登录的是另一个账号时不换：这一页上的操作是给原来那个账号准备的，不能记到别人名下
  async function renewToken(body) {
    const page = parse(await (await send(TOKEN_PAGE_PATH)).text());
    const field = page.querySelector("[name='" + CSRF_FIELD + "']");
    const isSameAccount = accountName(page) === accountName(document);
    if (!field || !isSameAccount || field.value === body.get(CSRF_FIELD)) {
      return false;
    }
    document.querySelectorAll("[name='" + CSRF_FIELD + "']").forEach(function (input) {
      input.value = field.value;
    });
    body.set(CSRF_FIELD, field.value);
    return true;
  }

  /**
   * 取一个页面；带 body 时是提交表单。
   * @param {string} url 地址。
   * @param {URLSearchParams=} body 表单内容。
   * @param {boolean=} isKeptAlive 离开页面后也要发完。
   * @param {AbortSignal=} signal 中止后不再等，也不再解析。
   * @returns {Promise<{isOk: boolean, status: number, url: string, page: Document}>} url 是跟着跳转之后的地址。
   * @throws {GateError} 要先登录、改口令或开二步验证，请求没有执行。
   */
  async function requestPage(url, body, isKeptAlive, signal) {
    let response = await send(url, body, isKeptAlive, signal);
    if (body !== undefined && response.status === HTTP_FORBIDDEN && await renewToken(body)) {
      response = await send(url, body, isKeptAlive, signal);
    }
    return { isOk: response.ok, status: response.status, url: response.url, page: parse(await response.text()) };
  }

  // 提交没有成功时怎么说；offlineText 是没连上服务器时的说法
  function failureText(error, offlineText) {
    return error instanceof GateError
      ? error.reason + "。刚才的操作没有保存：请新开一个标签页完成后，回到这里再试一次。"
      : offlineText;
  }

  // 只是取内容没有取到时怎么说
  function loadFailureText(error, offlineText) {
    return error instanceof GateError ? error.reason + "，请刷新页面。" : offlineText;
  }

  // 服务端说明的出错原因；页面上没有时用 fallback
  function errorText(page, fallback) {
    const message = page.querySelector(".error-message");
    return message ? message.textContent.trim() : fallback;
  }

  function shorten(title) {
    const characters = Array.from(title);
    return characters.length > TITLE_LIMIT ? characters.slice(0, TITLE_LIMIT).join("") + "…" : title;
  }

  // 顶部进度条（app.js）
  function setBusy(isBusy) {
    document.dispatchEvent(new CustomEvent(BUSY_EVENT, { detail: isBusy }));
  }

  // 要放在下面的提前返回之前：没有列表的页面也用
  window.noteCueRequest = {
    GateError: GateError,
    requestPage: requestPage,
    failureText: failureText,
    loadFailureText: loadFailureText,
    errorText: errorText,
    shorten: shorten,
    setBusy: setBusy,
  };

  const snackbar = document.querySelector("[data-snackbar]");
  if (!snackbar || !document.querySelector(REGION_SELECTOR)) {
    return;
  }
  const snackbarText = snackbar.querySelector("[data-snackbar-text]");
  const snackbarUndo = snackbar.querySelector("[data-snackbar-undo]");

  // 等着提交的那一条；同一时间最多一条，下一次操作会先把它提交掉
  let staged = null;
  // 已经交出去、还没得到答复的单条操作，按先后顺序：这期间换上的列表里它们还在，要接着收起来
  let submitted = [];
  // 正在进行的批量操作：{ action, name, value, buttons }；没有时为 null。记在这里而不是只记在表单上，因为等答复时工具栏可能整块换新
  let bulkPending = null;
  // 「撤销」还在时来的提示，等它收起后再显示，免得把撤销的机会盖掉
  let waitingNotice = null;
  // 没成功的写操作数：换页前比较它，知道刚才等着的有没有提交成功
  let failureCount = 0;
  // 已经改了界面、还没得到服务器答复的星标与已读，按点击顺序
  let changes = [];
  // 所有写操作排队执行，保证先后顺序与点击顺序一致
  let queue = Promise.resolve();
  // 队列里还没做完的操作数，含正在做的
  let queuedCount = 0;
  // 提示条是否正在显示。不看 hidden：退场动画期间它还是 false
  let isSnackbarShown = false;
  // 最近一次操作的动画什么时候播完（performance.now 的时刻）
  let motionEndsAt = 0;
  // 已经到手、等动画播完再换上的答复：调用它就立即换上；没有时为 null
  let held = null;
  // 正等着操作交完好离开这一页：不再为动画停留
  let isLeaving = false;
  // 取消提示条、页面顶部提示的计时；还没有计时时什么都不做
  let cancelHide = function () {};
  // 鼠标、焦点进出提示条时调用：撤销的倒计时据此暂停或继续
  let syncCountdown = function () {};
  let cancelNotice = function () {};
  let selectToken = 0;
  let shownView = viewKey();

  // ---------------------------------------------------------------- 动效：行移动，等动画播完再换页面

  function settle(scope) {
    if (motion) {
      motion.settle(scope);
    }
  }

  // 播完退场动画再收尾；不能播时立即收尾
  function leaveThen(element, done) {
    if (motion) {
      motion.leave(element, done);
    } else {
      done();
    }
  }

  // token 写成 250ms 或 0.25s 都认
  function motionMillis() {
    const text = window.getComputedStyle(document.documentElement).getPropertyValue(DURATION_TOKEN).trim();
    const value = Number.parseFloat(text) || 0;
    return text.endsWith("ms") ? value : value * MILLIS_PER_SECOND;
  }

  function noteMotion() {
    motionEndsAt = performance.now() + motionMillis();
  }

  // mutate 里收起或放回 elements 这几行：它们滑走或滑回，同一块里的其他行补位。同一条在几块里都有时，只有看得见的第一块做动画
  function moveRows(elements, mutate) {
    const shown = elements.find(function (element) {
      return element.parentElement.getClientRects().length > 0;
    });
    if (!motion || !shown) {
      mutate();
      return;
    }
    motion.flip(shown.closest(REGION_SELECTOR), mutate);
    noteMotion();
  }

  // 还要等多久才能换上刚到的答复。换掉的行正在动的话，动画会被截断；答复通常几十毫秒就到，不等就几乎看不到动画。
  // 不能播动画、页面在后台、后面还有操作在排队时不等
  function swapMillisLeft() {
    const canPlay = Boolean(motion) && document.documentElement.hasAttribute(MOTION_ATTRIBUTE);
    if (!canPlay || document.hidden || isLeaving || queuedCount > 1) {
      return 0;
    }
    return Math.min(motionEndsAt - performance.now(), motionMillis());
  }

  // 把等着的答复立即换上。新的操作开始前、离开页面时都要先调它：提交与跳转不等动画
  function landHeld() {
    if (held) {
      held();
    }
  }

  // 操作成功后换页面用它：动画播完再执行 land。同时最多一份：又到了一份时先换上前一份，最后留下的总是最新的
  function landAfterMotion(land) {
    landHeld();
    const millis = swapMillisLeft();
    if (millis <= 0) {
      return Promise.resolve(land());
    }
    return new Promise(function (resolve, reject) {
      const timer = window.setTimeout(landHeld, millis);
      held = function () {
        held = null;
        window.clearTimeout(timer);
        try {
          resolve(land());
        } catch (error) {
          reject(error);
        }
      };
    });
  }

  // ---------------------------------------------------------------- 底部提示条

  function hideSnackbar() {
    cancelHide();
    if (!isSnackbarShown) {
      return;
    }
    isSnackbarShown = false;
    // 退场要放一会儿动画，这时已经不能撤销了：不藏起来的话，按 Z 会点中它，轮不到批量撤销（js/keys.js）
    snackbarUndo.hidden = true;
    leaveThen(snackbar, function () {
      snackbar.hidden = true;
      stopCountdown();
    });
  }

  // 时长由脚本交给样式，免得两边各写一个数
  function startCountdown() {
    stopCountdown();
    // 先算一次样式，紧接着的下一次倒计时才会从头开始
    snackbar.getBoundingClientRect();
    snackbar.style.setProperty("--undo-duration", UNDO_MILLIS + "ms");
    snackbar.setAttribute(COUNTDOWN_ATTRIBUTE, COUNTDOWN_RUNNING);
  }

  function stopCountdown() {
    snackbar.removeAttribute(COUNTDOWN_ATTRIBUTE);
    snackbar.style.removeProperty("--undo-duration");
    if (snackbar.style.length === 0) {
      snackbar.removeAttribute("style");
    }
  }

  function clearNotices() {
    document.querySelectorAll(TOAST_SELECTOR).forEach(function (toast) {
      toast.remove();
    });
  }

  // 鼠标停在提示上、或焦点在里面时不收起，免得正要点「撤销」它就没了
  function isHeld(element) {
    return element.matches(":hover") || element.contains(document.activeElement);
  }

  // 返回取消计时的函数
  function hideLater(element, millis, onHide) {
    let timer = window.setTimeout(function check() {
      if (!element.isConnected) {
        return;
      }
      if (isHeld(element)) {
        timer = window.setTimeout(check, MESSAGE_MILLIS);
        return;
      }
      onHide();
    }, millis);
    return function () {
      window.clearTimeout(timer);
    };
  }

  // 撤销的计时：停在提示条上时暂停，移开后接着走剩下的时间，细条跟着停和走。返回取消计时的函数
  function hideAfterCountdown(onHide) {
    let millisLeft = UNDO_MILLIS;
    let checkedAt = performance.now();
    let isPaused = false;
    let timer = 0;
    function check() {
      window.clearTimeout(timer);
      const now = performance.now();
      if (!isPaused) {
        millisLeft -= now - checkedAt;
      }
      checkedAt = now;
      isPaused = isHeld(snackbar);
      snackbar.setAttribute(COUNTDOWN_ATTRIBUTE, isPaused ? COUNTDOWN_PAUSED : COUNTDOWN_RUNNING);
      if (!isPaused && millisLeft <= 0) {
        onHide();
        return;
      }
      // 暂停时也隔一阵看一次：焦点所在的按钮被停用、藏起来时不一定有事件
      timer = window.setTimeout(check, isPaused ? MESSAGE_MILLIS : millisLeft);
    }
    startCountdown();
    check();
    syncCountdown = check;
    return function () {
      window.clearTimeout(timer);
      syncCountdown = function () {};
    };
  }

  function showSnackbar(text, options) {
    const settings = options || {};
    // 接着上一条显示（包括它正在退场）时只换文字，不重新滑入，免得连着处理时一直闪
    const wasVisible = !snackbar.hidden;
    clearNotices();
    cancelHide();
    settle(snackbar);
    snackbarText.textContent = text;
    snackbar.setAttribute("data-tone", settings.isError ? "warning" : "info");
    snackbarUndo.hidden = !settings.canUndo;
    snackbar.hidden = false;
    isSnackbarShown = true;
    if (settings.canUndo) {
      cancelHide = hideAfterCountdown(function () {
        hideSnackbar();
        flush();
      });
    } else {
      stopCountdown();
      cancelHide = hideLater(snackbar, MESSAGE_MILLIS, hideSnackbar);
    }
    if (motion && !wasVisible) {
      motion.enter(snackbar);
    }
  }

  // 除「撤销」以外的提示都走这里；几条都在等时只留一条，出错的优先
  function notify(text, options) {
    if (!staged) {
      showSnackbar(text, options);
    } else if (!waitingNotice || (options && options.isError) || !waitingNotice.isError) {
      waitingNotice = { text: text, isError: Boolean(options && options.isError) };
    }
  }

  function showWaitingNotice() {
    if (waitingNotice && !staged) {
      const notice = waitingNotice;
      waitingNotice = null;
      showSnackbar(notice.text, notice);
    }
  }

  function notifyFailure(text) {
    failureCount += 1;
    notify(text, { isError: true });
  }

  function dismissToast(toast) {
    leaveThen(toast, function () {
      toast.remove();
    });
  }

  function initNotices() {
    document.querySelectorAll(TOAST_SELECTOR).forEach(function (toast) {
      const close = toast.querySelector("[data-toast-close]");
      if (close) {
        close.hidden = false;
      }
      cancelNotice();
      cancelNotice = hideLater(toast, NOTICE_MILLIS, function () {
        dismissToast(toast);
      });
    });
  }

  // ---------------------------------------------------------------- 替换页面里的几块

  function isDirty(scope) {
    return Array.from(scope.querySelectorAll(TEXT_FIELD_SELECTOR)).some(function (field) {
      if (field.form && field.form.matches("[method='get']")) {
        return false;
      }
      if (field.tagName === "SELECT") {
        return Array.from(field.options).some(function (option) {
          return option.selected !== option.defaultSelected && field.value !== "";
        });
      }
      return field.value !== field.defaultValue;
    });
  }

  // 正在用的一块不换：菜单开着，或里面有改了没保存的内容
  function isInUse(region) {
    return Boolean(region.querySelector("details[data-menu][open]")) || isDirty(region);
  }

  function rememberFocus(region) {
    const active = document.activeElement;
    if (!active || active === document.body || !region.contains(active)) {
      return null;
    }
    const owner = active.closest(ITEM_SELECTOR);
    return {
      itemId: owner && region.contains(owner) ? owner.getAttribute("data-item") : null,
      name: active.getAttribute("name"),
      value: active.value,
      action: active.form ? active.form.getAttribute("action") : null,
      href: active.getAttribute("href"),
    };
  }

  // 换过内容后是新的按钮：按所在表单、名字和值找；星标、已读点过之后值会变，退一步只按名字
  function findControl(scope, saved) {
    if (!saved.name) {
      return null;
    }
    const controls = Array.from(scope.querySelectorAll("[name='" + saved.name + "']:not([type='hidden'])")).filter(function (control) {
      return control.form !== null && control.form.getAttribute("action") === saved.action;
    });
    return controls.find(function (control) {
      return control.value === saved.value;
    }) || controls[0] || null;
  }

  function restoreFocus(region, saved) {
    if (!saved) {
      return;
    }
    let target = null;
    if (saved.itemId) {
      const selector = "[data-item='" + saved.itemId + "']";
      // 详情页与右侧分屏里，换掉的这一块自己就是那条事务的容器
      const owner = region.matches(selector) ? region : region.querySelector(selector);
      target = owner && (findControl(owner, saved) || owner.querySelector(ROW_LINK_SELECTOR));
    } else if (saved.href) {
      target = Array.from(region.querySelectorAll("a[href]")).find(function (link) {
        return link.getAttribute("href") === saved.href;
      });
    } else {
      target = findControl(region, saved);
    }
    if (target) {
      target.focus({ preventScroll: true });
    }
  }

  function swapRegion(region, next) {
    const focus = rememberFocus(region);
    // 换之前就是空的：图标已经动过了，换成同样的内容不必再动一遍
    if (region.querySelector(EMPTY_SELECTOR)) {
      next.querySelectorAll(EMPTY_SELECTOR + " ." + PLAYING_CLASS).forEach(function (icon) {
        icon.classList.remove(PLAYING_CLASS);
      });
    }
    const checked = Array.from(region.querySelectorAll("input[type='checkbox'][form]:checked")).map(function (check) {
      return check.value;
    });
    const nodes = Array.from(next.childNodes).map(function (node) {
      return document.importNode(node, true);
    });
    region.toggleAttribute(REFRESHED_ATTRIBUTE, region.getAttribute("data-item") === next.getAttribute("data-item"));
    region.replaceChildren.apply(region, nodes);
    ["data-item", "data-acted", "data-status", "data-unread", "data-starred"].forEach(function (name) {
      const value = next.getAttribute(name);
      if (value === null) {
        region.removeAttribute(name);
      } else {
        region.setAttribute(name, value);
      }
    });
    region.querySelectorAll("input[type='checkbox'][form]").forEach(function (check) {
      check.checked = check.checked || checked.indexOf(check.value) !== -1;
    });
    restoreFocus(region, focus);
  }

  // except、only：不换、只换这几块的名字。isMoving：行会因此增减（批量处理），列表里留下的行滑到新位置
  function swap(page, options) {
    const settings = options || {};
    const pairs = [];
    document.querySelectorAll(REGION_SELECTOR).forEach(function (region) {
      const name = region.getAttribute(REGION_ATTRIBUTE);
      const next = page.querySelector("[" + REGION_ATTRIBUTE + "='" + name + "']");
      const isExcluded = Boolean(settings.except) && settings.except.indexOf(name) !== -1;
      const isWanted = !isExcluded && (!settings.only || settings.only.indexOf(name) !== -1);
      if (next && isWanted && (settings.isForced || !isInUse(region))) {
        settle(region);
        pairs.push({ region: region, next: next, name: name });
      }
    });
    // 还没得到答复的几条在新内容里还没收起，一起处理完再算位置，它们才不会闪回来、再滑走一遍
    function replace() {
      pairs.forEach(function (pair) {
        swapRegion(pair.region, pair.next);
      });
      changes.forEach(applyChange);
      unansweredActions().forEach(applyMark);
      markBulkBusy();
    }
    const list = pairs.find(function (pair) {
      return pair.name === LIST_REGION;
    });
    if (motion && settings.isMoving && list) {
      motion.flip(list.region, replace);
      noteMotion();
    } else {
      replace();
    }
    if (unansweredActions().length > 0) {
      announceMarked();
    }
    markCurrent();
    initNotices();
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
  }

  // ---------------------------------------------------------------- 请求

  function cleanUrl(href) {
    const url = new URL(href, window.location.href);
    NOTICE_PARAMS.forEach(function (name) {
      url.searchParams.delete(name);
    });
    return url;
  }

  // 参数先后不同仍是同一页：表单生成的地址与服务端重拼的，顺序未必一样
  function viewKey(href) {
    const url = cleanUrl(href || window.location.href);
    url.searchParams.sort();
    return url.pathname + url.search;
  }

  function isSameView(href) {
    return viewKey(href) === viewKey();
  }

  function setAddress(href, isNewEntry) {
    const url = cleanUrl(href).href;
    if (isNewEntry) {
      window.history.pushState(null, "", url);
    } else {
      window.history.replaceState(null, "", url);
    }
    shownView = viewKey();
  }

  function pageKey(href) {
    const url = cleanUrl(href);
    NEIGHBOR_PARAMS.forEach(function (name) {
      url.searchParams.delete(name);
    });
    return viewKey(url.href);
  }

  // 详情页处理完，这条可能已不在来源列表里，上一条 / 下一条只记在服务端返回的地址里：
  // 换上它，之后再刷新、再保存时箭头与 J / K 才不会丢
  function adoptNeighbors(href) {
    if (!isSameView(href) && pageKey(href) === pageKey(window.location.href)) {
      setAddress(href);
    }
  }

  // 同一个列表地址，右侧打开的换成现在这一条
  function withSelected(href) {
    const url = new URL(href);
    const selected = selectedId();
    if (selected === null) {
      url.searchParams.delete(ITEM_PARAM);
    } else {
      url.searchParams.set(ITEM_PARAM, selected);
    }
    return url.href;
  }

  function selectedId() {
    return new URLSearchParams(window.location.search).get(ITEM_PARAM);
  }

  function announceSynced() {
    document.dispatchEvent(new CustomEvent(SYNCED_EVENT));
  }

  // 等答复时用户可能又打开了别的事务：旧地址的内容不能用，按现在的地址重新取
  async function refresh() {
    const result = await requestCurrent();
    if (result.isOk) {
      await landAfterMotion(function () {
        // 等动画时又打开了别的事务，就再取一次
        return result.view === viewKey() ? showSynced(result.page) : refresh();
      });
    }
  }

  // 操作没有成功：界面要马上与服务端一致，不等动画
  async function refreshNow() {
    const result = await requestCurrent();
    if (result.isOk) {
      showSynced(result.page);
    }
  }

  async function requestCurrent() {
    let result = null;
    let view = null;
    do {
      view = viewKey();
      result = await requestPage(cleanUrl(window.location.href).href);
    } while (view !== viewKey());
    return { isOk: result.isOk, page: result.page, view: view };
  }

  function showSynced(page) {
    swap(page);
    announceSynced();
  }

  // 只换列表这一侧，右边正开着的那条不动。它可能是在服务器答复之后才打开的，新列表里还标着未读
  function swapBehindPane(page, options) {
    swap(page, Object.assign({ except: [PANE_REGION] }, options));
    const selected = selectedId();
    if (selected !== null) {
      setItemState(selected, FIELD_READ, true);
    }
  }

  // 等答复时用户又打开或收起了一条：答复里的未读数没算上它，可能比页面上的旧，侧栏要按现在的地址重新取
  async function swapMoved(page, isMoving) {
    swapBehindPane(page, { except: [PANE_REGION, NAV_REGION], isMoving: isMoving });
    try {
      const result = await requestCurrent();
      if (result.isOk) {
        swap(result.page, { only: [NAV_REGION] });
      }
    } catch (error) {
      // 操作本身已经成功，只是未读数暂时没更新，不能当成操作失败来提示
      console.error("live: 侧栏没有更新", error);
    }
  }

  function enqueue(task) {
    landHeld();
    queuedCount += 1;
    const run = queue.then(task);
    // 队列本身不能断：失败由各任务自己提示，这里只保证后面的继续执行
    queue = run.catch(function (error) {
      console.error("live: 操作失败", error);
    }).finally(function () {
      queuedCount -= 1;
    });
    return queue;
  }

  // ---------------------------------------------------------------- 单条确认 / 忽略 / 延后

  function itemElements(itemId) {
    return Array.from(document.querySelectorAll("[data-item='" + itemId + "']"));
  }

  // 界面上已经生效、服务端的数里还没算上的单条操作
  function unansweredActions() {
    return staged ? submitted.concat(staged) : submitted;
  }

  // 侧栏的未读数先减掉还没得到答复的几条，撤销时还原；换过页面片段后以服务端的数为准再减。同一条处理过两次只算一次
  function showInboxCount() {
    const counted = unansweredActions().filter(function (action) {
      return action.isCounted;
    }).map(function (action) {
      return action.itemId;
    });
    replaceBase(document.querySelector(INBOX_COUNT_SELECTOR), new Set(counted).size);
  }

  // 写法与 templates/_macros.html 的 pager 一致（tests/test_template_consts.py 比对）
  function rangeText(range, hiddenCount) {
    const total = Number(range.getAttribute("data-total")) - hiddenCount;
    const last = Math.min(Number(range.getAttribute("data-last")), total);
    const first = Math.min(Number(range.getAttribute("data-first")), last);
    return total === 0 ? "共 0" : first + "–" + last + " / 共 " + total;
  }

  // 元素里只有一个数：显示成服务端给的数减去 reducedBy
  function replaceBase(element, reducedBy) {
    if (!element) {
      return;
    }
    if (!element.hasAttribute("data-base")) {
      element.setAttribute("data-base", element.textContent);
    }
    element.textContent = String(Number(element.getAttribute("data-base")) - reducedBy);
  }

  // 收起来的行不算在总数里：标题旁的「N 件待确认」、右上角的「1–N / 共 N」与分组标题里的条数一起减。
  // 每次都从服务端给的数算起；换过页面片段后元素是新的，自然以新的数为准
  function showTotals() {
    const hiddenCount = document.querySelectorAll("[data-live='list'] " + ITEM_SELECTOR + "[hidden]").length;
    const range = document.querySelector(RANGE_SELECTOR);
    replaceBase(document.querySelector(TOTAL_SELECTOR), hiddenCount);
    if (range) {
      range.textContent = rangeText(range, hiddenCount);
    }
    document.querySelectorAll(SECTION_COUNT_SELECTOR).forEach(function (count) {
      replaceBase(count, count.closest(SECTION_SELECTOR).querySelectorAll(ITEM_SELECTOR + "[hidden]").length);
    });
  }

  function vanishes(element, acted) {
    return (element.getAttribute("data-vanish") || "").split(/\s+/).indexOf(acted) !== -1;
  }

  // 会因为这个操作收起来的行
  function vanishingRows(itemId, acted) {
    return itemElements(itemId).filter(function (element) {
      return vanishes(element, acted);
    });
  }

  function announceMarked() {
    showTotals();
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
  }

  // onHidden 在行收起之后、量新位置之前调用：要滚动列表就在这时滚，之后量到的是动画途中的位置
  function mark(action, onHidden) {
    moveRows(vanishingRows(action.itemId, action.acted), function () {
      applyMark(action);
      if (onHidden) {
        onHidden();
      }
    });
    announceMarked();
  }

  function applyMark(action) {
    showInboxCount();
    itemElements(action.itemId).forEach(function (element) {
      element.setAttribute("data-acted", action.acted);
      if (vanishes(element, action.acted)) {
        element.hidden = true;
      }
      const confirmed = element.querySelector("[data-confirmed-mark]");
      if (confirmed && action.isFeedback) {
        confirmed.hidden = action.acted !== VERDICT_RELEVANT;
      }
      // 收起来的行不能还留着勾选，否则接着做批量操作会把它带上
      element.querySelectorAll("[data-bulk-check]").forEach(function (check) {
        check.checked = false;
      });
    });
  }

  // 调用前 action 已经不在 staged 或 submitted 里
  function unmark(action) {
    moveRows(vanishingRows(action.itemId, action.acted), function () {
      showInboxCount();
      itemElements(action.itemId).forEach(function (element) {
        element.removeAttribute("data-acted");
        element.hidden = false;
        const confirmed = element.querySelector("[data-confirmed-mark]");
        if (confirmed && action.isFeedback) {
          confirmed.hidden = !action.wasConfirmed;
        }
      });
      // 同一条更早的操作还在等答复：退回到它的样子，不是退回到没处理过
      unansweredActions().filter(function (other) {
        return other.itemId === action.itemId;
      }).forEach(applyMark);
    });
    announceMarked();
  }

  function visibleRows() {
    return Array.from(document.querySelectorAll("[data-live='list'] " + ITEM_SELECTOR)).filter(function (row) {
      return !row.hidden;
    });
  }

  // 处理完一条接着看下一条；已经是最后一条时回到前一条
  function neighbourOf(itemId) {
    const rows = visibleRows();
    const index = rows.findIndex(function (row) {
      return row.getAttribute("data-item") === itemId;
    });
    return index === -1 ? null : rows[index + 1] || rows[index - 1] || null;
  }

  function verdictText(verdict, isRestore) {
    if (verdict !== VERDICT_RELEVANT) {
      return "已忽略";
    }
    return isRestore ? "已恢复" : "已确认";
  }

  function bodyOf(form, submitter) {
    const data = new FormData(form);
    if (submitter && submitter.name) {
      data.append(submitter.name, submitter.value);
    }
    data.delete(RETURN_NOTICE_FIELD);
    return new URLSearchParams(data);
  }

  // 按钮上的属性优先于表单上的：几百行共用一个表单时，是哪一条、做什么都写在按钮上
  function attributeOf(form, submitter, name) {
    const isOnSubmitter = submitter && submitter.hasAttribute(name);
    return (isOnSubmitter ? submitter : form).getAttribute(name);
  }

  function urlOf(form, submitter) {
    // 批量表单里有名为 action 的字段，form.action 取到的会是那个输入框，所以读属性
    return attributeOf(form, submitter, submitter && submitter.hasAttribute("formaction") ? "formaction" : "action");
  }

  function closeMenus() {
    document.querySelectorAll("details.cal-pop[open], " + MENU_SELECTOR + "[open]").forEach(function (menu) {
      menu.open = false;
    });
  }

  // 时间框里填过的内容已经取走，还原后这一块才会跟着更新（见 isInUse）
  function resetUntil(form) {
    form.querySelectorAll("[name='" + FIELD_UNTIL + "']").forEach(function (field) {
      field.value = field.defaultValue;
    });
  }

  // 同一条同一个操作已经在等提交，再来一次没有新的意思；延后除外，再点一次是换个时间
  function isAlreadyStaged(itemId, acted) {
    return staged !== null && staged.itemId === itemId && staged.acted === acted && acted !== ACTED_SNOOZE;
  }

  // 先只在界面上生效，过了撤销时间或离开页面时才提交
  function stage(form, submitter, action) {
    const itemId = attributeOf(form, submitter, "data-item-id");
    if (isAlreadyStaged(itemId, action.acted)) {
      closeMenus();
      return;
    }
    // 先把表单里的东西取出来：flush 会换上等着的答复，这个表单可能就不在页面上了
    const url = urlOf(form, submitter);
    const body = bodyOf(form, submitter);
    const title = attributeOf(form, submitter, "data-item-title");
    flush();
    const elements = itemElements(itemId);
    const hadFocus = elements.some(function (element) {
      return element.contains(document.activeElement);
    });
    const next = neighbourOf(itemId);
    const pane = document.querySelector(PANE_SELECTOR);
    staged = Object.assign({
      itemId: itemId,
      url: url,
      body: body,
      isCounted: elements.some(function (element) {
        // 收件箱里还有已逾期没处理的，也算在未读数里；别的列表上认不出它们，以提交后服务端的数为准
        const isInInbox = window.location.pathname === INBOX_PATH || element.getAttribute("data-status") === "pending";
        // 延后中的不在收件箱里，本来就没算进去
        return isInInbox && element.hasAttribute("data-unread") && !element.hasAttribute("data-snoozed");
      }),
      wasConfirmed: elements.some(function (element) {
        return Boolean(element.querySelector("[data-confirmed-mark]:not([hidden])"));
      }),
      wasShown: Boolean(pane) && pane.getAttribute("data-item") === itemId,
    }, action);
    resetUntil(form);
    closeMenus();
    mark(staged, function () {
      if (next && (hadFocus || staged.wasShown)) {
        next.scrollIntoView({ block: "nearest" });
      }
    });
    showSnackbar(action.text + "「" + shorten(title) + "」", { canUndo: true });
    if (!next) {
      return;
    }
    const link = next.querySelector(ROW_LINK_SELECTOR);
    if (link && hadFocus) {
      link.focus({ preventScroll: true });
    }
    if (link && staged.wasShown) {
      openInPane(link);
    }
  }

  function stageItem(form, submitter) {
    const verdict = attributeOf(form, submitter, "data-verdict");
    const label = submitter ? submitter.getAttribute("aria-label") || submitter.textContent : form.textContent;
    stage(form, submitter, { acted: verdict, isFeedback: true, text: verdictText(verdict, /^\s*恢复/.test(label)) });
  }

  function snoozeText(form, submitter) {
    const until = form.querySelector("[name='" + FIELD_UNTIL + "']");
    const isCustom = !submitter || !submitter.hasAttribute("data-snooze-text");
    return "已延后到 " + (isCustom ? until.value.replace("T", " ") : submitter.getAttribute("data-snooze-text"));
  }

  function stageSnooze(form, submitter, preset) {
    if (Object.hasOwn(UNSNOOZE_TEXTS, preset)) {
      stage(form, submitter, { acted: ACTED_UNSNOOZE, isFeedback: false, text: UNSNOOZE_TEXTS[preset] });
    } else {
      stage(form, submitter, { acted: ACTED_SNOOZE, isFeedback: false, text: snoozeText(form, submitter) });
    }
  }

  // 右侧打开的那一条可能在页面载入之后换过，提交时以现在的为准
  function syncReturnItem(body) {
    const selected = selectedId();
    if (selected) {
      body.set(RETURN_ITEM_FIELD, selected);
    } else {
      body.delete(RETURN_ITEM_FIELD);
    }
  }

  // 把等着的那一条交给服务器；isQuiet 为真时（马上要离开页面）成功后不再更新页面
  function flush(isQuiet) {
    landHeld();
    const action = staged;
    if (!action) {
      return queue;
    }
    staged = null;
    submitted.push(action);
    if (isSnackbarShown && !snackbarUndo.hidden) {
      hideSnackbar();
    }
    return enqueue(async function () {
      try {
        await submitStaged(action, isQuiet);
      } finally {
        showWaitingNotice();
      }
    });
  }

  function dropSubmitted(action) {
    submitted = submitted.filter(function (other) {
      return other !== action;
    });
  }

  function failSubmitted(action, text) {
    dropSubmitted(action);
    unmark(action);
    notifyFailure(text);
  }

  async function submitStaged(action, isQuiet) {
    let result = null;
    syncReturnItem(action.body);
    try {
      result = await requestPage(action.url, action.body);
    } catch (error) {
      console.error("live: 提交失败", error);
      failSubmitted(action, failureText(error, OFFLINE_TEXT));
      return;
    }
    if (!result.isOk) {
      failSubmitted(action, errorText(result.page, FAILED_TEXT));
      await refreshNow();
      return;
    }
    // 从这里起服务端的数已经算上它了
    dropSubmitted(action);
    if (isQuiet) {
      return;
    }
    await landAfterMotion(function () {
      adoptNeighbors(result.url);
      return isSameView(result.url) ? showSynced(result.page) : refresh();
    });
  }

  function undoStaged() {
    landHeld();
    const action = staged;
    if (!action) {
      return;
    }
    staged = null;
    hideSnackbar();
    showWaitingNotice();
    unmark(action);
    const row = itemElements(action.itemId).find(function (element) {
      return element.matches("[data-live='list'] *");
    });
    if (!row) {
      return;
    }
    const link = row.querySelector(ROW_LINK_SELECTOR);
    if (!link) {
      return;
    }
    link.focus({ preventScroll: true });
    row.scrollIntoView({ block: "nearest" });
    if (action.wasShown) {
      select(link);
    }
  }

  // ---------------------------------------------------------------- 星标与已读

  function setControl(control, isOn) {
    const label = control.getAttribute(isOn ? "data-label-on" : "data-label-off");
    control.value = String(!isOn);
    if (label) {
      control.setAttribute("aria-label", label);
      control.title = label;
    }
  }

  function setItemState(itemId, field, isOn) {
    const attribute = field === FIELD_STARRED ? "data-starred" : "data-unread";
    const isMarked = field === FIELD_STARRED ? isOn : !isOn;
    itemElements(itemId).forEach(function (element) {
      element.toggleAttribute(attribute, isMarked);
      element.querySelectorAll("[name='" + field + "']").forEach(function (control) {
        setControl(control, isOn);
      });
      const unread = element.querySelector("[data-unread-mark]");
      if (unread && field === FIELD_READ) {
        unread.hidden = isOn;
      }
    });
  }

  function applyChange(change) {
    setItemState(change.itemId, change.field, change.isOn);
    if (change.field !== FIELD_STARRED) {
      return;
    }
    itemElements(change.itemId).forEach(function (element) {
      if (vanishes(element, ACTED_UNSTAR)) {
        element.hidden = !change.isOn;
      }
    });
    showTotals();
  }

  // 点下去或失败改回来时用；换过页面后重新套用不必再动一遍，直接用 applyChange
  function showChange(change) {
    const moving = change.field === FIELD_STARRED ? vanishingRows(change.itemId, ACTED_UNSTAR) : [];
    moveRows(moving, function () {
      applyChange(change);
    });
    noteMotion();
  }

  function revertChange(change) {
    showChange({ itemId: change.itemId, field: change.field, isOn: !change.isOn });
  }

  // 加了星标、标为已读：刚换上来的那个图标动一下
  function playStateIcons(change) {
    if (!motion || !change.isOn) {
      return;
    }
    const selector = "[data-item-id='" + change.itemId + "'][name='" + change.field + "'] .when-on";
    document.querySelectorAll(selector).forEach(motion.playIcon);
  }

  function dropChange(change) {
    changes = changes.filter(function (other) {
      return other !== change;
    });
  }

  function dropItemParam() {
    const url = new URL(window.location.href);
    url.searchParams.delete(ITEM_PARAM);
    setAddress(url.href);
  }

  function changeState(form, submitter, body, field) {
    const change = {
      itemId: attributeOf(form, submitter, "data-item-id"),
      field: field,
      isOn: body.get(field) === "true",
      url: urlOf(form, submitter),
      body: body,
      isSent: false,
    };
    // 正开着的那一条标为未读后要收起来：地址里还有它的话，一刷新又成了已读
    const isClosing = field === FIELD_READ && !change.isOn && selectedId() === change.itemId;
    flush();
    // 取消星标的行要收起来，焦点不能留在里面：等答复换过列表它就没了
    const leavingRows = field === FIELD_STARRED && !change.isOn ? vanishingRows(change.itemId, ACTED_UNSTAR) : [];
    const hadFocus = leavingRows.some(function (row) {
      return row.contains(document.activeElement);
    });
    const next = hadFocus ? neighbourOf(change.itemId) : null;
    const nextLink = next && next.querySelector(ROW_LINK_SELECTOR);
    changes.push(change);
    showChange(change);
    if (nextLink) {
      nextLink.focus({ preventScroll: true });
    }
    playStateIcons(change);
    closeMenus();
    if (isClosing) {
      dropItemParam();
      markCurrent();
    }
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
    enqueue(function () {
      return change.isSent ? Promise.resolve() : sendChange(change, isClosing);
    });
  }

  async function sendChange(change, isClosing) {
    change.isSent = true;
    syncReturnItem(change.body);
    const sentView = viewKey();
    let result = null;
    try {
      result = await requestPage(change.url, change.body, true);
    } catch (error) {
      console.error("live: 提交失败", error);
      failChange(change, failureText(error, OFFLINE_TEXT));
      return;
    }
    if (!result.isOk) {
      failChange(change, errorText(result.page, FAILED_TEXT));
      await refreshNow();
      return;
    }
    dropChange(change);
    if (new URL(result.url).pathname !== window.location.pathname) {
      // 在详情页标为未读：服务端让回列表，留在这里会马上又变成已读
      window.location.assign(result.url);
      return;
    }
    await landAfterMotion(function () {
      const hasMoved = viewKey() !== sentView;
      adoptNeighbors(result.url);
      // 后面还有没提交的就先不换，免得刚点的又闪回去
      if (changes.length > 0) {
        return;
      }
      if (hasMoved) {
        return swapMoved(result.page);
      }
      if (isClosing) {
        swap(result.page, { isForced: true });
      } else {
        swapBehindPane(result.page);
      }
    });
  }

  function failChange(change, text) {
    dropChange(change);
    revertChange(change);
    // 同一条后面又点过的，以最后一次为准
    changes.forEach(applyChange);
    notifyFailure(text);
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
  }

  function submitState(form, submitter) {
    const body = bodyOf(form, submitter);
    const field = [FIELD_STARRED, FIELD_READ].find(function (name) {
      return body.has(name);
    });
    if (field) {
      changeState(form, submitter, body, field);
    } else {
      stageSnooze(form, submitter, body.get(FIELD_PRESET));
    }
  }

  // ---------------------------------------------------------------- 批量与保存

  // 批量操作进行中：页面上的批量按钮都停用。换过工具栏后是新的按钮，要再标一次
  function markBulkBusy() {
    if (!bulkPending) {
      return;
    }
    document.querySelectorAll(BULK_FORM_SELECTOR).forEach(function (form) {
      form.setAttribute("aria-busy", "true");
      form.querySelectorAll("button:not(:disabled)").forEach(function (button) {
        const isSubmitter = button.name === bulkPending.name && button.value === bulkPending.value;
        button.toggleAttribute("data-busy", isSubmitter && form.getAttribute("action") === bulkPending.action);
        button.disabled = true;
        bulkPending.buttons.push(button);
      });
    });
  }

  function clearBulkBusy() {
    if (!bulkPending) {
      return;
    }
    bulkPending.buttons.forEach(function (button) {
      button.disabled = false;
      button.removeAttribute("data-busy");
    });
    bulkPending = null;
    document.querySelectorAll(BULK_FORM_SELECTOR).forEach(function (form) {
      form.removeAttribute("aria-busy");
    });
  }

  function markSaveBusy(form, submitter) {
    const buttons = Array.from(form.querySelectorAll("button:not(:disabled)"));
    form.setAttribute("aria-busy", "true");
    buttons.forEach(function (button) {
      button.disabled = true;
    });
    if (submitter) {
      submitter.setAttribute("data-busy", "");
    }
    return function () {
      form.removeAttribute("aria-busy");
      buttons.forEach(function (button) {
        button.disabled = false;
      });
      if (submitter) {
        submitter.removeAttribute("data-busy");
      }
    };
  }

  function sendForm(form, submitter) {
    const isSave = form.getAttribute(KIND_ATTRIBUTE) === KIND_SAVE;
    const errorBox = form.querySelector(FORM_ERROR_SELECTOR);
    const savedText = form.getAttribute("data-saved-text");
    const url = urlOf(form, submitter);
    const body = bodyOf(form, submitter);
    const region = form.closest(REGION_SELECTOR);
    // 按钮一停用焦点就没了，要在这之前记
    const focus = region && rememberFocus(region);
    flush();
    resetUntil(form);
    closeMenus();
    if (errorBox) {
      errorBox.hidden = true;
    }
    let clearBusy = clearBulkBusy;
    if (isSave) {
      clearBusy = markSaveBusy(form, submitter);
    } else {
      // flush 可能刚换过工具栏，所以在它之后按现在的页面标
      bulkPending = {
        action: form.getAttribute("action"),
        name: submitter ? submitter.name : "",
        value: submitter ? submitter.value : "",
        buttons: [],
      };
      markBulkBusy();
    }
    setBusy(true);
    enqueue(async function () {
      if (!isSave) {
        syncReturnItem(body);
      }
      const sentView = viewKey();
      try {
        const result = await requestPage(url, body);
        if (!result.isOk) {
          if (errorBox) {
            errorBox.textContent = errorText(result.page, FAILED_TEXT);
            errorBox.hidden = false;
          } else {
            notifyFailure(errorText(result.page, FAILED_TEXT));
            await refreshNow();
          }
          return;
        }
        if (!isSave) {
          // 接着换上的是做完之后的页面，里面的按钮不用再停用
          clearBulkBusy();
        }
        const hasMoved = viewKey() !== sentView;
        adoptNeighbors(result.url);
        if (!isSave && !isSameView(result.url)) {
          // 批量处理后页码可能越界，服务端已经跳到最后一页：地址跟着变
          setAddress(hasMoved ? withSelected(result.url) : result.url);
        }
        // 等答复时又处理了一条：它的「撤销」和自动提交的计时不能收掉
        if (!staged) {
          hideSnackbar();
        }
        if (hasMoved) {
          await swapMoved(result.page, !isSave);
        } else {
          swap(result.page, { isForced: isSave, isMoving: !isSave });
        }
        announceSynced();
        if (savedText) {
          notify(savedText);
        }
      } catch (error) {
        console.error("live: 提交失败", error);
        notifyFailure(failureText(error, OFFLINE_TEXT));
      } finally {
        clearBusy();
        if (focus && document.activeElement === document.body) {
          restoreFocus(region, focus);
        }
        setBusy(false);
      }
    });
  }

  // ---------------------------------------------------------------- 右侧分屏：只换右栏

  function canLeavePane() {
    const pane = document.querySelector(PANE_SELECTOR);
    return !pane || !isDirty(pane) || window.confirm(DISCARD_TEXT);
  }

  function isSinglePane() {
    return window.matchMedia(SINGLE_PANE_QUERY).matches;
  }

  // 标出右侧打开的是哪一行；列表换过之后也要重标：操作的返回地址里未必还带着它
  function markCurrent() {
    if (!document.querySelector(PANE_SELECTOR)) {
      return;
    }
    const itemId = selectedId();
    document.querySelectorAll(PANE_ROW_SELECTOR).forEach(function (link) {
      if (itemId !== null && link.closest(ITEM_SELECTOR).getAttribute("data-item") === itemId) {
        link.setAttribute("aria-current", "true");
      } else {
        link.removeAttribute("aria-current");
      }
    });
  }

  // onLoaded 在换上右栏之后调用；onOpened 在服务器答复之后就调用，哪怕这时又打开了别的事务
  async function showInPane(href, onLoaded, onOpened) {
    selectToken += 1;
    const token = selectToken;
    setBusy(true);
    try {
      const response = await send(href);
      if (response.ok && onOpened) {
        onOpened();
      }
      // 按住 J / K 时前面的都过期了，不用下载完。请求本身不能中途取消：网慢时它可能还没到服务器，
      // 滑过的那条就不会记为已读
      if (token !== selectToken) {
        await response.body.cancel();
        return;
      }
      const html = await response.text();
      if (token !== selectToken) {
        return;
      }
      if (!response.ok) {
        window.location.assign(href);
        return;
      }
      swap(parse(html), { only: [PANE_REGION, NAV_REGION], isForced: true });
      onLoaded(document.querySelector(PANE_SELECTOR));
    } catch (error) {
      if (token !== selectToken) {
        return;
      }
      if (error instanceof GateError && !hasUnsent()) {
        // 要先登录：整页打开它，由服务端带过去。还有没提交的操作时不走，免得丢了也没人知道
        window.location.assign(href);
        return;
      }
      console.error("live: 载入事务失败", error);
      notify(loadFailureText(error, "没连上服务器，这条事务没有打开。请检查网络后再试一次。"), { isError: true });
    } finally {
      if (token === selectToken) {
        setBusy(false);
      }
    }
  }

  function select(link) {
    link.scrollIntoView({ block: "nearest" });
    return openInPane(link);
  }

  function openInPane(link) {
    // 先取出来：换上等着的答复之后，link 可能就不在页面上了
    const itemId = link.closest(ITEM_SELECTOR).getAttribute("data-item");
    const href = link.href;
    // 等着的答复比这次打开早，要先换上，否则它随后会盖掉更新的未读数
    landHeld();
    // 只显示一栏时打开详情相当于换了一页，后退要能回到列表
    setAddress(href, isSinglePane() && selectedId() === null);
    markCurrent();
    return showInPane(href, function (pane) {
      pane.scrollTop = 0;
      if (isSinglePane()) {
        pane.focus({ preventScroll: true });
        window.scrollTo(0, 0);
      }
    }, function () {
      // 服务器一答复就算读过了。之后又点过已读、未读的，以点的为准
      setItemState(itemId, FIELD_READ, true);
      changes.forEach(applyChange);
    });
  }

  // 收起详情后，焦点与滚动位置回到刚才打开的那一行
  function returnTo(link) {
    if (link && link.isConnected) {
      link.focus({ preventScroll: true });
      link.scrollIntoView({ block: "nearest" });
    }
  }

  function closePane(href) {
    landHeld();
    const link = document.querySelector(CURRENT_LINK_SELECTOR);
    setAddress(href);
    markCurrent();
    return showInPane(href, function () {
      returnTo(link);
    });
  }

  async function reload() {
    setBusy(true);
    try {
      await refresh();
    } catch (error) {
      console.error("live: 刷新失败", error);
      notify(loadFailureText(error, "没连上服务器，列表没有刷新。请检查网络后再试一次。"), { isError: true });
    } finally {
      setBusy(false);
    }
  }

  // ---------------------------------------------------------------- 事件

  // 还有没交给服务器的操作：换页前要等它们交完，免得新页面里它们还没生效
  function hasUnsent() {
    return staged !== null || changes.length > 0;
  }

  // 交完了再走；有没成功的就留下，让人看到原因，再点一次才离开
  function leaveAfterFlush(go) {
    const failuresBefore = failureCount;
    isLeaving = true;
    flush(true).then(function () {
      isLeaving = false;
      if (failureCount === failuresBefore) {
        go();
      }
    });
  }

  document.addEventListener("submit", function (event) {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement)) {
      return;
    }
    if (!form.matches(FORM_SELECTOR)) {
      if (hasUnsent() && !form.target) {
        event.preventDefault();
        const submitter = event.submitter;
        leaveAfterFlush(function () {
          form.requestSubmit(submitter);
        });
      }
      return;
    }
    event.preventDefault();
    if (form.getAttribute("aria-busy") === "true") {
      return;
    }
    const kind = attributeOf(form, event.submitter, KIND_ATTRIBUTE);
    if (kind === KIND_BULK && bulkPending) {
      return;
    }
    if (kind === KIND_ITEM) {
      stageItem(form, event.submitter);
    } else if (kind === KIND_STATE) {
      submitState(form, event.submitter);
    } else {
      sendForm(form, event.submitter);
    }
  });

  document.addEventListener("click", function (event) {
    if (event.target.closest("[data-toast-close]")) {
      dismissToast(event.target.closest(TOAST_SELECTOR));
      return;
    }
    const link = event.target.closest("a[href]");
    if (!link || !window.noteCueShell.isPlainClick(event) || event.defaultPrevented || link.target || link.origin !== window.location.origin) {
      return;
    }
    if (link.matches("[data-refresh]")) {
      event.preventDefault();
      flush();
      enqueue(reload);
      return;
    }
    const isInPlace = document.querySelector(PANE_SELECTOR) && link.matches(PANE_ROW_SELECTOR + ", [data-pane-close]");
    if (isInPlace) {
      event.preventDefault();
      if (!canLeavePane()) {
        return;
      }
      if (link.matches(PANE_ROW_SELECTOR)) {
        select(link);
      } else {
        closePane(link.href);
      }
      return;
    }
    if (hasUnsent()) {
      event.preventDefault();
      leaveAfterFlush(function () {
        window.location.assign(link.href);
      });
    }
  });

  document.addEventListener(CHANGED_EVENT, function (event) {
    flush();
    enqueue(reload);
    notify(event.detail);
  });

  snackbarUndo.addEventListener("click", undoStaged);
  ["mouseenter", "mouseleave", "focusin", "focusout"].forEach(function (name) {
    snackbar.addEventListener(name, function () {
      syncCountdown();
    });
  });
  snackbar.querySelector("[data-snackbar-close]").addEventListener("click", function () {
    hideSnackbar();
    flush();
  });

  // 关掉标签页、切到别的应用时没有机会再等了：立刻交给浏览器在后台发出去
  function sendNow() {
    landHeld();
    changes.filter(function (change) {
      return !change.isSent;
    }).forEach(function (change) {
      sendChange(change, false);
    });
    const action = staged;
    if (!action) {
      return;
    }
    staged = null;
    submitted.push(action);
    hideSnackbar();
    requestPage(action.url, action.body, true)
      .then(function (result) {
        if (!result.isOk) {
          failSubmitted(action, errorText(result.page, FAILED_TEXT));
          return;
        }
        dropSubmitted(action);
        announceSynced();
      })
      .catch(function (error) {
        console.error("live: 离开页面时提交失败", error);
        failSubmitted(action, failureText(error, OFFLINE_TEXT));
      })
      .finally(showWaitingNotice);
  }
  window.addEventListener("pagehide", sendNow);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") {
      sendNow();
    }
  });
  // 从详情页后退回来时页面是旧的，补一次更新
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      enqueue(refresh);
    }
  });
  // 只显示一栏时，浏览器的后退、前进在列表与详情之间切换；页内锚点也会触发，地址没变就不管
  window.addEventListener("popstate", function () {
    if (viewKey() === shownView) {
      return;
    }
    shownView = viewKey();
    const link = document.querySelector(CURRENT_LINK_SELECTOR);
    markCurrent();
    showInPane(window.location.href, function () {
      if (selectedId() === null) {
        returnTo(link);
      }
    });
  });

  const initial = cleanUrl(window.location.href);
  if (initial.href !== window.location.href) {
    window.history.replaceState(window.history.state, "", initial.href);
  }
  initNotices();
})();
