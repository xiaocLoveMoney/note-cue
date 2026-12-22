// 看板的就地更新（仿 Gmail）：处理一条事务后只换掉变了的几块，不整页刷新，滚动位置、筛选与勾选都留着。
// 约定（没有 JS 时表单照常整页提交，功能不缺）：
//   data-live="名字"        可以单独替换的一块；拿到新页面后按名字对号入座，只换内容
//   data-live-form="item"   单条「确认 / 忽略」：先收起这一行，底部出现「已忽略 · 撤销」，过了撤销时间或离开页面时才提交
//   data-live-form="bulk"   批量操作与批量撤销：立即提交（服务端自己能撤销）
//   data-live-form="save"   保存类表单：立即提交，成功后提示 data-saved-text，失败时把原因写在 data-form-error 里，已填内容不动
// 单条操作延后提交而不是「提交后再反向操作」：服务端没有把单条反馈退回「待确认」的接口，
// 而改走批量接口虽然能撤销，这条反馈就不再作为学习样例了（见 consts/bulk_consts.FeedbackSource）。
(function () {
  "use strict";

  const REGION_SELECTOR = "[data-live]";
  const REGION_ATTRIBUTE = "data-live";
  const FORM_SELECTOR = "form[data-live-form]";
  const ITEM_SELECTOR = "[data-item]";
  const ROW_LINK_SELECTOR = ".row-title, .agenda-title, .pending-title, [data-triage-row]";
  const TRIAGE_ROW_SELECTOR = "[data-triage-row]";
  const PANE_SELECTOR = "[data-triage-pane]";
  const TOAST_SELECTOR = "[data-toast]";
  const FORM_ERROR_SELECTOR = "[data-form-error]";
  const TEXT_FIELD_SELECTOR = "input:not([type='hidden']):not([type='checkbox']):not([type='radio']), textarea, select";
  const KIND_ITEM = "item";
  const KIND_SAVE = "save";
  const VERDICT_RELEVANT = "relevant";
  const INBOX_COUNT_SELECTOR = "[data-inbox-count]";
  const SWAPPED_EVENT = "note-cue:swapped";
  const BUSY_EVENT = "note-cue:busy";
  const LOGIN_PATH = "/login";
  // 这些参数只是「上一次操作的提示」，留在地址里会让刷新和收藏重复显示它
  const NOTICE_PARAMS = ["bulk", "bulk_notice", "select", "notice", "done", "done_tier"];
  const UNDO_MILLIS = 8000;
  const NOTICE_MILLIS = 20000;
  const MESSAGE_MILLIS = 6000;
  const TITLE_LIMIT = 20;
  const NARROW_QUERY = "(max-width: 1024px)";
  const OFFLINE_TEXT = "没连上服务器，刚才的操作没有保存。请检查网络后再试一次。";
  const FAILED_TEXT = "刚才的操作没有成功，列表已经换成最新的。";
  const DISCARD_TEXT = "改的内容还没有保存，要放弃吗？";

  const snackbar = document.querySelector("[data-snackbar]");
  if (!snackbar || !document.querySelector(REGION_SELECTOR)) {
    return;
  }
  const snackbarText = snackbar.querySelector("[data-snackbar-text]");
  const snackbarUndo = snackbar.querySelector("[data-snackbar-undo]");

  // 等着提交的那一条；同一时间最多一条，下一次操作会先把它提交掉
  let staged = null;
  // 所有写操作排队执行，保证先后顺序与点击顺序一致
  let queue = Promise.resolve();
  let hideTimer = null;
  let noticeTimer = null;
  let selectToken = 0;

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
      isCheckbox: active.type === "checkbox",
      href: active.getAttribute("href"),
    };
  }

  function restoreFocus(region, saved) {
    if (!saved) {
      return;
    }
    let target = null;
    if (saved.itemId) {
      const owner = region.querySelector("[data-item='" + saved.itemId + "']");
      target = owner && owner.querySelector(saved.isCheckbox ? "[type='checkbox']" : ROW_LINK_SELECTOR);
    } else if (saved.href) {
      target = Array.from(region.querySelectorAll("a[href]")).find(function (link) {
        return link.getAttribute("href") === saved.href;
      });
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
    ["data-item", "data-acted"].forEach(function (name) {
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
      const isWanted = !settings.only || settings.only === name;
      if (next && isWanted && (settings.isForced || !isInUse(region))) {
        swapRegion(region, next);
      }
    });
    if (staged) {
      mark(staged);
    }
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

  function isSameView(href) {
    const url = cleanUrl(href);
    const here = cleanUrl(window.location.href);
    return url.pathname === here.pathname && url.search === here.search;
  }

  async function requestPage(url, body) {
    const options = { credentials: "same-origin", headers: { Accept: "text/html" } };
    if (body !== undefined) {
      options.method = "POST";
      options.body = body;
    }
    const response = await window.fetch(url, options);
    if (new URL(response.url).pathname === LOGIN_PATH) {
      // 登录过期：带用户去登录，而不是把登录页塞进列表
      window.location.assign(response.url);
      return new Promise(function () {});
    }
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    return { isOk: response.ok, url: response.url, page: page };
  }

  async function refresh() {
    const result = await requestPage(cleanUrl(window.location.href).href);
    if (result.isOk) {
      swap(result.page);
    }
  }

  function errorText(page) {
    const message = page.querySelector(".error-message");
    return message ? message.textContent.trim() : FAILED_TEXT;
  }

  function enqueue(task) {
    const run = queue.then(task, task);
    // 队列本身不能断：失败由各任务自己提示，这里只保证后面的继续执行
    queue = run.catch(function (error) {
      console.error("live: 操作失败", error);
    });
    return queue;
  }

  // ---------------------------------------------------------------- 单条确认 / 忽略

  function itemElements(itemId) {
    return Array.from(document.querySelectorAll("[data-item='" + itemId + "']"));
  }

  // 提交前先把侧栏的待确认数减一，撤销时还原；换过页面片段后以服务端的数为准再减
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

  function mark(action) {
    showInboxCount(action.isPending);
    itemElements(action.itemId).forEach(function (element) {
      element.setAttribute("data-acted", action.verdict);
      const vanish = (element.getAttribute("data-vanish") || "").split(" ");
      if (vanish.indexOf(action.verdict) !== -1) {
        element.hidden = true;
      }
      const confirmed = element.querySelector("[data-confirmed-mark]");
      if (confirmed) {
        confirmed.hidden = action.verdict !== VERDICT_RELEVANT;
      }
      // 收起来的行不能还留着勾选，否则接着做批量操作会把它带上
      element.querySelectorAll("[data-bulk-check]").forEach(function (check) {
        check.checked = false;
      });
    });
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
  }

  function unmark(action) {
    showInboxCount(false);
    itemElements(action.itemId).forEach(function (element) {
      element.removeAttribute("data-acted");
      element.hidden = false;
      const confirmed = element.querySelector("[data-confirmed-mark]");
      if (confirmed) {
        confirmed.hidden = !action.wasConfirmed;
      }
    });
    document.dispatchEvent(new CustomEvent(SWAPPED_EVENT));
  }

  function visibleRows() {
    return Array.from(document.querySelectorAll("[data-live='list'] " + ITEM_SELECTOR)).filter(function (row) {
      return !row.hidden && row.offsetParent !== null;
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
    return new URLSearchParams(data);
  }

  function stageItem(form) {
    flush();
    const itemId = form.getAttribute("data-item-id");
    const verdict = form.getAttribute("data-verdict");
    const hadFocus = itemElements(itemId).some(function (element) {
      return element.contains(document.activeElement);
    });
    const next = neighbourOf(itemId);
    const pane = document.querySelector(PANE_SELECTOR);
    const isRestore = /恢复/.test(form.textContent);
    staged = {
      itemId: itemId,
      verdict: verdict,
      url: form.action,
      body: bodyOf(form),
      isPending: itemElements(itemId).some(function (element) {
        return element.getAttribute("data-status") === "pending";
      }),
      wasConfirmed: itemElements(itemId).some(function (element) {
        return Boolean(element.querySelector("[data-confirmed-mark]:not([hidden])"));
      }),
    };
    document.querySelectorAll("details.cal-pop[open]").forEach(function (pop) {
      pop.open = false;
    });
    mark(staged);
    showSnackbar(verdictText(verdict, isRestore) + "「" + shorten(form.getAttribute("data-item-title")) + "」", {
      canUndo: true,
    });
    if (next && pane && pane.getAttribute("data-item") === itemId) {
      select(next.querySelector(TRIAGE_ROW_SELECTOR));
    } else if (next && hadFocus) {
      const link = next.querySelector(ROW_LINK_SELECTOR);
      if (link) {
        link.focus({ preventScroll: true });
        next.scrollIntoView({ block: "nearest" });
      }
    }
  }

  // 把等着的那一条交给服务器；isQuiet 为真时（马上要离开页面）不再更新页面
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
      let result = null;
      const selected = new URLSearchParams(window.location.search).get("item");
      if (selected && action.body.has("return_item")) {
        action.body.set("return_item", selected);
      }
      try {
        result = await requestPage(action.url, action.body);
      } catch (error) {
        console.error("live: 提交失败", error);
        unmark(action);
        showSnackbar(OFFLINE_TEXT, { isError: true });
        return;
      }
      if (isQuiet) {
        return;
      }
      if (!result.isOk) {
        unmark(action);
        showSnackbar(errorText(result.page), { isError: true });
        await refresh();
        return;
      }
      if (isSameView(result.url)) {
        swap(result.page);
      } else {
        await refresh();
      }
    });
  }

  function undoStaged() {
    const action = staged;
    if (!action) {
      return;
    }
    staged = null;
    hideSnackbar();
    unmark(action);
    const row = itemElements(action.itemId).find(function (element) {
      return element.matches("[data-live='list'] *");
    });
    if (!row) {
      return;
    }
    const triageRow = row.querySelector(TRIAGE_ROW_SELECTOR);
    if (triageRow) {
      select(triageRow);
      return;
    }
    const link = row.querySelector(ROW_LINK_SELECTOR);
    if (link) {
      link.focus({ preventScroll: true });
    }
    row.scrollIntoView({ block: "nearest" });
  }

  // ---------------------------------------------------------------- 批量与保存

  function sendForm(form, submitter) {
    const isSave = form.getAttribute("data-live-form") === KIND_SAVE;
    const errorBox = form.querySelector(FORM_ERROR_SELECTOR);
    const savedText = form.getAttribute("data-saved-text");
    const url = submitter && submitter.hasAttribute("formaction") ? submitter.formAction : form.action;
    const body = bodyOf(form, submitter);
    const buttons = Array.from(form.querySelectorAll("button:not(:disabled)"));
    flush();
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
      try {
        const result = await requestPage(url, body);
        if (!result.isOk) {
          if (errorBox) {
            errorBox.textContent = errorText(result.page);
            errorBox.hidden = false;
          } else {
            showSnackbar(errorText(result.page), { isError: true });
            await refresh();
          }
          return;
        }
        if (!isSave && !isSameView(result.url)) {
          // 批量处理后页码可能越界，服务端已经跳到最后一页：地址跟着变
          window.history.replaceState(null, "", cleanUrl(result.url).href);
        }
        hideSnackbar();
        swap(result.page, { isForced: isSave });
        if (savedText) {
          showSnackbar(savedText);
        }
      } catch (error) {
        console.error("live: 提交失败", error);
        showSnackbar(OFFLINE_TEXT, { isError: true });
      } finally {
        form.removeAttribute("aria-busy");
        buttons.forEach(function (button) {
          button.disabled = false;
        });
        if (submitter) {
          submitter.removeAttribute("data-busy");
        }
        setBusy(false);
      }
    });
  }

  // ---------------------------------------------------------------- 分诊板式：只换右栏

  function canLeavePane() {
    const pane = document.querySelector(PANE_SELECTOR);
    return !pane || !isDirty(pane) || window.confirm(DISCARD_TEXT);
  }

  async function select(row) {
    if (!row) {
      return;
    }
    selectToken += 1;
    const token = selectToken;
    document.querySelectorAll(TRIAGE_ROW_SELECTOR + "[aria-current]").forEach(function (current) {
      current.removeAttribute("aria-current");
    });
    row.setAttribute("aria-current", "true");
    row.scrollIntoView({ block: "nearest" });
    setBusy(true);
    try {
      const result = await requestPage(row.href);
      if (token !== selectToken) {
        return;
      }
      if (!result.isOk) {
        window.location.assign(row.href);
        return;
      }
      window.history.replaceState(null, "", cleanUrl(row.href).href);
      swap(result.page, { only: "pane", isForced: true });
      const pane = document.querySelector(PANE_SELECTOR);
      pane.scrollTop = 0;
      if (window.matchMedia(NARROW_QUERY).matches) {
        pane.scrollIntoView({ block: "start" });
      }
    } catch (error) {
      console.error("live: 载入事务失败", error);
      showSnackbar("没连上服务器，这条事务没有打开。请检查网络后再试一次。", { isError: true });
    } finally {
      if (token === selectToken) {
        setBusy(false);
      }
    }
  }

  // ---------------------------------------------------------------- 事件

  document.addEventListener("submit", function (event) {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement)) {
      return;
    }
    if (!form.matches(FORM_SELECTOR)) {
      if (staged && !form.target) {
        // 换页前先把等着的那一条交出去，免得新页面里它还没处理
        event.preventDefault();
        const submitter = event.submitter;
        flush(true).then(function () {
          form.requestSubmit(submitter);
        });
      }
      return;
    }
    event.preventDefault();
    if (form.getAttribute("aria-busy") === "true") {
      return;
    }
    if (form.getAttribute("data-live-form") === KIND_ITEM) {
      stageItem(form);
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
    if (link.matches(TRIAGE_ROW_SELECTOR)) {
      event.preventDefault();
      if (canLeavePane()) {
        select(link);
      }
      return;
    }
    if (staged) {
      event.preventDefault();
      flush(true).then(function () {
        window.location.assign(link.href);
      });
    }
  });

  snackbarUndo.addEventListener("click", undoStaged);
  snackbar.querySelector("[data-snackbar-close]").addEventListener("click", function () {
    hideSnackbar();
    flush();
  });

  // 关掉标签页、切到别的应用时没有机会再等了：立刻交给浏览器在后台发出去
  function sendNow() {
    const action = staged;
    if (!action) {
      return;
    }
    staged = null;
    hideSnackbar();
    window.fetch(action.url, { method: "POST", body: action.body, credentials: "same-origin", keepalive: true })
      .then(function (response) {
        if (!response.ok) {
          throw new Error("status " + response.status);
        }
      })
      .catch(function (error) {
        console.error("live: 离开页面时提交失败", error);
        unmark(action);
        showSnackbar(OFFLINE_TEXT, { isError: true });
      });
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

  const initial = cleanUrl(window.location.href);
  if (initial.href !== window.location.href) {
    window.history.replaceState(window.history.state, "", initial.href);
  }
  initNotices();
})();
