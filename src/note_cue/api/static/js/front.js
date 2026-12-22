// 事务前台各页共用的交互：防重复提交、撤不回来的操作先确认、弹出菜单、复制、标出上次之后新整理出的事务。
// 没有脚本时页面照常可用。表单属性的写法与管理后台的 hub.js 一致：
//   data-confirm-title / -text / -action  提交前先弹出说明后果的确认框（写在表单上，或写在某个提交按钮上）
//   data-busy-text                        提交中按钮显示的字，缺省「正在处理…」
//   data-download                         提交后是下载文件，页面不会换
(function () {
  "use strict";

  const BUSY_TEXT = "正在处理…";
  const BUSY_RESTORE_MILLIS = 60000;
  const DOWNLOAD_RESTORE_MILLIS = 3000;
  const COPIED_RESET_MILLIS = 2500;
  const MENU_SELECTOR = "details[data-menu]";
  const CURRENT_TAB_SELECTOR = ".settings-tab[aria-current], .admin-tab[aria-current]";
  const CONFIRM_ATTRIBUTE = "data-confirm-title";
  const SWAPPED_EVENT = "note-cue:swapped";
  const LAST_VISIT_KEY = "note-cue:last-visit";
  const NEW_SINCE_KEY = "note-cue:new-since";
  const OPENED_KEY = "note-cue:opened";
  const OPENED_LIMIT = 500;
  const DETAIL_PATTERN = /^\/items\/(\d+)$/;

  // ---------------------------------------------------------------- 提交

  let busyEntries = [];

  function restore(entry) {
    entry.form.removeAttribute("data-submitting");
    entry.button.disabled = false;
    entry.button.removeAttribute("aria-busy");
    entry.button.replaceChildren.apply(entry.button, entry.nodes);
  }

  function markBusy(form, button, millis) {
    const entry = { form: form, button: button, nodes: Array.from(button.childNodes) };
    busyEntries.push(entry);
    form.setAttribute("data-submitting", "");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    if (!button.classList.contains("icon-btn")) {
      button.textContent = button.getAttribute("data-busy-text") || form.getAttribute("data-busy-text") || BUSY_TEXT;
    }
    // 网络断了、按了停止、或这次是下载：过一会儿放开按钮，让人能再试
    window.setTimeout(function () {
      if (busyEntries.indexOf(entry) !== -1) {
        busyEntries.splice(busyEntries.indexOf(entry), 1);
        restore(entry);
      }
    }, millis);
  }

  function initSubmit() {
    document.addEventListener("submit", function (event) {
      const form = event.target;
      if (form.method !== "post") {
        return;
      }
      if (form.hasAttribute("data-submitting")) {
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      const button = event.submitter || form.querySelector("button[type='submit']");
      const asker = button && button.hasAttribute(CONFIRM_ATTRIBUTE) ? button : form;
      if (asker.hasAttribute(CONFIRM_ATTRIBUTE) && !form.hasAttribute("data-confirmed")) {
        event.preventDefault();
        event.stopPropagation();
        askFirst(form, button, asker);
        return;
      }
      form.removeAttribute("data-confirmed");
      const isNewTab = form.target || (button && button.getAttribute("formtarget"));
      if (!button || isNewTab) {
        return;
      }
      const millis = form.hasAttribute("data-download") ? DOWNLOAD_RESTORE_MILLIS : BUSY_RESTORE_MILLIS;
      // 等浏览器收集完表单内容、其他脚本也表过态再禁用；被 live.js 接管的表单由它自己管
      window.setTimeout(function () {
        if (!event.defaultPrevented) {
          markBusy(form, button, millis);
        }
      }, 0);
    }, true);
    window.addEventListener("pageshow", function () {
      busyEntries.forEach(restore);
      busyEntries = [];
    });
  }

  // ---------------------------------------------------------------- 操作前确认

  function makeElement(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text) {
      element.textContent = text;
    }
    return element;
  }

  function askFirst(form, button, asker) {
    const dialog = makeElement("dialog", "ask-dialog");
    const title = makeElement("h2", "pk-dialog-title", asker.getAttribute(CONFIRM_ATTRIBUTE));
    title.id = "ask-dialog-title";
    dialog.setAttribute("aria-labelledby", title.id);
    const footer = makeElement("div", "pk-dialog-footer");
    const cancel = makeElement("button", "pk-btn", "取消");
    cancel.type = "button";
    cancel.setAttribute("data-variant", "outline");
    const accept = makeElement("button", "pk-btn", asker.getAttribute("data-confirm-action"));
    accept.type = "button";
    accept.setAttribute("data-variant", "destructive");
    footer.append(cancel, accept);
    dialog.append(title, makeElement("p", "pk-dialog-description", asker.getAttribute("data-confirm-text")), footer);
    cancel.addEventListener("click", function () {
      dialog.close();
    });
    accept.addEventListener("click", function () {
      dialog.close();
      form.setAttribute("data-confirmed", "");
      form.requestSubmit(button);
    });
    // 点弹层外面等于取消；Esc 由浏览器处理，关掉后焦点自动回到原来的按钮
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) {
        dialog.close();
      }
    });
    dialog.addEventListener("close", function () {
      dialog.remove();
    });
    document.body.append(dialog);
    dialog.showModal();
    cancel.focus();
  }

  // ---------------------------------------------------------------- 弹出菜单

  function openMenus() {
    return Array.from(document.querySelectorAll(MENU_SELECTOR + "[open]"));
  }

  function initMenus() {
    document.addEventListener("click", function (event) {
      openMenus().forEach(function (menu) {
        if (!menu.contains(event.target)) {
          menu.open = false;
        }
      });
    });
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape") {
        return;
      }
      openMenus().forEach(function (menu) {
        const hadFocus = menu.contains(document.activeElement);
        menu.open = false;
        if (hadFocus) {
          menu.querySelector("summary").focus();
        }
      });
    });
  }

  // ---------------------------------------------------------------- 复制

  function copyText(target) {
    const items = Array.from(target.querySelectorAll("li"));
    if (target.value !== undefined) {
      return target.value;
    }
    return items.length ? items.map(function (item) {
      return item.textContent.trim();
    }).join("\n") : target.textContent.trim();
  }

  function initCopy() {
    document.querySelectorAll("button[data-copy]").forEach(function (button) {
      const target = document.getElementById(button.getAttribute("data-copy"));
      if (!target) {
        return;
      }
      const original = button.textContent;
      let timer = null;
      function show(text) {
        button.textContent = text;
        window.clearTimeout(timer);
        timer = window.setTimeout(function () {
          button.textContent = original;
        }, COPIED_RESET_MILLIS);
      }
      // 浏览器不让脚本写剪贴板时（比如不是 https），替用户选中，让他自己按键复制
      function fallback() {
        if (target.select) {
          target.select();
        } else {
          window.getSelection().selectAllChildren(target);
        }
        show("已选中，请按复制键");
      }
      button.setAttribute("aria-live", "polite");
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

  // ---------------------------------------------------------------- 新事务
  // 服务端没有「已读」字段：这里只在本浏览器里记「上次来看是什么时候」，之后整理出、还没点开过的标成「新」。
  // 首次使用没有上次，一条都不标，免得满屏都是「新」。

  function read(storage, key) {
    try {
      return storage.getItem(key);
    } catch (error) {
      console.warn("front: 浏览器不让读本地存储", error);
      return null;
    }
  }

  function write(storage, key, value) {
    try {
      storage.setItem(key, value);
    } catch (error) {
      console.warn("front: 浏览器不让写本地存储", error);
    }
  }

  function openedIds() {
    const saved = JSON.parse(read(window.sessionStorage, OPENED_KEY) || "[]");
    return Array.isArray(saved) ? saved : [];
  }

  function rememberOpened(itemId) {
    const ids = openedIds();
    if (itemId && ids.indexOf(itemId) === -1) {
      write(window.sessionStorage, OPENED_KEY, JSON.stringify(ids.concat(itemId).slice(-OPENED_LIMIT)));
    }
  }

  function markNew() {
    const since = Number(read(window.sessionStorage, NEW_SINCE_KEY));
    const current = document.querySelector("[data-triage-pane][data-item]");
    const detail = DETAIL_PATTERN.exec(window.location.pathname);
    rememberOpened(current ? current.getAttribute("data-item") : detail && detail[1]);
    if (!since) {
      return;
    }
    const opened = openedIds();
    document.querySelectorAll("[data-created]").forEach(function (row) {
      const isNew = Number(row.getAttribute("data-created")) > since && row.getAttribute("data-status") === "pending" &&
        opened.indexOf(row.getAttribute("data-item")) === -1;
      const title = row.querySelector(".row-title, [data-row-text]");
      const badge = row.querySelector(".new-mark");
      row.toggleAttribute("data-new", isNew);
      if (isNew && !badge && title) {
        title.insertAdjacentElement("beforebegin", makeElement("span", "new-mark", "新"));
      } else if (!isNew && badge) {
        badge.remove();
      }
    });
  }

  function initNew() {
    if (!document.querySelector("[data-created]") && !DETAIL_PATTERN.test(window.location.pathname)) {
      return;
    }
    // 一次浏览期间「上次」不变，翻几页回来标记还在；下次再打开浏览器时才往前挪
    if (read(window.sessionStorage, NEW_SINCE_KEY) === null) {
      write(window.sessionStorage, NEW_SINCE_KEY, read(window.localStorage, LAST_VISIT_KEY) || "0");
    }
    write(window.localStorage, LAST_VISIT_KEY, String(Date.now()));
    document.addEventListener(SWAPPED_EVENT, markNew);
    markNew();
  }

  // 保存失败回来的页面：光标直接放到第一个出错的栏，长页面不用自己往下找
  function focusInvalid() {
    const field = document.querySelector("[aria-invalid='true']");
    if (field) {
      field.focus();
    }
  }

  // 手机上标签一行放不下：打开靠后的标签时，把它滚进来，免得看不出自己在哪
  function revealCurrentTab() {
    document.querySelectorAll(CURRENT_TAB_SELECTOR).forEach(function (tab) {
      const bar = tab.parentElement;
      bar.scrollLeft = tab.offsetLeft - bar.offsetLeft - (bar.clientWidth - tab.offsetWidth) / 2;
    });
  }

  initSubmit();
  revealCurrentTab();
  focusInvalid();
  initMenus();
  initCopy();
  initNew();
})();
