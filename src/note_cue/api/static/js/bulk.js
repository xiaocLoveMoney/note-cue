// 列表页批量处理的增强（仿 Gmail），聚焦与分诊两种板式共用；部件见 templates/lists/_bulk.html。
// 没有 JS 时：「选择」菜单是 ?select= 链接、服务端渲染勾选状态，操作栏一直显示，功能完整。
// 有 JS 时：即时勾选、Shift+点击连选、表头总勾选框、「选择全部符合条件的」横幅即时切换，没勾选时收起操作按钮；
// 键盘：X 勾选当前行，Shift+X 从上次勾选的行连选到当前行，* 后接 A / N / P / C 选择全部 / 全不选 / 待确认 / 已确认，
// 有勾选时 ⏎ 批量确认、E 批量忽略（没有勾选时作用于当前行，分诊板式由 triage.js 处理），Z 撤销刚才的操作，? 打开快捷键表。
// 聚焦板式没有 triage.js：这里另给 J / K 在行间移动焦点、Y / E 处理当前行。
// 勾选状态按列表地址记在 sessionStorage，翻页或打开详情再回到同一列表时还原。
// 列表会被 js/live.js 就地换掉，所以这里不留 DOM 引用，每次现查，事件都挂在 document 上。
(function () {
  "use strict";

  const FORM_SELECTOR = "[data-bulk-form]";
  const CHECK_SELECTOR = "[data-bulk-check]";
  const ROW_SELECTOR = "[data-bulk-row]";
  const TRIAGE_CURRENT_SELECTOR = "[data-triage-row][aria-current='true']";
  const UNDO_SELECTOR = ".bulk-undo-form";
  const SNACKBAR_UNDO_SELECTOR = "[data-snackbar]:not([hidden]) [data-snackbar-undo]:not([hidden])";
  const HELP_SELECTOR = "[data-bulk-help]";
  const ROW_LINK_SELECTOR = ".row-title";
  const SWAPPED_EVENT = "note-cue:swapped";
  const STORAGE_PREFIX = "note-cue:bulk:";
  // 这些参数不影响「是哪一份列表」：选中项、勾选模式、批量结果提示
  const VOLATILE_PARAMS = ["item", "select", "bulk", "bulk_notice"];
  const SELECT_PARAM = "select";
  const STAR_TIMEOUT_MILLIS = 1500;
  const STAR_KEYS = { a: "all", n: "none", p: "pending", c: "confirmed" };
  const VERDICT_RELEVANT = "relevant";
  const VERDICT_IRRELEVANT = "irrelevant";
  const STATUS_PENDING = "pending";
  const STATUS_CONFIRMED = "confirmed";
  const MODE_ALL = "all";
  const MODE_NONE = "none";
  const MODE_PENDING = "pending";
  const MODE_CONFIRMED = "confirmed";
  const MODE_MATCHING = "matching";
  const KEY_STAR = "*";
  const KEY_TOGGLE = "x";
  const KEY_ENTER = "enter";
  const KEY_IGNORE = "e";
  const KEY_UNDO = "z";
  const KEY_CONFIRM = "y";
  const KEY_HELP = "?";
  const KEY_NEXT = "j";
  const KEY_PREVIOUS = "k";
  const NATIVE_ENTER_SELECTOR = "a, button, summary";
  const STEP_NEXT = 1;
  const STEP_PREVIOUS = -1;
  const TEXT_TAGS = ["TEXTAREA", "SELECT"];
  const INPUT_TAG = "INPUT";
  const NON_TEXT_INPUT_TYPES = ["checkbox", "radio", "button", "submit", "reset"];

  const isTriage = Boolean(document.querySelector("[data-triage-list]"));

  function find(name) {
    return document.querySelector(FORM_SELECTOR + " [" + name + "]");
  }

  // 收起来等着提交的行不算在内
  function listChecks() {
    return Array.from(document.querySelectorAll(CHECK_SELECTOR)).filter(function (check) {
      const row = check.closest(ROW_SELECTOR);
      return !row || !row.hidden;
    });
  }

  let anchorId = null;
  let isStarPending = false;
  let starTimer = null;

  function storageKey() {
    const params = new URLSearchParams(window.location.search);
    VOLATILE_PARAMS.forEach(function (name) {
      params.delete(name);
    });
    return STORAGE_PREFIX + window.location.pathname + "?" + params.toString();
  }

  function rememberSelection() {
    const ids = listChecks().filter(function (check) {
      return check.checked;
    }).map(function (check) {
      return check.value;
    });
    try {
      if (ids.length) {
        window.sessionStorage.setItem(storageKey(), JSON.stringify(ids));
      } else {
        window.sessionStorage.removeItem(storageKey());
      }
    } catch (error) {
      // 存不了只是换页后勾选不还原，不影响操作
      console.warn("bulk: 无法保存勾选状态", error);
    }
  }

  function restoreSelection() {
    // 地址里点名了勾选模式时以服务端渲染的为准
    if (new URLSearchParams(window.location.search).has(SELECT_PARAM)) {
      return;
    }
    let saved = null;
    try {
      saved = JSON.parse(window.sessionStorage.getItem(storageKey()) || "null");
    } catch (error) {
      console.warn("bulk: 无法读取勾选状态", error);
    }
    if (!Array.isArray(saved)) {
      return;
    }
    listChecks().forEach(function (check) {
      check.checked = saved.indexOf(check.value) !== -1;
    });
  }

  function isMatching() {
    const selectAll = find("data-bulk-select-all");
    return Boolean(selectAll) && !selectAll.disabled;
  }

  function checkedCount() {
    return listChecks().filter(function (check) {
      return check.checked;
    }).length;
  }

  function render() {
    const form = document.querySelector(FORM_SELECTOR);
    if (!form) {
      return;
    }
    const checks = listChecks();
    const count = checkedCount();
    const master = find("data-bulk-master");
    const actions = find("data-bulk-actions");
    const countLabel = find("data-bulk-count");
    const banner = find("data-bulk-banner");
    const isAllOnPage = checks.length > 0 && count === checks.length;
    if (countLabel) {
      countLabel.textContent = isMatching() ? form.getAttribute("data-total") : String(count);
    }
    if (actions) {
      actions.hidden = count === 0;
    }
    form.toggleAttribute("data-has-selection", count > 0);
    if (master) {
      master.hidden = false;
      master.checked = isAllOnPage;
      master.indeterminate = count > 0 && !isAllOnPage;
    }
    if (banner) {
      banner.hidden = !isAllOnPage;
      find("data-bulk-banner-page").hidden = isMatching();
      find("data-bulk-banner-matching").hidden = !isMatching();
    }
  }

  function setMatching(isOn) {
    const selectAll = find("data-bulk-select-all");
    if (selectAll) {
      selectAll.disabled = !isOn;
    }
  }

  // 任何一次手动改勾选都退出「选择全部符合条件的」：提交的就是页面上看到的那些
  function changed() {
    setMatching(false);
    render();
    rememberSelection();
  }

  function applyMode(mode) {
    const checks = listChecks();
    if (mode === MODE_MATCHING) {
      checks.forEach(function (check) {
        check.checked = true;
      });
      setMatching(true);
      render();
      rememberSelection();
      return;
    }
    checks.forEach(function (check) {
      const status = check.getAttribute("data-status");
      if (mode === MODE_ALL) {
        check.checked = true;
      } else if (mode === MODE_PENDING) {
        check.checked = status === STATUS_PENDING;
      } else if (mode === MODE_CONFIRMED) {
        check.checked = status === STATUS_CONFIRMED;
      } else {
        check.checked = false;
      }
    });
    anchorId = null;
    changed();
  }

  function setRange(fromId, toId, isChecked) {
    const checks = listChecks();
    const ids = checks.map(function (check) {
      return check.value;
    });
    const from = ids.indexOf(fromId);
    const to = ids.indexOf(toId);
    if (from === -1 || to === -1) {
      return;
    }
    checks.slice(Math.min(from, to), Math.max(from, to) + 1).forEach(function (check) {
      check.checked = isChecked;
    });
  }

  function currentRow() {
    if (isTriage) {
      const current = document.querySelector(TRIAGE_CURRENT_SELECTOR);
      return current ? current.closest(ROW_SELECTOR) : null;
    }
    return document.activeElement ? document.activeElement.closest(ROW_SELECTOR) : null;
  }

  function toggleCurrent(isRange) {
    const row = currentRow();
    const check = row && row.querySelector(CHECK_SELECTOR);
    if (!check) {
      return false;
    }
    if (isRange && anchorId !== null) {
      setRange(anchorId, check.value, true);
    } else {
      check.checked = !check.checked;
    }
    anchorId = check.value;
    changed();
    return true;
  }

  // 聚焦板式：J / K 把焦点移到下一行 / 上一行的标题，回车就能打开
  function stepFocus(direction) {
    const links = Array.from(document.querySelectorAll(ROW_LINK_SELECTOR)).filter(function (link) {
      return link.offsetParent !== null;
    });
    if (links.length === 0) {
      return false;
    }
    const row = currentRow();
    const index = links.findIndex(function (link) {
      return row !== null && row.contains(link);
    });
    const target = links[index === -1 ? 0 : Math.min(Math.max(index + direction, 0), links.length - 1)];
    target.focus({ preventScroll: true });
    (target.closest(ROW_SELECTOR) || target).scrollIntoView({ block: "nearest" });
    return true;
  }

  // 聚焦板式没有勾选时：处理焦点所在的那一行
  function submitRow(verdict) {
    const row = isTriage ? null : currentRow();
    const form = row && row.querySelector("form[data-verdict='" + verdict + "']");
    if (!form) {
      return false;
    }
    form.requestSubmit();
    return true;
  }

  function submitVerdict(verdict) {
    const button = find("data-bulk-verdict='" + verdict + "'");
    if (!button || (checkedCount() === 0 && !isMatching())) {
      return false;
    }
    button.form.requestSubmit(button);
    return true;
  }

  // 底部提示里的「撤销」：单条操作的在提示条里，批量操作的是服务端给的表单
  function submitUndo() {
    const button = document.querySelector(SNACKBAR_UNDO_SELECTOR);
    if (button) {
      button.click();
      return true;
    }
    const undo = document.querySelector(UNDO_SELECTOR);
    if (!undo) {
      return false;
    }
    undo.requestSubmit();
    return true;
  }

  function toggleHelp() {
    const help = document.querySelector(HELP_SELECTOR);
    if (!help) {
      return false;
    }
    help.open = !help.open;
    return true;
  }

  function isTypingTarget(element) {
    if (!element) {
      return false;
    }
    if (element.isContentEditable || TEXT_TAGS.indexOf(element.tagName) !== -1) {
      return true;
    }
    return element.tagName === INPUT_TAG && NON_TEXT_INPUT_TYPES.indexOf(element.type) === -1;
  }

  function startStar() {
    isStarPending = true;
    window.clearTimeout(starTimer);
    starTimer = window.setTimeout(function () {
      isStarPending = false;
    }, STAR_TIMEOUT_MILLIS);
  }

  function handleKey(event) {
    const key = event.key.toLowerCase();
    if (isStarPending) {
      isStarPending = false;
      const mode = STAR_KEYS[key];
      if (mode) {
        applyMode(mode);
        return true;
      }
    }
    if (event.key === KEY_STAR) {
      startStar();
      return true;
    }
    if (event.key === KEY_HELP) {
      return toggleHelp();
    }
    if (key === KEY_TOGGLE) {
      return toggleCurrent(event.shiftKey);
    }
    if (event.shiftKey) {
      return false;
    }
    if (key === KEY_ENTER) {
      return submitVerdict(VERDICT_RELEVANT);
    }
    if (key === KEY_IGNORE) {
      return submitVerdict(VERDICT_IRRELEVANT) || submitRow(VERDICT_IRRELEVANT);
    }
    if (key === KEY_CONFIRM && !isTriage) {
      return submitVerdict(VERDICT_RELEVANT) || submitRow(VERDICT_RELEVANT);
    }
    if (key === KEY_UNDO) {
      return submitUndo();
    }
    if (!isTriage && (key === KEY_NEXT || key === KEY_PREVIOUS)) {
      return stepFocus(key === KEY_NEXT ? STEP_NEXT : STEP_PREVIOUS);
    }
    return false;
  }

  document.addEventListener("keydown", function (event) {
    const hasModifier = event.metaKey || event.ctrlKey || event.altKey;
    if (event.defaultPrevented || event.repeat || hasModifier || event.isComposing || isTypingTarget(event.target)) {
      return;
    }
    // 回车落在链接、按钮、展开项上时有它自己的含义，不抢
    const isEnter = event.key.toLowerCase() === KEY_ENTER;
    const isNativeEnter = isEnter && event.target.closest && event.target.closest(NATIVE_ENTER_SELECTOR);
    if (isNativeEnter) {
      return;
    }
    if (handleKey(event)) {
      event.preventDefault();
    }
  });

  document.addEventListener("click", function (event) {
    const check = event.target.closest(CHECK_SELECTOR);
    if (check) {
      if (event.shiftKey && anchorId !== null && anchorId !== check.value) {
        setRange(anchorId, check.value, check.checked);
      }
      anchorId = check.value;
      return;
    }
    const link = event.target.closest("[data-bulk-select]");
    if (link) {
      event.preventDefault();
      applyMode(link.getAttribute("data-bulk-select"));
      const menu = link.closest("details");
      if (menu) {
        menu.open = false;
      }
    }
  }, true);

  document.addEventListener("change", function (event) {
    if (event.target.matches(CHECK_SELECTOR)) {
      changed();
    } else if (event.target.matches("[data-bulk-master]")) {
      applyMode(event.target.checked ? MODE_ALL : MODE_NONE);
    }
  });

  // 没勾选时不提交；提交后勾选作废，免得回到列表时又勾着已经处理过的
  document.addEventListener("submit", function (event) {
    if (!event.target.matches(FORM_SELECTOR)) {
      return;
    }
    if (checkedCount() === 0 && !isMatching()) {
      event.preventDefault();
      return;
    }
    try {
      window.sessionStorage.removeItem(storageKey());
    } catch (error) {
      console.warn("bulk: 无法清除勾选状态", error);
    }
  }, true);

  function show() {
    document.querySelectorAll("[data-bulk-js]").forEach(function (element) {
      element.hidden = false;
    });
    render();
  }

  // live.js 换过列表之后：部件是新的，按当前勾选重新算一遍
  document.addEventListener(SWAPPED_EVENT, function () {
    restoreSelection();
    show();
  });
  restoreSelection();
  show();
})();
