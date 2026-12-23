// 全站唯一的单键快捷键处理（仿 Gmail），登录后的每个页面都加载。⌘K 搜索、Esc 收起菜单在 app.js。
// 按键只是替人去点页面上已有的按钮与链接，提交、撤销、换页都由它们自己的脚本负责；没有对应按钮时什么都不做。
// 没有列表的页面上只有导航、搜索、新建、帮助有反应；详情页另有单条操作，J / K 看下一条 / 上一条。
// 「当前行」标 data-cursor：跟着键盘焦点走，列表被 js/live.js 换掉之后按事务 id 找回来。
// 快捷键表的样式在 css/keys.css，第一次打开时才加载。
(function () {
  "use strict";

  const ROW_SELECTOR = "[data-live='list'] [data-row]";
  const ROW_LINK_SELECTOR = "[data-row-link]";
  const CHECK_SELECTOR = "[data-bulk-check]";
  const PANE_SELECTOR = "[data-pane]";
  const DETAIL_SELECTOR = "[data-live='detail'][data-item]";
  const BACK_SELECTORS = ["[data-pane][data-item] [data-pane-close]", "[data-back-link]", ".detail-back"];
  const SNACKBAR_UNDO_SELECTOR = "[data-snackbar]:not([hidden]) [data-snackbar-undo]:not([hidden])";
  const BULK_UNDO_SELECTOR = ".bulk-undo-form";
  const OPEN_MENU_SELECTOR = "details[data-menu][open]";
  const NATIVE_ENTER_SELECTOR = "a, button, summary";
  // 焦点在这些地方时方向键才用来换行，其余地方留给浏览器（滚动右栏、面板等）
  const ARROW_AREA_SELECTOR = ".mail-main";
  const TEXT_TAGS = ["TEXTAREA", "SELECT"];
  const NON_TEXT_INPUT_TYPES = ["checkbox", "radio", "button", "submit", "reset"];
  const CURSOR_ATTRIBUTE = "data-cursor";
  const LAST_ITEM_KEY = "note-cue:last-item";
  const SWAPPED_EVENT = "note-cue:swapped";
  const STYLE_PATH = "/static/css/keys.css";
  // 与 css/list.css、js/live.js 一致：这个宽度以下列表与详情只显示一个
  const SINGLE_PANE_QUERY = "(max-width: 900px)";
  const PREFIX_MILLIS = 1500;
  const PREFIX_SELECT = "*";
  const PREFIX_GO = "g";
  const SELECT_MODES = { a: "all", n: "none", r: "read", u: "unread", s: "starred", p: "pending", c: "confirmed" };
  const GO_PATHS = { i: "/inbox", s: "/starred", b: "/snoozed", t: "/today", c: "/calendar", a: "/items" };
  // 中文输入法下打出来的全角标点
  const KEY_ALIASES = { "？": "?", "／": "/", "＊": "*", "×": "*" };
  const STEP_NEXT = 1;
  const STEP_PREVIOUS = -1;

  // 快捷键表：[动作, [可以按的几种键]]；一种键里有几个就是依次按
  const HELP_GROUPS = [
    ["浏览", [
      ["下一条", [["J"], ["↓"]]],
      ["上一条", [["K"], ["↑"]]],
      ["打开", [["⏎"], ["O"]]],
      ["返回列表", [["U"]]],
      ["搜索", [["/"], ["⌘K"]]],
      ["新建事务", [["C"]]],
      ["快捷键表", [["?"]]],
    ]],
    ["处理", [
      ["确认", [["Y"]]],
      ["忽略", [["E"]]],
      ["加星标 / 取消", [["S"]]],
      ["延后", [["B"]]],
      ["标为已读", [["Shift+I"]]],
      ["标为未读", [["Shift+U"]]],
      ["纠正字段", [["R"]]],
      ["撤销刚才的操作", [["Z"]]],
    ]],
    ["前往", [
      ["收件箱", [["G", "I"]]],
      ["已加星标", [["G", "S"]]],
      ["已延后", [["G", "B"]]],
      ["今天", [["G", "T"]]],
      ["日历", [["G", "C"]]],
      ["全部事务", [["G", "A"]]],
    ]],
    ["选择", [
      ["勾选当前行", [["X"]]],
      ["连选到当前行", [["Shift+X"]]],
      ["全部 / 无", [["*", "A"], ["*", "N"]]],
      ["已读 / 未读", [["*", "R"], ["*", "U"]]],
      ["已加星标", [["*", "S"]]],
      ["待确认 / 已确认", [["*", "P"], ["*", "C"]]],
    ]],
  ];

  let cursorId = null;
  let cursorIndex = 0;
  let prefix = null;
  let prefixTimer = null;

  // ---------------------------------------------------------------- 当前行

  function listRows() {
    return Array.from(document.querySelectorAll(ROW_SELECTOR)).filter(function (row) {
      return !row.hidden;
    });
  }

  function itemIdOf(row) {
    return row.getAttribute("data-item");
  }

  function isSplit() {
    return document.querySelector(PANE_SELECTOR) !== null && !window.matchMedia(SINGLE_PANE_QUERY).matches;
  }

  function markCursor(row) {
    document.querySelectorAll("[" + CURSOR_ATTRIBUTE + "]").forEach(function (other) {
      if (other !== row) {
        other.removeAttribute(CURSOR_ATTRIBUTE);
      }
    });
    if (row) {
      row.setAttribute(CURSOR_ATTRIBUTE, "");
      cursorId = itemIdOf(row);
      cursorIndex = listRows().indexOf(row);
    }
  }

  function isOpened(row) {
    return row.querySelector(ROW_LINK_SELECTOR + "[aria-current]") !== null;
  }

  // 还没有当前行时，以右侧打开的那一条为准
  function currentRow() {
    const rows = listRows();
    const found = rows.find(function (row) {
      return itemIdOf(row) === cursorId;
    });
    return found || rows.find(isOpened) || null;
  }

  function moveTo(row) {
    markCursor(row);
    row.querySelector(ROW_LINK_SELECTOR).focus({ preventScroll: true });
    row.scrollIntoView({ block: "nearest" });
  }

  // 列表换过：焦点在哪一行就是哪一行；否则原来那条还在就重新标上，处理掉了就落到顶上来的那一行
  function syncCursor() {
    const focused = document.activeElement ? document.activeElement.closest(ROW_SELECTOR) : null;
    if (focused && !focused.hidden) {
      markCursor(focused);
      return;
    }
    if (cursorId === null) {
      return;
    }
    const rows = listRows();
    const found = rows.find(function (row) {
      return itemIdOf(row) === cursorId;
    });
    markCursor(found || rows[Math.min(cursorIndex, rows.length - 1)] || null);
    // 等换列表的脚本先把焦点放回原来的按钮；没有地方可放时才落到当前行，免得按 Tab 从页面最前面重新开始
    window.setTimeout(focusCursor);
  }

  function focusCursor() {
    const row = document.activeElement === document.body && cursorId !== null ? currentRow() : null;
    if (row) {
      row.querySelector(ROW_LINK_SELECTOR).focus({ preventScroll: true });
    }
  }

  // 「放弃修改？」点了取消：右侧还是原来那条，当前行也要回到它，否则接着按 Y / E 处理的不是眼前这条
  function returnToOpened() {
    const opened = listRows().find(isOpened);
    if (opened) {
      moveTo(opened);
      return;
    }
    // 打开的那条已不在列表里：不留当前行，快捷键作用于右侧
    cursorId = null;
    markCursor(null);
    document.querySelector(PANE_SELECTOR).focus({ preventScroll: true });
  }

  function rememberOpened(row) {
    try {
      const value = JSON.stringify({ path: window.location.pathname, item: itemIdOf(row) });
      window.sessionStorage.setItem(LAST_ITEM_KEY, value);
    } catch (error) {
      console.warn("keys: 无法记住打开过的事务", error);
    }
  }

  // 从详情回到同一个列表时，当前行还是刚才打开的那一条
  function restoreCursor() {
    let saved = null;
    try {
      saved = JSON.parse(window.sessionStorage.getItem(LAST_ITEM_KEY) || "null");
    } catch (error) {
      console.warn("keys: 无法读取打开过的事务", error);
    }
    if (!saved || saved.path !== window.location.pathname) {
      return;
    }
    const row = listRows().find(function (candidate) {
      return itemIdOf(candidate) === saved.item;
    });
    if (row && document.activeElement === document.body) {
      moveTo(row);
    }
  }

  // ---------------------------------------------------------------- 动作

  function clickFirst(selectors) {
    const target = selectors.map(function (selector) {
      return document.querySelector(selector);
    }).find(Boolean);
    if (!target) {
      return false;
    }
    target.click();
    return true;
  }

  function step(direction) {
    const rows = listRows();
    if (rows.length === 0) {
      return clickFirst([direction === STEP_NEXT ? "[data-next-item]" : "[data-previous-item]"]);
    }
    const index = rows.indexOf(currentRow());
    const target = rows[index === -1 ? 0 : Math.min(Math.max(index + direction, 0), rows.length - 1)];
    const link = target.querySelector(ROW_LINK_SELECTOR);
    moveTo(target);
    if (isSplit() && !link.hasAttribute("aria-current")) {
      link.click();
    }
    return true;
  }

  function openCurrent() {
    const row = currentRow();
    if (!row) {
      return false;
    }
    const link = row.querySelector(ROW_LINK_SELECTOR);
    if (isSplit() && link.hasAttribute("aria-current")) {
      document.querySelector(PANE_SELECTOR).focus({ preventScroll: true });
    } else {
      link.click();
    }
    return true;
  }

  function checkedRows() {
    return listRows().filter(function (row) {
      return row.querySelector(CHECK_SELECTOR + ":checked") !== null;
    });
  }

  // 没有勾选时操作谁：当前行；它不在列表里（或这一页没有列表）时是打开着的详情
  function currentItem() {
    return currentRow() || document.querySelector(PANE_SELECTOR + "[data-item]") || document.querySelector(DETAIL_SELECTOR);
  }

  function submitBy(control) {
    if (!control) {
      return false;
    }
    const button = control.matches("form") ? control.querySelector("[type='submit']") : control;
    button.form.requestSubmit(button);
    return true;
  }

  function submitItem(selector) {
    const item = currentItem();
    return Boolean(item) && submitBy(item.querySelector(selector));
  }

  // 有勾选时作用于勾选的，否则作用于当前这一条
  function act(bulkAction, selector) {
    if (checkedRows().length) {
      return submitBy(document.querySelector("[data-bulk-action='" + bulkAction + "']"));
    }
    return submitItem(selector);
  }

  function toggleStar() {
    const isAllStarred = checkedRows().every(function (row) {
      return row.hasAttribute("data-starred");
    });
    return act(isAllStarred ? "unstar" : "star", "[name='is_starred']");
  }

  function openSnooze() {
    const item = checkedRows().length ? null : currentItem();
    const menu = item ? item.querySelector("[data-snooze]") : document.querySelector("[data-bulk-snooze]");
    // 没有勾选时批量菜单是收着的，不能打开
    if (!menu || (!item && !checkedRows().length)) {
      return false;
    }
    menu.open = true;
    return true;
  }

  function toggleCheck(isRange) {
    const row = currentRow();
    const check = row && row.querySelector(CHECK_SELECTOR);
    if (!check) {
      return false;
    }
    // 带上 Shift 的点击，连选由 bulk.js 处理
    check.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, shiftKey: isRange }));
    return true;
  }

  function openCorrection() {
    const fields = document.querySelector("details[data-hotkey='R']");
    if (!fields) {
      return false;
    }
    fields.open = true;
    const input = fields.querySelector("input:not([type='hidden']), textarea, select");
    if (input) {
      input.focus();
    }
    return true;
  }

  function undo() {
    const button = document.querySelector(SNACKBAR_UNDO_SELECTOR);
    if (button) {
      button.click();
      return true;
    }
    const form = document.querySelector(BULK_UNDO_SELECTOR);
    if (!form) {
      return false;
    }
    form.requestSubmit(form.querySelector("[type='submit']"));
    return true;
  }

  function focusSearch() {
    const input = document.getElementById("global-search");
    if (!input) {
      return false;
    }
    input.focus();
    input.select();
    return true;
  }

  // 点侧栏里的链接而不是自己拼地址：当前选的 QQ 会一起带过去
  function goTo(path) {
    const link = Array.from(document.querySelectorAll(".sidebar .nav a[href]")).find(function (candidate) {
      return candidate.pathname === path;
    });
    if (link) {
      link.click();
    }
  }

  // ---------------------------------------------------------------- 快捷键表

  function make(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text) {
      element.textContent = text;
    }
    return element;
  }

  function makeCombo(choices) {
    const isMac = /Mac|iPhone|iPad/.test(window.navigator.platform);
    const combo = make("span", "keys-combo");
    choices.forEach(function (keys, choiceIndex) {
      if (choiceIndex > 0) {
        combo.append(" 或 ");
      }
      keys.forEach(function (key, keyIndex) {
        if (keyIndex > 0) {
          combo.append(" 再按 ");
        }
        combo.append(make("kbd", "kbd", isMac ? key : key.replace("⌘", "Ctrl+")));
      });
    });
    return combo;
  }

  function buildHelp() {
    const style = document.createElement("link");
    style.rel = "stylesheet";
    style.href = STYLE_PATH;
    const dialog = make("dialog", "keys-dialog");
    const head = make("div", "keys-head");
    const title = make("h2", "keys-title", "键盘快捷键");
    const close = make("button", "pk-btn", "关闭");
    const body = make("div", "keys-body");
    title.id = "keys-title";
    dialog.setAttribute("aria-labelledby", title.id);
    close.type = "button";
    close.setAttribute("data-variant", "ghost");
    // 内容比窗口高时要能用键盘滚动
    body.tabIndex = 0;
    HELP_GROUPS.forEach(function (group) {
      const section = make("section", "keys-group");
      section.append(make("h3", "keys-group-title", group[0]));
      group[1].forEach(function (entry) {
        const row = make("div", "keys-row");
        row.append(make("span", "", entry[0]), makeCombo(entry[1]));
        section.append(row);
      });
      body.append(section);
    });
    body.append(make("p", "keys-note", "有勾选时，「处理」里的操作作用于勾选的全部事务。"));
    head.append(title, close);
    dialog.append(head, body);
    close.addEventListener("click", function () {
      dialog.close();
    });
    dialog.addEventListener("click", function (event) {
      // 点在对话框外面的遮罩上，事件目标是对话框自己
      if (event.target === dialog) {
        dialog.close();
      }
    });
    document.body.append(dialog);
    return new Promise(function (resolve) {
      style.addEventListener("load", function () {
        resolve(dialog);
      });
      style.addEventListener("error", function () {
        console.error("keys: 快捷键表的样式没有载入");
        resolve(dialog);
      });
      document.head.append(style);
    });
  }

  let help = null;

  function openHelp() {
    help = help || buildHelp();
    help.then(function (dialog) {
      if (!dialog.open) {
        dialog.showModal();
      }
    });
    return true;
  }

  // ---------------------------------------------------------------- 按键

  function setPrefix(value) {
    window.clearTimeout(prefixTimer);
    prefix = value;
    if (value !== null) {
      prefixTimer = window.setTimeout(function () {
        prefix = null;
      }, PREFIX_MILLIS);
    }
    return true;
  }

  // 前缀后面跟了别的键就当作按错，不再当单键处理，免得误忽略一条
  function finishPrefix(key) {
    const started = prefix;
    setPrefix(null);
    if (started === PREFIX_GO && GO_PATHS[key]) {
      goTo(GO_PATHS[key]);
    } else if (started === PREFIX_SELECT && SELECT_MODES[key]) {
      clickFirst(["[data-bulk-select='" + SELECT_MODES[key] + "']"]);
    }
    return true;
  }

  const SHIFT_KEYS = {
    i: function () {
      return act("read", "[name='is_read'][value='true']");
    },
    u: function () {
      return act("unread", "[name='is_read'][value='false']");
    },
    x: function () {
      return toggleCheck(true);
    },
  };

  const PLAIN_KEYS = {
    j: function () {
      return step(STEP_NEXT);
    },
    k: function () {
      return step(STEP_PREVIOUS);
    },
    arrowdown: function () {
      return step(STEP_NEXT);
    },
    arrowup: function () {
      return step(STEP_PREVIOUS);
    },
    enter: openCurrent,
    o: openCurrent,
    u: function () {
      return clickFirst(BACK_SELECTORS);
    },
    x: function () {
      return toggleCheck(false);
    },
    y: function () {
      return act("relevant", "[data-verdict='relevant']");
    },
    e: function () {
      return act("irrelevant", "[data-verdict='irrelevant']");
    },
    s: toggleStar,
    b: openSnooze,
    c: function () {
      return clickFirst(["[data-compose-open]"]);
    },
    r: openCorrection,
    z: undo,
    g: function () {
      return setPrefix(PREFIX_GO);
    },
  };

  // 这几个符号在有的键盘上要按 Shift 才打得出来，不看 Shift
  const SYMBOL_KEYS = {
    "?": openHelp,
    "/": focusSearch,
    "*": function () {
      return document.querySelector(CHECK_SELECTOR) !== null && setPrefix(PREFIX_SELECT);
    },
  };
  const REPEATABLE_KEYS = ["j", "k", "arrowdown", "arrowup"];
  const ARROW_KEYS = ["arrowdown", "arrowup"];

  function handlerOf(event, key) {
    const keys = event.shiftKey ? SHIFT_KEYS : PLAIN_KEYS;
    return SYMBOL_KEYS[key] || (Object.hasOwn(keys, key) ? keys[key] : null);
  }

  function isTyping(element) {
    if (element.isContentEditable || TEXT_TAGS.indexOf(element.tagName) !== -1) {
      return true;
    }
    return element.tagName === "INPUT" && NON_TEXT_INPUT_TYPES.indexOf(element.type) === -1;
  }

  // 焦点所在的地方自己要用这个键
  function isTaken(key) {
    const active = document.activeElement || document.body;
    if (active.closest(OPEN_MENU_SELECTOR)) {
      return true;
    }
    if (key === "enter") {
      return active.closest(NATIVE_ENTER_SELECTOR) !== null;
    }
    const isInArrowArea = active === document.body || active.id === "main" || active.closest(ARROW_AREA_SELECTOR) !== null;
    return ARROW_KEYS.indexOf(key) !== -1 && !isInArrowArea;
  }

  document.addEventListener("keydown", function (event) {
    const hasModifier = event.metaKey || event.ctrlKey || event.altKey;
    if (event.defaultPrevented || event.isComposing || hasModifier || isTyping(event.target)) {
      return;
    }
    const key = KEY_ALIASES[event.key] || event.key.toLowerCase();
    const isIgnoredRepeat = event.repeat && REPEATABLE_KEYS.indexOf(key) === -1;
    if (key === "shift" || isIgnoredRepeat || document.querySelector("dialog[open]") || isTaken(key)) {
      return;
    }
    const handler = handlerOf(event, key);
    const isHandled = prefix !== null ? finishPrefix(key) : Boolean(handler) && handler();
    if (isHandled) {
      event.preventDefault();
    }
  });

  document.addEventListener("focusin", function (event) {
    const row = event.target.closest(ROW_SELECTOR);
    if (row) {
      markCursor(row);
    }
  });

  document.addEventListener("click", function (event) {
    if (event.target.closest("[data-shortcut-help]")) {
      openHelp();
      return;
    }
    const link = event.target.closest(ROW_LINK_SELECTOR);
    if (!link) {
      return;
    }
    // js/live.js 先处理：它接管了点击却没有打开这一行，就是取消了
    const isCancelled = event.defaultPrevented && document.querySelector(PANE_SELECTOR) !== null
      && !link.hasAttribute("aria-current");
    if (isCancelled) {
      returnToOpened();
    } else {
      markCursor(link.closest(ROW_SELECTOR));
      rememberOpened(link.closest(ROW_SELECTOR));
    }
  });

  document.addEventListener(SWAPPED_EVENT, syncCursor);
  restoreCursor();
})();
