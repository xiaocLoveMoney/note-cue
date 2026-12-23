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
  const FORM_SELECTOR = "form[data-live-form]";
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
  const ITEM_PARAM = "item";
  const RETURN_ITEM_FIELD = "return_item";
  const VERDICT_RELEVANT = "relevant";
  const INBOX_COUNT_SELECTOR = "[data-inbox-count]";
  const TOTAL_ATTRIBUTE = "data-live-total";
  const RANGE_PATTERN = /^(\d+)–(\d+) \/ 共 (\d+)$/;
  const SWAPPED_EVENT = "note-cue:swapped";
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

  async function send(url, body, isKeptAlive) {
    const options = { credentials: "same-origin", headers: { Accept: "text/html" } };
    if (body !== undefined) {
      options.method = "POST";
      options.body = body;
      options.keepalive = Boolean(isKeptAlive);
    }
    const response = await window.fetch(url, options);
    checkGate(response);
    return response;
  }

  async function parse(response) {
    return new DOMParser().parseFromString(await response.text(), "text/html");
  }

  function accountName(root) {
    const name = root.querySelector(ACCOUNT_NAME_SELECTOR);
    return name ? name.textContent.trim() : "";
  }

  // 在别的标签页重新登录后，这一页上的 CSRF token 就作废了：换成新的，填好的内容才不用重填。换了返回 true。
  // 重新登录的是另一个账号时不换：这一页上的操作是给原来那个账号准备的，不能记到别人名下
  async function renewToken(body) {
    const page = await parse(await send(TOKEN_PAGE_PATH));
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
   * @returns {Promise<{isOk: boolean, url: string, page: Document}>} url 是跟着跳转之后的地址。
   * @throws {GateError} 要先登录、改口令或开二步验证，请求没有执行。
   */
  async function requestPage(url, body, isKeptAlive) {
    let response = await send(url, body, isKeptAlive);
    if (body !== undefined && response.status === HTTP_FORBIDDEN && await renewToken(body)) {
      response = await send(url, body, isKeptAlive);
    }
    return { isOk: response.ok, url: response.url, page: await parse(response) };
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

  window.noteCueRequest = {
    GateError: GateError,
    checkGate: checkGate,
    requestPage: requestPage,
    failureText: failureText,
    loadFailureText: loadFailureText,
  };

  const snackbar = document.querySelector("[data-snackbar]");
  if (!snackbar || !document.querySelector(REGION_SELECTOR)) {
    return;
  }
  const snackbarText = snackbar.querySelector("[data-snackbar-text]");
  const snackbarUndo = snackbar.querySelector("[data-snackbar-undo]");

  // 等着提交的那一条；同一时间最多一条，下一次操作会先把它提交掉
  let staged = null;
  // 「撤销」还在时来的提示，等它收起后再显示，免得把撤销的机会盖掉
  let waitingNotice = null;
  // 没成功的写操作数：换页前比较它，知道刚才等着的有没有提交成功
  let failureCount = 0;
  // 已经改了界面、还没得到服务器答复的星标与已读，按点击顺序
  let changes = [];
  // 所有写操作排队执行，保证先后顺序与点击顺序一致
  let queue = Promise.resolve();
  let hideTimer = null;
  let noticeTimer = null;
  let selectToken = 0;
  let shownView = viewKey();

  function setBusy(isBusy) {
    document.dispatchEvent(new CustomEvent(BUSY_EVENT, { detail: isBusy }));
  }

  // ---------------------------------------------------------------- 底部提示条

  function hideSnackbar() {
    window.clearTimeout(hideTimer);
    snackbar.hidden = true;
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

  function hideLater(element, millis, onHide) {
    return window.setTimeout(function check() {
      if (!element.isConnected || element.hidden) {
        return;
      }
      if (isHeld(element)) {
        hideTimer = window.setTimeout(check, MESSAGE_MILLIS);
        return;
      }
      onHide();
    }, millis);
  }

  function showSnackbar(text, options) {
    const settings = options || {};
    clearNotices();
    window.clearTimeout(hideTimer);
    snackbarText.textContent = text;
    snackbar.setAttribute("data-tone", settings.isError ? "warning" : "info");
    snackbarUndo.hidden = !settings.canUndo;
    snackbar.hidden = false;
    hideTimer = hideLater(snackbar, settings.canUndo ? UNDO_MILLIS : MESSAGE_MILLIS, function () {
      hideSnackbar();
      flush();
    });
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

  function initNotices() {
    document.querySelectorAll(TOAST_SELECTOR).forEach(function (toast) {
      const close = toast.querySelector("[data-toast-close]");
      if (close) {
        close.hidden = false;
      }
      window.clearTimeout(noticeTimer);
      noticeTimer = window.setTimeout(function check() {
        if (isHeld(toast)) {
          noticeTimer = window.setTimeout(check, MESSAGE_MILLIS);
          return;
        }
        toast.remove();
      }, NOTICE_MILLIS);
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
    const checked = Array.from(region.querySelectorAll("input[type='checkbox'][form]:checked")).map(function (check) {
      return check.value;
    });
    const nodes = Array.from(next.childNodes).map(function (node) {
      return document.importNode(node, true);
    });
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

  function swap(page, options) {
    const settings = options || {};
    document.querySelectorAll(REGION_SELECTOR).forEach(function (region) {
      const name = region.getAttribute(REGION_ATTRIBUTE);
      const next = page.querySelector("[" + REGION_ATTRIBUTE + "='" + name + "']");
      const isWanted = settings.except !== name && (!settings.only || settings.only.indexOf(name) !== -1);
      if (next && isWanted && (settings.isForced || !isInUse(region))) {
        swapRegion(region, next);
      }
    });
    changes.forEach(applyChange);
    if (staged) {
      mark(staged);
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

  function viewKey(href) {
    const url = cleanUrl(href || window.location.href);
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
    // 服务端重拼地址时参数的先后可能与原来不同
    url.searchParams.sort();
    return url.pathname + url.search;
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

  // 等答复时用户可能又打开了别的事务：旧地址的内容不能用，按现在的地址重新取
  async function refresh(options) {
    let result = null;
    let view = null;
    do {
      view = viewKey();
      result = await requestPage(cleanUrl(window.location.href).href);
    } while (view !== viewKey());
    if (result.isOk) {
      swap(result.page, options);
    }
  }

  // 只换列表这一侧，右边正开着的那条不动。它可能是在服务器答复之后才打开的，新列表里还标着未读
  function swapBehindPane(page) {
    swap(page, { except: PANE_REGION });
    const selected = selectedId();
    if (selected !== null) {
      setItemState(selected, FIELD_READ, true);
    }
  }

  function errorText(page) {
    const message = page.querySelector(".error-message");
    return message ? message.textContent.trim() : FAILED_TEXT;
  }

  function enqueue(task) {
    const run = queue.then(task);
    // 队列本身不能断：失败由各任务自己提示，这里只保证后面的继续执行
    queue = run.catch(function (error) {
      console.error("live: 操作失败", error);
    });
    return queue;
  }

  // ---------------------------------------------------------------- 单条确认 / 忽略 / 延后

  function itemElements(itemId) {
    return Array.from(document.querySelectorAll("[data-item='" + itemId + "']"));
  }

  // 提交前先把侧栏的未读数减一，撤销时还原；换过页面片段后以服务端的数为准再减
  function showInboxCount(isReduced) {
    const counter = document.querySelector(INBOX_COUNT_SELECTOR);
    if (!counter) {
      return;
    }
    if (!counter.hasAttribute("data-base")) {
      counter.setAttribute("data-base", counter.textContent);
    }
    counter.textContent = String(Number(counter.getAttribute("data-base")) - (isReduced ? 1 : 0));
  }

  function rangeText(base, hiddenCount) {
    const range = RANGE_PATTERN.exec(base);
    if (!range) {
      return base;
    }
    const total = Number(range[3]) - hiddenCount;
    const last = Math.min(Number(range[2]), total);
    return total === 0 ? "共 0" : Math.min(Number(range[1]), last) + "–" + last + " / 共 " + total;
  }

  function replaceBase(element, makeText) {
    if (!element) {
      return;
    }
    if (!element.hasAttribute("data-base")) {
      element.setAttribute("data-base", element.textContent);
    }
    element.textContent = makeText(element.getAttribute("data-base"));
  }

  // 收起来的行不算在总数里：标题旁的「N 件待确认」与右上角的「1–N / 共 N」一起减。
  // 每次都从服务端给的文字算起；换过页面片段后元素是新的，自然以新的数为准
  function showTotals() {
    const hiddenCount = document.querySelectorAll("[data-live='list'] " + ITEM_SELECTOR + "[hidden]").length;
    const summary = document.querySelector("[" + TOTAL_ATTRIBUTE + "]");
    replaceBase(summary, function (base) {
      const total = summary.getAttribute(TOTAL_ATTRIBUTE);
      return base.replace(total, String(Number(total) - hiddenCount));
    });
    replaceBase(document.querySelector(".pager-range"), function (base) {
      return rangeText(base, hiddenCount);
    });
  }

  function vanishes(element, acted) {
    return (element.getAttribute("data-vanish") || "").split(/\s+/).indexOf(acted) !== -1;
  }

  function mark(action) {
    showInboxCount(action.isCounted);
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
    showTotals();
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
  }

  function unmark(action) {
    showInboxCount(false);
    itemElements(action.itemId).forEach(function (element) {
      element.removeAttribute("data-acted");
      element.hidden = false;
      const confirmed = element.querySelector("[data-confirmed-mark]");
      if (confirmed && action.isFeedback) {
        confirmed.hidden = !action.wasConfirmed;
      }
    });
    showTotals();
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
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

  function shorten(title) {
    const characters = Array.from(title);
    return characters.length > TITLE_LIMIT ? characters.slice(0, TITLE_LIMIT).join("") + "…" : title;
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
    flush();
    const elements = itemElements(itemId);
    const hadFocus = elements.some(function (element) {
      return element.contains(document.activeElement);
    });
    const next = neighbourOf(itemId);
    const pane = document.querySelector(PANE_SELECTOR);
    staged = Object.assign({
      itemId: itemId,
      url: urlOf(form, submitter),
      body: bodyOf(form, submitter),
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
    mark(staged);
    showSnackbar(action.text + "「" + shorten(attributeOf(form, submitter, "data-item-title")) + "」", { canUndo: true });
    if (!next) {
      return;
    }
    const link = next.querySelector(ROW_LINK_SELECTOR);
    if (link && hadFocus) {
      link.focus({ preventScroll: true });
      next.scrollIntoView({ block: "nearest" });
    }
    if (link && staged.wasShown) {
      select(link);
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
    const action = staged;
    if (!action) {
      return queue;
    }
    staged = null;
    if (!snackbar.hidden && !snackbarUndo.hidden) {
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

  async function submitStaged(action, isQuiet) {
    let result = null;
    syncReturnItem(action.body);
    try {
      result = await requestPage(action.url, action.body);
    } catch (error) {
      console.error("live: 提交失败", error);
      unmark(action);
      notifyFailure(failureText(error, OFFLINE_TEXT));
      return;
    }
    if (!result.isOk) {
      unmark(action);
      notifyFailure(errorText(result.page));
      await refresh();
      return;
    }
    if (isQuiet) {
      return;
    }
    adoptNeighbors(result.url);
    if (isSameView(result.url)) {
      swap(result.page);
    } else {
      await refresh();
    }
  }

  function undoStaged() {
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
      if (vanishes(element, "unstar")) {
        element.hidden = !change.isOn;
      }
    });
    showTotals();
  }

  function revertChange(change) {
    applyChange({ itemId: change.itemId, field: change.field, isOn: !change.isOn });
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
    changes.push(change);
    applyChange(change);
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
      failChange(change, errorText(result.page));
      await refresh();
      return;
    }
    changes = changes.filter(function (other) {
      return other !== change;
    });
    if (new URL(result.url).pathname !== window.location.pathname) {
      // 在详情页标为未读：服务端让回列表，留在这里会马上又变成已读
      window.location.assign(result.url);
      return;
    }
    adoptNeighbors(result.url);
    // 后面还有没提交的就先不换，免得刚点的又闪回去
    if (changes.length > 0) {
      return;
    }
    if (isClosing && viewKey() === sentView) {
      swap(result.page, { isForced: true });
    } else {
      swapBehindPane(result.page);
    }
  }

  function failChange(change, text) {
    changes = changes.filter(function (other) {
      return other !== change;
    });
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

  function sendForm(form, submitter) {
    const isSave = form.getAttribute(KIND_ATTRIBUTE) === KIND_SAVE;
    const errorBox = form.querySelector(FORM_ERROR_SELECTOR);
    const savedText = form.getAttribute("data-saved-text");
    const url = urlOf(form, submitter);
    const body = bodyOf(form, submitter);
    const buttons = Array.from(form.querySelectorAll("button:not(:disabled)"));
    const region = form.closest(REGION_SELECTOR);
    // 按钮一停用焦点就没了，要在这之前记
    const focus = region && rememberFocus(region);
    flush();
    resetUntil(form);
    closeMenus();
    if (errorBox) {
      errorBox.hidden = true;
    }
    form.setAttribute("aria-busy", "true");
    buttons.forEach(function (button) {
      button.disabled = true;
    });
    if (submitter) {
      submitter.setAttribute("data-busy", "");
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
            errorBox.textContent = errorText(result.page);
            errorBox.hidden = false;
          } else {
            notifyFailure(errorText(result.page));
            await refresh();
          }
          return;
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
          swapBehindPane(result.page);
        } else {
          swap(result.page, { isForced: isSave });
        }
        if (savedText) {
          notify(savedText);
        }
      } catch (error) {
        console.error("live: 提交失败", error);
        notifyFailure(failureText(error, OFFLINE_TEXT));
      } finally {
        form.removeAttribute("aria-busy");
        buttons.forEach(function (button) {
          button.disabled = false;
        });
        if (submitter) {
          submitter.removeAttribute("data-busy");
        }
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

  async function showInPane(href, onLoaded) {
    selectToken += 1;
    const token = selectToken;
    setBusy(true);
    try {
      const result = await requestPage(href);
      if (token !== selectToken) {
        return;
      }
      if (!result.isOk) {
        window.location.assign(href);
        return;
      }
      swap(result.page, { only: [PANE_REGION, "nav"], isForced: true });
      onLoaded(document.querySelector(PANE_SELECTOR));
    } catch (error) {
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
    if (!link) {
      return Promise.resolve();
    }
    const itemId = link.closest(ITEM_SELECTOR).getAttribute("data-item");
    // 只显示一栏时打开详情相当于换了一页，后退要能回到列表
    setAddress(link.href, isSinglePane() && selectedId() === null);
    markCurrent();
    link.scrollIntoView({ block: "nearest" });
    return showInPane(link.href, function (pane) {
      setItemState(itemId, FIELD_READ, true);
      pane.scrollTop = 0;
      if (isSinglePane()) {
        pane.focus({ preventScroll: true });
        window.scrollTo(0, 0);
      }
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
    flush(true).then(function () {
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
      event.target.closest(TOAST_SELECTOR).remove();
      return;
    }
    const link = event.target.closest("a[href]");
    const isPlainClick = event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    if (!link || !isPlainClick || event.defaultPrevented || link.target || link.origin !== window.location.origin) {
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
      if (canLeavePane()) {
        (link.matches(PANE_ROW_SELECTOR) ? select : closePane)(link.matches(PANE_ROW_SELECTOR) ? link : link.href);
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
  snackbar.querySelector("[data-snackbar-close]").addEventListener("click", function () {
    hideSnackbar();
    flush();
  });

  // 关掉标签页、切到别的应用时没有机会再等了：立刻交给浏览器在后台发出去
  function sendNow() {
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
    hideSnackbar();
    requestPage(action.url, action.body, true)
      .then(function (result) {
        if (!result.isOk) {
          unmark(action);
          notifyFailure(errorText(result.page));
        }
      })
      .catch(function (error) {
        console.error("live: 离开页面时提交失败", error);
        unmark(action);
        notifyFailure(failureText(error, OFFLINE_TEXT));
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
