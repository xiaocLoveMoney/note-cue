// note-cue 看板的少量交互：明暗 / 强调色切换、顶部进度条、下拉框自动提交、QQ 接入页状态轮询。
// 行为照 ProtoKit 的 ThemeToggle、AccentPicker、TopProgress 组件实现。
(function () {
  "use strict";

  var THEME_KEY = "note-cue-theme";
  var ACCENT_KEY = "note-cue-accent";
  var CROSSFADE_MILLIS = 350;
  var REVEAL_MILLIS = 550;
  var REVEAL_EASING = "cubic-bezier(0.215, 0.61, 0.355, 1)";
  var TRICKLE_MILLIS = 300;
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

  function applyWithCrossfade(change) {
    root.classList.add("theme-transition");
    change();
    window.setTimeout(function () {
      root.classList.remove("theme-transition");
    }, CROSSFADE_MILLIS);
  }

  // 从按钮位置向外扩散的圆形揭示；不支持 View Transitions 或用户要求减少动效时退回颜色渐变
  function applyWithReveal(change, button) {
    var isReduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!document.startViewTransition || isReduced) {
      applyWithCrossfade(change);
      return;
    }
    var rect = button.getBoundingClientRect();
    var x = rect.left + rect.width / 2;
    var y = rect.top + rect.height / 2;
    var radius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
    document.startViewTransition(change).ready.then(function () {
      root.animate(
        { clipPath: ["circle(0px at " + x + "px " + y + "px)", "circle(" + radius + "px at " + x + "px " + y + "px)"] },
        { duration: REVEAL_MILLIS, easing: REVEAL_EASING, pseudoElement: "::view-transition-new(root)" }
      );
    });
  }

  function initThemeToggle() {
    var button = document.getElementById("theme-toggle");
    if (!button) {
      return;
    }
    button.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyWithReveal(function () {
        root.setAttribute("data-theme", next);
      }, button);
      remember(THEME_KEY, next);
    });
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
        applyWithCrossfade(function () {
          root.setAttribute("data-accent", name);
        });
        remember(ACCENT_KEY, name);
        mark();
      });
    });
    mark();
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
      if (link && isPlainClick && !link.target && link.origin === window.location.origin) {
        start();
      }
    });
    document.addEventListener("submit", start);
    // 从浏览器的前进 / 后退缓存恢复页面时，把上次留下的进度条清掉
    window.addEventListener("pageshow", reset);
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

  // QQ 接入页：定时查询阶段，Token 校验完成、扫码成功或二维码过期时刷新页面
  function initQqPolling() {
    var panel = document.querySelector("[data-qq-poll]");
    if (!panel || !window.fetch) {
      return;
    }
    var stage = panel.getAttribute("data-stage");
    var intervalMillis = Number(panel.getAttribute("data-poll-seconds")) * 1000;
    var expireSeconds = Number(panel.getAttribute("data-qrcode-expire"));
    if (expireSeconds > 0) {
      window.setTimeout(function () {
        window.location.reload();
      }, expireSeconds * 1000);
    }
    function poll() {
      window
        .fetch("/qq/status", { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          return response.ok ? response.json() : null;
        })
        .then(function (data) {
          if (data && data.stage && data.stage !== stage) {
            window.location.reload();
            return;
          }
          window.setTimeout(poll, intervalMillis);
        })
        .catch(function () {
          window.setTimeout(poll, intervalMillis);
        });
    }
    window.setTimeout(poll, intervalMillis);
  }

  initThemeToggle();
  initAccentPicker();
  initTopProgress();
  initAutoSubmit();
  initQqPolling();
})();
