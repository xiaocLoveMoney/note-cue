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
  const BUSY_EVENT = "note-cue:busy";
  // js/live.js 收到后更新页面上的列表与导航，并显示 detail 里的文字
  const CHANGED_EVENT = "note-cue:changed";
  const LOGIN_PATH = "/login";
  const DETAIL_PATTERN = /^\/items\/\d+$/;
  const TITLE_LIMIT = 20;
  const FULL_SCREEN_QUERY = "(max-width: 768px)";
  const OFFLINE_TEXT = "没连上服务器，还没有保存。填写的内容还在，请检查网络后再试一次。";
  const FAILED_TEXT = "没有保存成功。填写的内容还在，请过一会儿再试。";
  const DISCARD_TEXT = "填写的内容还没有保存，要放弃吗？";

  const fullScreen = window.matchMedia(FULL_SCREEN_QUERY);
  let panel = null;
  let opener = null;
  let isOpening = false;
  let isSaving = false;
  // 出错重显的表单里，填过的内容就是缺省值，不能靠比较缺省值判断，所以记着有没有改过
  let isDirty = false;

  function setBusy(isBusy) {
    document.dispatchEvent(new CustomEvent(BUSY_EVENT, { detail: isBusy }));
  }

  async function requestPage(url, options) {
    const response = await window.fetch(url, Object.assign({ credentials: "same-origin", headers: { Accept: "text/html" } }, options));
    const path = new URL(response.url).pathname;
    if (path === LOGIN_PATH) {
      isDirty = false;
      window.location.assign(response.url);
      return new Promise(function () {});
    }
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    return { isOk: response.ok, path: path, page: page };
  }

  // ---------------------------------------------------------------- 开合

  // 铺满屏幕时后面的页面不能点，也不能用 Tab 走进去
  function syncBackground() {
    document.querySelector(".shell").inert = panel !== null && fullScreen.matches;
    if (panel && fullScreen.matches) {
      setMinimized(false);
    }
  }

  function setMinimized(isMinimized) {
    const button = panel.querySelector(MINIMIZE_SELECTOR);
    const label = isMinimized ? "展开" : "最小化";
    panel.toggleAttribute(MINIMIZED_ATTRIBUTE, isMinimized);
    button.setAttribute("aria-expanded", String(!isMinimized));
    button.setAttribute("aria-label", label);
    button.title = label;
  }

  function restore() {
    setMinimized(false);
    panel.querySelector(FIRST_FIELD_SELECTOR).focus();
  }

  function removePanel() {
    panel.remove();
    panel = null;
    isDirty = false;
    syncBackground();
    const isBack = opener && opener.isConnected && opener.getClientRects().length > 0;
    (isBack ? opener : document.getElementById("main")).focus({ preventScroll: true });
    opener = null;
  }

  function close() {
    if (!isSaving && (!isDirty || window.confirm(DISCARD_TEXT))) {
      removePanel();
    }
  }

  function show(source) {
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
    panel.querySelector(FIRST_FIELD_SELECTOR).focus();
  }

  async function open(trigger) {
    if (isOpening) {
      return;
    }
    isOpening = true;
    const active = document.activeElement;
    opener = active && active !== document.body ? active : trigger;
    setBusy(true);
    try {
      const result = await requestPage(trigger.href);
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
      setBusy(false);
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
    const characters = Array.from(title.trim());
    const short = characters.length > TITLE_LIMIT ? characters.slice(0, TITLE_LIMIT).join("") + "…" : characters.join("");
    return "已新建「" + short + "」，可以在「全部事务」里找到";
  }

  async function save(form) {
    const body = new URLSearchParams(new FormData(form));
    const button = form.querySelector("[type='submit']");
    isSaving = true;
    button.disabled = true;
    form.setAttribute("aria-busy", "true");
    panel.querySelector(ERROR_SELECTOR).hidden = true;
    setBusy(true);
    try {
      // 读属性而不是 form.action：表单里以后有同名字段也不会取错
      const result = await requestPage(form.getAttribute("action"), { method: "POST", body: body });
      const next = result.page.querySelector(FORM_SELECTOR);
      if (result.isOk && DETAIL_PATTERN.test(result.path)) {
        removePanel();
        document.dispatchEvent(new CustomEvent(CHANGED_EVENT, { detail: savedText(body.get("title")) }));
      } else if (next) {
        replaceForm(next);
      } else {
        const message = result.page.querySelector(".error-message");
        showError(message ? message.textContent.trim() : FAILED_TEXT);
      }
    } catch (error) {
      console.error("compose: 提交失败", error);
      showError(OFFLINE_TEXT);
    } finally {
      isSaving = false;
      button.disabled = false;
      form.removeAttribute("aria-busy");
      setBusy(false);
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
    if (event.target.closest(CLOSE_SELECTOR + ", " + CANCEL_SELECTOR)) {
      event.preventDefault();
      close();
    } else if (event.target.closest(MINIMIZE_SELECTOR)) {
      setMinimized(!panel.hasAttribute(MINIMIZED_ATTRIBUTE));
    } else if (panel.hasAttribute(MINIMIZED_ATTRIBUTE)) {
      restore();
    }
  }

  function onKeydown(event) {
    if (event.key === "Escape" && !event.isComposing) {
      // Esc 一次只收最上面的一层：后面的面板、菜单（js/side-panel.js、app.js）不能跟着收起
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (!event.metaKey && !event.ctrlKey && !event.altKey && !panel.hasAttribute(MINIMIZED_ATTRIBUTE)) {
      // 焦点在展开的小窗的按钮上时，单键不能去操作后面列表里的事务；最小化之后照常
      event.stopPropagation();
    }
  }

  // 捕获阶段先接住：否则有没交完的操作时，js/live.js 会按普通链接整页跳过去
  document.addEventListener("click", function (event) {
    const trigger = event.target.closest(OPEN_SELECTOR);
    const isPlainClick = event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    if (!trigger || !isPlainClick) {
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
