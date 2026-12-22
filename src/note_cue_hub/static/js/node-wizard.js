// 接入向导：复制按钮、已等待时间、定时查进度。没有脚本时页面照常可用，只是要手动选中复制、手动刷新。
(function () {
  "use strict";

  var MILLIS_PER_SECOND = 1000;
  var SECONDS_PER_MINUTE = 60;
  var COPIED_RESET_MILLIS = 2000;
  var HTTP_NOT_FOUND = 404;

  function selectText(element) {
    var range = document.createRange();
    range.selectNodeContents(element);
    var selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function initCopy() {
    document.querySelectorAll("[data-copy]").forEach(function (button) {
      var target = document.getElementById(button.getAttribute("data-copy"));
      if (!target) {
        return;
      }
      var original = button.textContent;
      function show(text) {
        button.textContent = text;
        window.setTimeout(function () {
          button.textContent = original;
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
        navigator.clipboard.writeText(target.textContent).then(function () {
          show("已复制");
        }, fallback);
      });
    });
  }

  function initWaited() {
    var label = document.querySelector("[data-waited]");
    if (!label) {
      return;
    }
    var startedAt = Date.now() - Number(label.getAttribute("data-waited")) * MILLIS_PER_SECOND;
    window.setInterval(function () {
      var seconds = Math.floor((Date.now() - startedAt) / MILLIS_PER_SECOND);
      var minutes = Math.floor(seconds / SECONDS_PER_MINUTE);
      label.textContent = "已等待 " + minutes + " 分 " + (seconds % SECONDS_PER_MINUTE) + " 秒";
    }, MILLIS_PER_SECOND);
  }

  function initPolling() {
    var panel = document.querySelector("[data-wizard-poll]");
    if (!panel || !window.fetch) {
      return;
    }
    var progressUrl = panel.getAttribute("data-wizard-poll");
    var intervalMillis = Number(panel.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND;
    var ignored = panel.getAttribute("data-ignored");
    if (!(intervalMillis > 0)) {
      return;
    }

    function goNext() {
      window.location.assign(panel.getAttribute("data-next"));
    }

    function hasChanged(data) {
      if (ignored && data.status === ignored) {
        return false;
      }
      return (
        String(data.step) !== panel.getAttribute("data-step") ||
        data.status !== panel.getAttribute("data-status") ||
        data.error !== panel.getAttribute("data-error")
      );
    }

    function scheduleNext() {
      window.setTimeout(poll, intervalMillis);
    }

    function poll() {
      window
        .fetch(progressUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          // 登录失效会被带去登录页，服务器被删会返回 404：都交给页面自己去显示
          if (response.redirected || response.status === HTTP_NOT_FOUND) {
            goNext();
            return null;
          }
          return response.ok ? response.json() : {};
        })
        .then(function (data) {
          if (data === null) {
            return;
          }
          if (data.step && hasChanged(data)) {
            goNext();
            return;
          }
          scheduleNext();
        })
        .catch(scheduleNext);
    }

    scheduleNext();
  }

  initCopy();
  initWaited();
  initPolling();
})();
