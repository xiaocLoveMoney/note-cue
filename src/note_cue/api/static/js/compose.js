// 新建事务的小窗（仿 Gmail 的写邮件窗口）：点 [data-compose-open]（js/keys.js 的 C 也是点它）时，
// 把 /items/new 页面里的 [data-compose] 取来放在右下角，可以最小化，手机上铺满屏幕。
// 提交仍是原来那张表单：成功后关掉小窗，由 js/live.js 更新列表并提示；校验失败只换表单，错误写在各栏下面。
// 没有脚本、或取不到表单时，按钮就是到 /items/new 的普通链接。
(function () {
  "use strict";

  const OPEN_SELECTOR = "[data-compose-open]";
  const SOURCE_SELECTOR = "[data-compose]";
  const FORM_SELECTOR = "[data-compose-form]";
  const ERROR_SELECTOR = "[data-compose-error]";
  const MINIMIZE_SELECTOR = "[data-compose-minimize]";
  const CLOSE_SELECTOR = "[data-compose-close]";
  const CANCEL_SELECTOR = "[data-compose-cancel]";
  const FIRST_FIELD_SELECTOR = "[name='title']";
  const MINIMIZED_ATTRIBUTE = "data-minimized";
  const WINDOW_CLASS = "compose-window";
  // js/live.js 收到后更新页面上的列表与导航，并显示 detail 里的文字
  const CHANGED_EVENT = "note-cue:changed";
  // 告诉服务端是小窗提交的：新建成功后只回 204，不跳到详情页（见 api/compose_routes.py）
  const IN_PLACE_FIELD = "in_place";
  const HTTP_NO_CONTENT = 204;
  const FULL_SCREEN_QUERY = "(max-width: 768px)";
  const OFFLINE_TEXT = "没连上服务器，还没有保存。填写的内容还在，请检查网络后再试一次。";
  const FAILED_TEXT = "没有保存成功。填写的内容还在，请过一会儿再试。";
  const DISCARD_TEXT = "填写的内容还没有保存，要放弃吗？";

  const fullScreen = window.matchMedia(FULL_SCREEN_QUERY);
  // 发请求、认出「登录已过期」都用 js/live.js 的，它在本文件之前载入
  const request = window.noteCueRequest;
  // 动效都经 js/motion.js；没有它时直接出现、直接消失
  const motion = window.noteCueMotion;
  let panel = null;
  // 已经关掉、还在下沉淡出的那个小窗
  let closingPanel = null;
  let opener = null;
  let isOpening = false;
  let isSaving = false;
  // 出错重显的表单里，填过的内容就是缺省值，不能靠比较缺省值判断，所以记着有没有改过
  let isDirty = false;
  // 收起时表单先淡出再换成标题条，是否最小化以它为准，不看 data-minimized
  let isMinimized = false;

  // ---------------------------------------------------------------- 开合

  // 铺满屏幕时后面的页面不能点，也不能用 Tab 走进去
  function syncBackground() {
    document.querySelector(".shell").inert = panel !== null && fullScreen.matches;
    if (isMinimized && fullScreen.matches) {
      expand();
    }
  }

  // 退场播完才调 done；没有动效时立刻调
  function leave(element, done) {
    if (motion) {
      motion.leave(element, done);
    } else {
      done();
    }
  }

  // 只改状态与按钮，外观由调用方改 data-minimized
  function markMinimized(isNowMinimized) {
    const button = panel.querySelector(MINIMIZE_SELECTOR);
    const label = isNowMinimized ? "展开" : "最小化";
    isMinimized = isNowMinimized;
    button.setAttribute("aria-expanded", String(!isNowMinimized));
    button.setAttribute("aria-label", label);
    button.title = label;
  }

  function minimize() {
    motion?.settle(panel);
    markMinimized(true);
    // 表单先下沉淡出，剩下的标题条再从底边升起
    leave(panel.querySelector(FORM_SELECTOR), function () {
      panel.setAttribute(MINIMIZED_ATTRIBUTE, "");
      motion?.enter(panel);
    });
  }

  function expand() {
    motion?.settle(panel);
    markMinimized(false);
    panel.removeAttribute(MINIMIZED_ATTRIBUTE);
    motion?.enter(panel);
  }

  function restore() {
    if (isMinimized) {
      expand();
    }
    panel.querySelector(FIRST_FIELD_SELECTOR).focus();
  }

  function removePanel() {
    const closed = panel;
    // 正在收成标题条时，先让它收完，它的收尾还要用到 panel
    motion?.settle(closed);
    closed.inert = true;
    closingPanel = closed;
    panel = null;
    isDirty = false;
    isMinimized = false;
    syncBackground();
    const isBack = opener && opener.isConnected && opener.getClientRects().length > 0;
    (isBack ? opener : document.getElementById("main")).focus({ preventScroll: true });
    opener = null;
    leave(closed, function () {
      closed.remove();
      closingPanel = null;
    });
  }

  function close() {
    if (!isSaving && (!isDirty || window.confirm(DISCARD_TEXT))) {
      removePanel();
    }
  }

  function show(source) {
    // 上一个还没消失时先收掉，页面上始终只有一个小窗
    if (closingPanel) {
      motion.settle(closingPanel);
    }
    panel = document.importNode(source, true);
    panel.classList.add(WINDOW_CLASS);
    panel.setAttribute("role", "dialog");
    panel.querySelectorAll(MINIMIZE_SELECTOR + ", " + CLOSE_SELECTOR).forEach(function (button) {
      button.hidden = false;
    });
    panel.addEventListener("click", onClick);
    panel.addEventListener("keydown", onKeydown);
    panel.addEventListener("submit", onSubmit);
    panel.addEventListener("input", function () {
      isDirty = true;
    });
    document.body.append(panel);
    syncBackground();
    motion?.enter(panel);
    panel.querySelector(FIRST_FIELD_SELECTOR).focus();
  }

  async function open(trigger) {
    if (isOpening) {
      return;
    }
    isOpening = true;
    const active = document.activeElement;
    opener = active && active !== document.body ? active : trigger;
    request.setBusy(true);
    try {
      const result = await request.requestPage(trigger.href);
      const source = result.page.querySelector(SOURCE_SELECTOR);
      if (!result.isOk || !source) {
        throw new Error("compose: 没有取到新建表单");
      }
      show(source);
    } catch (error) {
      console.error("compose: 打不开小窗，改为打开整页", error);
      window.location.assign(trigger.href);
    } finally {
      isOpening = false;
      request.setBusy(false);
    }
  }

  // ---------------------------------------------------------------- 提交

  function showError(text) {
    const box = panel.querySelector(ERROR_SELECTOR);
    box.textContent = text;
    box.hidden = false;
    box.scrollIntoView({ block: "nearest" });
  }

  function replaceForm(next) {
    panel.querySelector(FORM_SELECTOR).replaceWith(document.importNode(next, true));
    const target = panel.querySelector("[aria-invalid='true']") || panel.querySelector("[type='submit']");
    target.focus();
  }

  function savedText(title) {
    return "已新建「" + request.shorten(title.trim()) + "」，可以在「全部事务」里找到";
  }

  async function save(form) {
    const body = new URLSearchParams(new FormData(form));
    body.set(IN_PLACE_FIELD, "true");
    const button = form.querySelector("[type='submit']");
    isSaving = true;
    button.disabled = true;
    form.setAttribute("aria-busy", "true");
    panel.querySelector(ERROR_SELECTOR).hidden = true;
    request.setBusy(true);
    try {
      // 读属性而不是 form.action：表单里以后有同名字段也不会取错
      const result = await request.requestPage(form.getAttribute("action"), body);
      const next = result.page.querySelector(FORM_SELECTOR);
      if (result.status === HTTP_NO_CONTENT) {
        removePanel();
        document.dispatchEvent(new CustomEvent(CHANGED_EVENT, { detail: savedText(body.get("title")) }));
      } else if (next) {
        replaceForm(next);
      } else {
        showError(request.errorText(result.page, FAILED_TEXT));
      }
    } catch (error) {
      console.error("compose: 提交失败", error);
      // 登录过期也不离开：填写的内容留在小窗里，在别的标签页登录后回来还能提交
      showError(request.failureText(error, OFFLINE_TEXT));
    } finally {
      isSaving = false;
      button.disabled = false;
      form.removeAttribute("aria-busy");
      request.setBusy(false);
    }
  }

  // ---------------------------------------------------------------- 事件

  function onSubmit(event) {
    // 在这里就拦下：js/live.js 看到没拦的提交会先等别的操作交完再整页提交
    event.preventDefault();
    if (!isSaving) {
      save(event.target);
    }
  }

  function onClick(event) {
    if (!panel) {
      return;
    }
    if (event.target.closest(CLOSE_SELECTOR + ", " + CANCEL_SELECTOR)) {
      event.preventDefault();
      close();
    } else if (event.target.closest(MINIMIZE_SELECTOR)) {
      (isMinimized ? expand : minimize)();
    } else if (isMinimized) {
      restore();
    }
  }

  function onKeydown(event) {
    if (event.key === "Escape" && !event.isComposing) {
      // Esc 一次只收最上面的一层：后面的面板、菜单（js/side-panel.js、app.js）不能跟着收起
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (!event.metaKey && !event.ctrlKey && !event.altKey && !isMinimized) {
      // 焦点在展开的小窗的按钮上时，单键不能去操作后面列表里的事务；最小化之后照常
      event.stopPropagation();
    }
  }

  // 捕获阶段先接住：否则有没交完的操作时，js/live.js 会按普通链接整页跳过去
  document.addEventListener("click", function (event) {
    const trigger = event.target.closest(OPEN_SELECTOR);
    if (!trigger || !window.noteCueShell.isPlainClick(event)) {
      return;
    }
    event.preventDefault();
    const pageForm = document.querySelector("#main " + SOURCE_SELECTOR);
    if (document.documentElement.hasAttribute("data-drawer-open")) {
      document.querySelector("[data-drawer-close]").click();
    }
    if (panel) {
      restore();
    } else if (pageForm) {
      // 已经在新建页上，不再另开一个
      pageForm.querySelector(FIRST_FIELD_SELECTOR).focus();
    } else {
      open(trigger);
    }
  }, true);

  fullScreen.addEventListener("change", syncBackground);
  window.addEventListener("beforeunload", function (event) {
    if (panel && isDirty) {
      event.preventDefault();
    }
  });
})();
