// 管理后台各页共用的交互：防重复提交、操作前确认、复制、相对时间、整行可点、返回时保留筛选、窄屏收起筛选栏、出错时找回填过的内容。
// 侧栏、菜单、外观面板在共用的 app.js。
// 没有脚本时页面照常可用。
(function () {
  "use strict";

  var MILLIS_PER_SECOND = 1000;
  var MINUTE = 60 * MILLIS_PER_SECOND;
  var HOUR = 60 * MINUTE;
  var DAY = 24 * HOUR;
  var RELATIVE_MAX = 30 * DAY;
  var COPIED_RESET_MILLIS = 2500;
  var BUSY_RESTORE_MILLIS = 20 * MILLIS_PER_SECOND;
  var DOWNLOAD_RESTORE_MILLIS = 3 * MILLIS_PER_SECOND;
  var BUSY_TEXT = "正在处理…";
  var LIST_KEY_PREFIX = "note-cue-hub-list:";
  var DRAFT_KEY_PREFIX = "note-cue-hub-draft:";
  var REAUTH_KEY = "note-cue-hub-reauth";
  var NARROW_QUERY = "(max-width: 768px)";
  var RETIRED_DENSITY = "comfortable";
  // 只在这次操作后有意义的参数：显示过就从地址栏去掉，刷新、后退不会再看到旧提示
  var ONE_TIME_PARAMS = ["notice"];

  function readStored(key) {
    try {
      return window.sessionStorage.getItem(key);
    } catch (error) {
      // 浏览器禁用了会话存储：当作没有存过
      return null;
    }
  }

  function writeStored(key, value) {
    try {
      window.sessionStorage.setItem(key, value);
    } catch (error) {
      // 存不了只影响「记住」，提交照常
      return;
    }
  }

  function removeStored(key) {
    try {
      window.sessionStorage.removeItem(key);
    } catch (error) {
      // 同上
      return;
    }
  }

  function initAddress() {
    var url = new URL(window.location.href);
    var before = url.search;
    ONE_TIME_PARAMS.forEach(function (name) {
      url.searchParams.delete(name);
    });
    // 提交后直接显示结果的页面：把地址换成能安全刷新的那个，刷新不会再提交一次
    var page = document.querySelector("[data-page-url]");
    if (page) {
      url = new URL(page.getAttribute("data-page-url"), window.location.origin);
    }
    if (page || url.search !== before) {
      window.history.replaceState(null, "", url.pathname + url.search);
    }
  }

  // ---------- 提交 ----------

  var busyButtons = [];

  function restore(entry) {
    entry.form.removeAttribute("data-busy");
    entry.button.disabled = false;
    entry.button.removeAttribute("aria-busy");
    entry.button.replaceChildren.apply(entry.button, entry.nodes);
  }

  function restoreAll() {
    busyButtons.forEach(restore);
    busyButtons = [];
  }

  function markBusy(form, button, restoreMillis) {
    var entry = { form: form, button: button, nodes: Array.from(button.childNodes) };
    busyButtons.push(entry);
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    if (!button.classList.contains("icon-btn")) {
      button.textContent = form.getAttribute("data-busy-text") || BUSY_TEXT;
    }
    // 网络断了、用户按了停止：过一会儿放开按钮，让人能再试
    window.setTimeout(function () {
      if (busyButtons.indexOf(entry) >= 0) {
        busyButtons.splice(busyButtons.indexOf(entry), 1);
        restore(entry);
      }
    }, restoreMillis);
  }

  function initSubmit() {
    document.addEventListener(
      "submit",
      function (event) {
        var form = event.target;
        if (form.method !== "post") {
          return;
        }
        if (form.hasAttribute("data-busy")) {
          event.preventDefault();
          event.stopPropagation();
          return;
        }
        var button = event.submitter || form.querySelector('button[type="submit"]');
        if (form.hasAttribute("data-confirm-title") && !form.hasAttribute("data-confirmed")) {
          event.preventDefault();
          event.stopPropagation();
          askFirst(form, button);
          return;
        }
        form.removeAttribute("data-confirmed");
        saveDraft(form);
        rememberReauth(form);
        form.setAttribute("data-busy", "");
        var isDownload = form.hasAttribute("data-download");
        if (isDownload) {
          // 下载不会离开这个页面，不要让顶部进度条一直走
          event.stopPropagation();
        }
        if (button) {
          // 等浏览器收集完表单内容再禁用
          window.setTimeout(markBusy, 0, form, button, isDownload ? DOWNLOAD_RESTORE_MILLIS : BUSY_RESTORE_MILLIS);
        }
      },
      true
    );
    window.addEventListener("pageshow", restoreAll);
  }

  // ---------- 操作前确认 ----------

  function makeElement(tag, className, text) {
    var element = document.createElement(tag);
    element.className = className;
    if (text) {
      element.textContent = text;
    }
    return element;
  }

  function askFirst(form, button) {
    var dialog = makeElement("dialog", "hub-dialog");
    var title = makeElement("h2", "pk-dialog-title", form.getAttribute("data-confirm-title"));
    title.id = "hub-dialog-title";
    dialog.setAttribute("aria-labelledby", title.id);
    var footer = makeElement("div", "pk-dialog-footer");
    var cancel = makeElement("button", "pk-btn", "取消");
    cancel.type = "button";
    cancel.setAttribute("data-variant", "outline");
    var accept = makeElement("button", "pk-btn", form.getAttribute("data-confirm-action"));
    accept.type = "button";
    accept.setAttribute("data-variant", "destructive");
    footer.append(cancel, accept);
    dialog.append(title, makeElement("p", "pk-dialog-description", form.getAttribute("data-confirm-text")), footer);
    cancel.addEventListener("click", function () {
      dialog.close();
    });
    accept.addEventListener("click", function () {
      dialog.close();
      form.setAttribute("data-confirmed", "");
      form.requestSubmit(button || undefined);
    });
    // 点弹层外面等于取消
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) {
        dialog.close();
      }
    });
    // Esc 由浏览器处理；关掉后焦点自动回到原来的按钮
    dialog.addEventListener("close", function () {
      dialog.remove();
    });
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
  }

  // ---------- 出错时找回填过的内容 ----------
  // 只用于服务端没有回填的表单（data-keep），口令和验证码从不保存；用一次就删

  function draftFields(form) {
    return Array.from(form.elements).filter(function (field) {
      return field.hasAttribute("data-keep-value");
    });
  }

  function saveDraft(form) {
    var fields = draftFields(form);
    if (!fields.length) {
      return;
    }
    var values = {};
    fields.forEach(function (field) {
      values[field.name] = field.value;
    });
    writeStored(DRAFT_KEY_PREFIX + form.id, JSON.stringify(values));
  }

  // 二次验证没通过会回到同一页：记住提交的是哪个表单（不记口令），好重新展开它
  function rememberReauth(form) {
    var fields = form.querySelector("[data-reauth]");
    if (fields) {
      writeStored(REAUTH_KEY, fields.getAttribute("data-reauth"));
    }
  }

  function initReauth() {
    var prefix = readStored(REAUTH_KEY);
    removeStored(REAUTH_KEY);
    var fields = Array.from(document.querySelectorAll("[data-reauth]")).find(function (element) {
      return element.getAttribute("data-reauth") === prefix;
    });
    var error = fields && fields.querySelector("[data-reauth-error]");
    if (!error) {
      return;
    }
    // 错误写在那个表单里，上面的提示条就不重复了
    document.querySelectorAll("[data-notice]").forEach(function (notice) {
      notice.hidden = true;
    });
    error.hidden = false;
    fields.closest("form").setAttribute("data-failed", "");
    fields.closest("details").open = true;
    var input = fields.querySelector('input[type="password"]');
    input.setAttribute("aria-invalid", "true");
    input.setAttribute("aria-describedby", error.id);
    input.focus();
  }

  function initDrafts() {
    document.querySelectorAll("form[data-keep]").forEach(function (form) {
      var key = DRAFT_KEY_PREFIX + form.id;
      var stored = readStored(key);
      removeStored(key);
      if (!stored || !form.hasAttribute("data-failed")) {
        return;
      }
      var values = JSON.parse(stored);
      draftFields(form).forEach(function (field) {
        if (typeof values[field.name] === "string") {
          field.value = values[field.name];
        }
      });
    });
  }

  // ---------- 复制 ----------

  function selectText(element) {
    var range = document.createRange();
    range.selectNodeContents(element);
    var selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function copyText(target) {
    var items = target.querySelectorAll("li");
    if (!items.length) {
      return target.textContent;
    }
    return Array.from(items, function (item) {
      return item.textContent;
    }).join("\n");
  }

  function initCopy() {
    document.querySelectorAll("[data-copy]").forEach(function (button) {
      var target = document.getElementById(button.getAttribute("data-copy"));
      if (!target) {
        return;
      }
      var original = button.textContent;
      var originalLabel = button.getAttribute("aria-label");
      var timer = null;
      button.setAttribute("aria-live", "polite");
      function show(text) {
        button.textContent = text;
        button.removeAttribute("aria-label");
        window.clearTimeout(timer);
        timer = window.setTimeout(function () {
          button.textContent = original;
          button.setAttribute("aria-label", originalLabel);
        }, COPIED_RESET_MILLIS);
      }
      // 浏览器不让脚本写剪贴板时（比如不是 https），替用户选中，让他自己按键复制
      function fallback() {
        selectText(target);
        show("已选中，请按复制键");
      }
      button.hidden = false;
      button.addEventListener("click", function () {
        if (!navigator.clipboard) {
          fallback();
          return;
        }
        navigator.clipboard.writeText(copyText(target)).then(function () {
          show("已复制");
        }, fallback);
      });
    });
  }

  // ---------- 相对时间 ----------

  function describe(distance) {
    if (distance < HOUR) {
      return Math.max(1, Math.floor(distance / MINUTE)) + " 分钟";
    }
    if (distance < DAY) {
      return Math.floor(distance / HOUR) + " 小时";
    }
    return Math.floor(distance / DAY) + " 天";
  }

  function relativeText(millis, now) {
    var distance = now - millis;
    if (Math.abs(distance) < MINUTE) {
      return "刚刚";
    }
    if (Math.abs(distance) > RELATIVE_MAX) {
      return null;
    }
    return describe(Math.abs(distance)) + (distance > 0 ? "前" : "后");
  }

  function refreshTimes() {
    var now = Date.now();
    document.querySelectorAll("time[data-millis]").forEach(function (element) {
      var text = relativeText(Number(element.getAttribute("data-millis")), now);
      // 太久以前的保留完整时间
      element.textContent = text || element.title;
    });
  }

  function initTimes() {
    refreshTimes();
    window.setInterval(refreshTimes, MINUTE);
  }

  // ---------- 列表 ----------

  function initRows() {
    document.addEventListener("click", function (event) {
      var row = event.target.closest("[data-row]");
      if (!row || event.target.closest("a, button, input, select, label, summary")) {
        return;
      }
      // 正在选文字，不是想打开
      if (String(window.getSelection())) {
        return;
      }
      var link = row.querySelector("[data-row-link]");
      if (event.metaKey || event.ctrlKey) {
        window.open(link.href, "_blank", "noopener");
        return;
      }
      link.click();
    });
  }

  function initLists() {
    // 列表页记下自己的筛选与页码，详情页的「返回」带着它回去
    if (document.querySelector("[data-list]")) {
      writeStored(LIST_KEY_PREFIX + window.location.pathname, window.location.search);
    }
    document.querySelectorAll("a[data-back]").forEach(function (link) {
      var search = readStored(LIST_KEY_PREFIX + link.pathname);
      if (search) {
        link.search = search;
      }
    });
  }

  // 窄屏时把筛选栏收成一行标题，转成宽屏再展开；没有脚本时一直展开
  function initFilters() {
    var narrow = window.matchMedia(NARROW_QUERY);
    function sync() {
      document.querySelectorAll("[data-filter]").forEach(function (filter) {
        filter.open = !narrow.matches;
      });
    }
    sync();
    narrow.addEventListener("change", sync);
  }

  // ---------- 外观 ----------

  // 外观面板没有「适中」这一档（它就是这里的默认）：以前选过它的，改记成默认，面板上才有选中的一项
  function initDensity() {
    var root = document.documentElement;
    var choice = document.querySelector('[data-density-choice="default"]');
    if (choice && root.getAttribute("data-density") === RETIRED_DENSITY) {
      choice.click();
    }
  }

  initAddress();
  initSubmit();
  initReauth();
  initDrafts();
  initCopy();
  initTimes();
  initRows();
  initLists();
  initFilters();
  initDensity();
})();
