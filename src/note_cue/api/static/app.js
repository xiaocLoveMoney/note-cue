// note-cue 看板外壳的少量交互：明暗 / 强调色 / 排列密度切换、搜索快捷键、顶部进度条、下拉框自动提交。
// 页面自己的脚本放在 js/ 下，由各页面模板的 scripts 块引入。
// 行为照 ProtoKit 的 ThemeToggle、AccentPicker、TopProgress 组件实现。
(function () {
  "use strict";

  var THEME_KEY = "note-cue-theme";
  var ACCENT_KEY = "note-cue-accent";
  var DENSITY_KEY = "note-cue-density";
  // 与 theme-init.js 的白名单一致：只接受设置页色板里的强调色
  var ACCENT_VALUES = ["neutral", "blue", "violet", "cyan", "green", "amber", "orange", "rose"];
  var DENSITY_VALUES = ["compact", "comfortable", "spacious"];
  var DENSITY_ATTRIBUTE = "data-density";
  var DENSITY_CHOICE_ATTRIBUTE = "data-density-choice";
  var CROSSFADE_MILLIS = 350;
  var TRICKLE_MILLIS = 300;
  var BUSY_EVENT = "note-cue:busy";
  var PROGRESS_START = 0.08;
  var PROGRESS_MAX = 0.994;
  var root = document.documentElement;

  function remember(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (error) {
      // 本地存储不可用时只影响「记住选择」，当前页面的切换照常生效
      return;
    }
  }

  // 只用颜色渐变，不用 View Transitions：它的整页快照盖在最上层，动画没放完时点什么都没反应
  function applyWithCrossfade(change) {
    root.classList.add("theme-transition");
    change();
    window.setTimeout(function () {
      root.classList.remove("theme-transition");
    }, CROSSFADE_MILLIS);
  }

  var systemDark = window.matchMedia("(prefers-color-scheme: dark)");

  function resolveTheme(preference) {
    if (preference === "system") {
      return systemDark.matches ? "dark" : "light";
    }
    return preference;
  }

  // 设置页的主题三选一（浅色 / 深色 / 跟随系统）：标出当前偏好
  function markThemeChoices() {
    var preference = root.getAttribute("data-theme-pref");
    document.querySelectorAll("[data-theme-choice]").forEach(function (choice) {
      var isActive = choice.getAttribute("data-theme-choice") === preference;
      choice.setAttribute("aria-checked", isActive ? "true" : "false");
      choice.setAttribute("data-state", isActive ? "active" : "inactive");
    });
  }

  function setThemePreference(preference) {
    applyWithCrossfade(function () {
      root.setAttribute("data-theme-pref", preference);
      root.setAttribute("data-theme", resolveTheme(preference));
    });
    remember(THEME_KEY, preference);
    markThemeChoices();
  }

  function initThemeToggle() {
    var button = document.getElementById("theme-toggle");
    if (button) {
      button.addEventListener("click", function () {
        setThemePreference(root.getAttribute("data-theme") === "dark" ? "light" : "dark");
      });
    }
    document.querySelectorAll("[data-theme-choice]").forEach(function (choice) {
      choice.addEventListener("click", function () {
        setThemePreference(choice.getAttribute("data-theme-choice"));
      });
    });
    // 跟随系统时，系统切换明暗后页面跟着变
    systemDark.addEventListener("change", function () {
      if (root.getAttribute("data-theme-pref") === "system") {
        applyWithCrossfade(function () {
          root.setAttribute("data-theme", resolveTheme("system"));
        });
      }
    });
    markThemeChoices();
  }

  function initAccentPicker() {
    var swatches = document.querySelectorAll(".accent-swatch");
    function mark() {
      var active = root.getAttribute("data-accent");
      swatches.forEach(function (swatch) {
        swatch.setAttribute("aria-checked", swatch.getAttribute("data-accent-value") === active ? "true" : "false");
      });
    }
    swatches.forEach(function (swatch) {
      swatch.addEventListener("click", function () {
        var name = swatch.getAttribute("data-accent-value");
        if (ACCENT_VALUES.indexOf(name) < 0) {
          return;
        }
        applyWithCrossfade(function () {
          root.setAttribute("data-accent", name);
        });
        remember(ACCENT_KEY, name);
        mark();
      });
    });
    mark();
  }

  // 排列密度：页面上任意位置的 [data-density-choice] 按钮都能切换（侧栏开关、设置页外观标签），
  // 用事件委托处理，后插入的按钮也生效；当前档标 aria-pressed="true"
  function markDensityChoices() {
    var density = root.getAttribute(DENSITY_ATTRIBUTE);
    document.querySelectorAll("[" + DENSITY_CHOICE_ATTRIBUTE + "]").forEach(function (choice) {
      choice.setAttribute("aria-pressed", choice.getAttribute(DENSITY_CHOICE_ATTRIBUTE) === density ? "true" : "false");
    });
  }

  function initDensitySwitch() {
    document.addEventListener("click", function (event) {
      var choice = event.target.closest("[" + DENSITY_CHOICE_ATTRIBUTE + "]");
      if (!choice) {
        return;
      }
      var density = choice.getAttribute(DENSITY_CHOICE_ATTRIBUTE);
      if (DENSITY_VALUES.indexOf(density) < 0) {
        return;
      }
      event.preventDefault();
      root.setAttribute(DENSITY_ATTRIBUTE, density);
      remember(DENSITY_KEY, density);
      markDensityChoices();
    });
    markDensityChoices();
  }

  // 离开当前页面时显示顶部进度条，进度按 NProgress 的规则缓慢爬升
  function initTopProgress() {
    var bar = document.querySelector(".top-progress-bar");
    if (!bar) {
      return;
    }
    var progress = 0;
    var timer = null;

    function render() {
      bar.style.transform = "translateX(" + (progress - 1) * 100 + "%)";
    }

    function trickle() {
      var amount = 0.005;
      if (progress < 0.2) {
        amount = 0.1;
      } else if (progress < 0.5) {
        amount = 0.04;
      } else if (progress < 0.8) {
        amount = 0.02;
      }
      progress = Math.min(progress + amount * (0.5 + Math.random()), PROGRESS_MAX);
      render();
    }

    function start() {
      if (timer !== null) {
        return;
      }
      progress = PROGRESS_START;
      bar.style.opacity = "1";
      render();
      timer = window.setInterval(trickle, TRICKLE_MILLIS);
    }

    function reset() {
      window.clearInterval(timer);
      timer = null;
      progress = 0;
      bar.style.opacity = "0";
      render();
    }

    document.addEventListener("click", function (event) {
      var link = event.target.closest("a[href]");
      var isPlainClick = event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
      var isPageLink = link && !link.target && !link.hasAttribute("download") && link.origin === window.location.origin;
      // 跳到本页锚点、或被页面脚本接管的链接不会离开页面，进度条也就不该走
      var isAnchor = isPageLink && link.hash && link.pathname + link.search === window.location.pathname + window.location.search;
      if (isPageLink && isPlainClick && !isAnchor) {
        afterDispatch(event, start);
      }
    });
    document.addEventListener("submit", function (event) {
      afterDispatch(event, function () {
        if (isLeavingSubmit(event)) {
          start();
        }
      });
    });
    // 页面脚本自己发请求时（js/live.js）也用这根进度条
    document.addEventListener(BUSY_EVENT, function (event) {
      if (event.detail) {
        start();
      } else {
        reset();
      }
    });
    // 从浏览器的前进 / 后退缓存恢复页面时，把上次留下的进度条清掉
    window.addEventListener("pageshow", reset);
  }

  // 等其他监听函数都跑完再看事件有没有被接管
  function afterDispatch(event, action) {
    window.setTimeout(function () {
      if (!event.defaultPrevented) {
        action();
      }
    }, 0);
  }

  function submitTarget(event) {
    return (event.submitter && event.submitter.getAttribute("formtarget")) || event.target.target;
  }

  // 新标签页打开与下载文件都不会离开当前页面
  function isLeavingSubmit(event) {
    return !submitTarget(event) && !event.target.hasAttribute("data-download");
  }

  function initAutoSubmit() {
    document.querySelectorAll("select[data-autosubmit]").forEach(function (select) {
      select.addEventListener("change", function () {
        select.form.requestSubmit();
      });
    });
    document.querySelectorAll("[data-js-hidden]").forEach(function (element) {
      element.hidden = true;
    });
  }

  // ⌘K / Ctrl+K 聚焦侧边栏的搜索框
  function initSearchShortcut() {
    var input = document.getElementById("global-search");
    if (!input) {
      return;
    }
    document.addEventListener("keydown", function (event) {
      var isShortcut = (event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k";
      if (isShortcut) {
        event.preventDefault();
        input.focus();
        input.select();
      }
    });
  }

  initThemeToggle();
  initAccentPicker();
  initDensitySwitch();
  initSearchShortcut();
  initTopProgress();
  initAutoSubmit();
})();
