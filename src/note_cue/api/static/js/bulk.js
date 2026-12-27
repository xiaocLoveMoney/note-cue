// 列表页勾选与批量处理的增强（仿 Gmail）；部件见 templates/lists/_toolbar.html，按键在 js/keys.js。
// 没有脚本时：「选择」菜单是 ?select= 链接、由服务端渲染勾选状态，功能完整。
// 有脚本时：即时勾选、Shift+点击连选、总勾选框、「选择全部符合条件的」横幅即时切换。
// 有没有勾选时各显示哪些按钮由 css/list.css 决定。勾选状态按列表地址记在 sessionStorage，翻页或打开详情再回来时还原。
// 列表会被 js/live.js 就地换掉，所以这里不留 DOM 引用，每次现查，事件都挂在 document 上。
(function () {
  "use strict";

  const FORM_SELECTOR = "[data-bulk-form]";
  const CHECK_SELECTOR = "[data-bulk-check]";
  const ROW_SELECTOR = "[data-bulk-row]";
  const SWAPPED_EVENT = "note-cue:swapped";
  // 写在列表容器上：刚在两组按钮之间切换，样式里据此淡入一次（css/list.css）。换过列表但没切换时要去掉，否则新换上的按钮又淡入一遍
  const SWITCHED_ATTRIBUTE = "data-bulk-switched";
  const STORAGE_PREFIX = "note-cue:bulk:";
  // 这些参数不影响「是哪一份列表」：打开的事务、勾选模式、批量结果提示
  const VOLATILE_PARAMS = ["item", "select", "bulk", "bulk_notice"];
  const SELECT_PARAM = "select";
  const MODE_ALL = "all";
  const MODE_NONE = "none";
  const MODE_MATCHING = "matching";
  // 每种选择方式选中哪些行；「已确认」含已过期但确认过的，状态写在复选框上
  const MODE_TESTS = {
    all: function () {
      return true;
    },
    none: function () {
      return false;
    },
    read: function (row) {
      return !row.hasAttribute("data-unread");
    },
    unread: function (row) {
      return row.hasAttribute("data-unread");
    },
    starred: function (row) {
      return row.hasAttribute("data-starred");
    },
    pending: function (row, check) {
      return check.getAttribute("data-status") === "pending";
    },
    confirmed: function (row, check) {
      return check.getAttribute("data-status") === "confirmed";
    },
  };

  let anchorId = null;
  // 上一次显示时有没有勾选；还没显示过时为 null，首屏不淡入
  let wasPicking = null;

  function find(name) {
    return document.querySelector("[" + name + "]");
  }

  // 收起来等着提交的行不算在内
  function listChecks() {
    return Array.from(document.querySelectorAll(CHECK_SELECTOR)).filter(function (check) {
      return !check.closest(ROW_SELECTOR).hidden;
    });
  }

  function checkedValues() {
    return listChecks().filter(function (check) {
      return check.checked;
    }).map(function (check) {
      return check.value;
    });
  }

  // ---------------------------------------------------------------- 记住勾选

  function storageKey() {
    const params = new URLSearchParams(window.location.search);
    VOLATILE_PARAMS.forEach(function (name) {
      params.delete(name);
    });
    return STORAGE_PREFIX + window.location.pathname + "?" + params.toString();
  }

  function rememberSelection() {
    const ids = checkedValues();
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

  // ---------------------------------------------------------------- 显示

  function isMatching() {
    const selectAll = find("data-bulk-select-all");
    return Boolean(selectAll) && !selectAll.disabled;
  }

  function setMatching(isOn) {
    const selectAll = find("data-bulk-select-all");
    if (selectAll) {
      selectAll.disabled = !isOn;
    }
  }

  function markSwitched(isPicking) {
    const list = find("data-list");
    if (list) {
      list.toggleAttribute(SWITCHED_ATTRIBUTE, wasPicking !== null && wasPicking !== isPicking);
    }
    wasPicking = isPicking;
  }

  function render() {
    const form = document.querySelector(FORM_SELECTOR);
    const count = checkedValues().length;
    markSwitched(count > 0);
    if (!form) {
      return;
    }
    const isAllOnPage = count > 0 && count === listChecks().length;
    const master = find("data-bulk-master");
    const countLabel = find("data-bulk-count");
    const banner = find("data-bulk-banner");
    master.checked = isAllOnPage;
    master.indeterminate = count > 0 && !isAllOnPage;
    // 读屏会念出这里的变化，没变就不要重写
    const text = isMatching() ? form.getAttribute("data-total") : String(count);
    if (countLabel.textContent !== text) {
      countLabel.textContent = text;
    }
    if (banner) {
      banner.hidden = !isAllOnPage;
      find("data-bulk-banner-page").hidden = isMatching();
      find("data-bulk-banner-matching").hidden = !isMatching();
    }
  }

  // ---------------------------------------------------------------- 勾选

  // 任何一次手动改勾选都退出「选择全部符合条件的」：提交的就是页面上看到的那些
  function changed() {
    setMatching(false);
    render();
    rememberSelection();
  }

  function applyMode(mode) {
    const test = MODE_TESTS[mode === MODE_MATCHING ? MODE_ALL : mode];
    if (!test) {
      return;
    }
    listChecks().forEach(function (check) {
      check.checked = test(check.closest(ROW_SELECTOR), check);
    });
    anchorId = null;
    setMatching(mode === MODE_MATCHING);
    render();
    rememberSelection();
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

  // ---------------------------------------------------------------- 事件

  let isShiftHeld = false;

  // 手机上点的是头像（label），浏览器再替它点复选框，那一次点击不带 Shift：先从最初的点击上记下来
  document.addEventListener("click", function (event) {
    const check = event.target.closest(CHECK_SELECTOR);
    if (!check) {
      isShiftHeld = event.shiftKey;
      return;
    }
    if ((event.shiftKey || isShiftHeld) && anchorId !== null && anchorId !== check.value) {
      setRange(anchorId, check.value, check.checked);
    }
    isShiftHeld = false;
    anchorId = check.value;
  }, true);

  document.addEventListener("click", function (event) {
    const choice = event.target.closest("[data-bulk-select]");
    const hasModifier = event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
    if (choice && !hasModifier) {
      event.preventDefault();
      applyMode(choice.getAttribute("data-bulk-select"));
    }
  });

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
    if (checkedValues().length === 0 && !isMatching()) {
      event.preventDefault();
      return;
    }
    try {
      window.sessionStorage.removeItem(storageKey());
    } catch (error) {
      console.warn("bulk: 无法清除勾选状态", error);
    }
  }, true);

  // live.js 换过列表之后：部件是新的，按当前勾选重新算一遍
  document.addEventListener(SWAPPED_EVENT, function () {
    restoreSelection();
    render();
  });
  restoreSelection();
  render();
})();
