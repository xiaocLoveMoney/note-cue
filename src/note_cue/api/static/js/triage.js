// 分诊板式的键盘操作：J / K（↓ / ↑）上下切换事务，⏎ 确认，E 忽略，C 展开纠正字段。
// 有批量勾选时 ⏎ / E 由先执行的 bulk.js 处理并 preventDefault，这里见到 defaultPrevented 就不再处理。
// 输入框、下拉框、文本域、可编辑元素聚焦时，或按着 ⌘ / Ctrl / Alt 时不响应，避免打字时误触发。
// 只做增强：没有 JS 时点行、点按钮照样能完成全部操作。切换事务是整页跳转，
// 跳转前把列表的滚动位置记在 sessionStorage，新页面载入后还原，再把选中行滚到可见处。
(function () {
  "use strict";

  const ROW_SELECTOR = "[data-triage-row]";
  const CURRENT_ROW_SELECTOR = "[data-triage-row][aria-current='true']";
  const LIST_SELECTOR = "[data-triage-list]";
  const PANE_SELECTOR = "[data-triage-pane]";
  const SCROLL_KEY_PREFIX = "note-cue:triage-scroll:";
  const FIELD_SELECTOR = "input:not([type='hidden']), textarea, select";
  const INPUT_TAG = "INPUT";
  const TYPING_TAGS = [INPUT_TAG, "TEXTAREA", "SELECT"];
  const NON_TEXT_INPUT_TYPES = ["checkbox", "radio"];
  // 回车在这些元素上有自己的含义（打开链接、按按钮、展开 details），不抢
  const ENTER_NATIVE_TAGS = ["A", "BUTTON", "SUMMARY"];
  const STEP_NEXT = 1;
  const STEP_PREVIOUS = -1;
  const STEP_KEYS = { j: STEP_NEXT, arrowdown: STEP_NEXT, k: STEP_PREVIOUS, arrowup: STEP_PREVIOUS };
  const HOTKEY_CONFIRM = "⏎";
  const HOTKEY_IGNORE = "E";
  const HOTKEY_CORRECT = "C";
  const KEY_ENTER = "enter";
  const KEY_IGNORE = "e";
  const KEY_CORRECT = "c";

  const list = document.querySelector(LIST_SELECTOR);
  const pane = document.querySelector(PANE_SELECTOR);
  if (!list) {
    return;
  }
  const scrollKey = SCROLL_KEY_PREFIX + window.location.pathname;

  // 批量勾选框（复选框）聚焦时照样响应 J / K：它不是打字的地方
  function isTypingTarget(element) {
    if (!element) {
      return false;
    }
    if (element.tagName === INPUT_TAG && NON_TEXT_INPUT_TYPES.indexOf(element.type) !== -1) {
      return false;
    }
    return TYPING_TAGS.indexOf(element.tagName) !== -1 || element.isContentEditable;
  }

  function rememberScroll() {
    try {
      window.sessionStorage.setItem(scrollKey, String(list.scrollTop));
    } catch (error) {
      // 隐私模式等情况下存不了：只是少了滚动位置还原，不影响跳转
      console.warn("triage: 无法保存列表滚动位置", error);
    }
  }

  function restoreScroll() {
    let saved = null;
    try {
      saved = window.sessionStorage.getItem(scrollKey);
      window.sessionStorage.removeItem(scrollKey);
    } catch (error) {
      console.warn("triage: 无法读取列表滚动位置", error);
    }
    if (saved !== null) {
      list.scrollTop = Number(saved) || 0;
    }
    const current = list.querySelector(CURRENT_ROW_SELECTOR);
    if (current) {
      current.scrollIntoView({ block: "nearest" });
    }
  }

  function step(direction) {
    const rows = Array.prototype.slice.call(list.querySelectorAll(ROW_SELECTOR));
    if (rows.length === 0) {
      return;
    }
    const currentIndex = rows.indexOf(list.querySelector(CURRENT_ROW_SELECTOR));
    const targetIndex = currentIndex === -1 ? 0 : currentIndex + direction;
    const target = rows[targetIndex];
    if (!target || targetIndex === currentIndex) {
      return;
    }
    // 先把高亮挪过去，整页跳转期间就能看到选中了哪条
    rows.forEach(function (row) {
      row.removeAttribute("aria-current");
    });
    target.setAttribute("aria-current", "true");
    target.scrollIntoView({ block: "nearest" });
    rememberScroll();
    // 走一次点击，让 app.js 的顶部进度条照常出现
    target.click();
  }

  function paneHotkey(hotkey) {
    return pane ? pane.querySelector("[data-hotkey='" + hotkey + "']") : null;
  }

  function submitHotkeyForm(hotkey) {
    const form = paneHotkey(hotkey);
    if (!form || form.tagName !== "FORM") {
      return false;
    }
    if (typeof form.requestSubmit === "function") {
      form.requestSubmit();
    } else {
      form.submit();
    }
    return true;
  }

  function openCorrection() {
    const details = paneHotkey(HOTKEY_CORRECT);
    if (!details) {
      return false;
    }
    details.open = true;
    const field = details.querySelector(FIELD_SELECTOR);
    if (field) {
      field.focus();
      field.scrollIntoView({ block: "nearest" });
    }
    return true;
  }

  function handleKey(event) {
    const key = event.key.toLowerCase();
    const direction = STEP_KEYS[key];
    if (direction) {
      step(direction);
      return true;
    }
    if (key === KEY_ENTER) {
      return submitHotkeyForm(HOTKEY_CONFIRM);
    }
    if (key === KEY_IGNORE) {
      return submitHotkeyForm(HOTKEY_IGNORE);
    }
    if (key === KEY_CORRECT) {
      return openCorrection();
    }
    return false;
  }

  document.addEventListener("keydown", function (event) {
    const target = event.target;
    const hasModifier = event.metaKey || event.ctrlKey || event.altKey;
    if (event.defaultPrevented || event.repeat || hasModifier || event.isComposing || isTypingTarget(target)) {
      return;
    }
    const isNativeEnter = event.key === "Enter" && target && ENTER_NATIVE_TAGS.indexOf(target.tagName) !== -1;
    if (isNativeEnter) {
      return;
    }
    if (handleKey(event)) {
      event.preventDefault();
    }
  });

  // 鼠标点行也记住滚动位置，换页后列表不跳回顶部
  list.addEventListener("click", function (event) {
    if (event.target.closest(ROW_SELECTOR)) {
      rememberScroll();
    }
  });

  restoreScroll();
})();
