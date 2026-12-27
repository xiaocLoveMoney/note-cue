// 接入向导：已等待时间、定时查进度。没有脚本时页面照常可用，只是要手动刷新。复制按钮在 hub.js。
(function () {
  "use strict";

  var MILLIS_PER_SECOND = 1000;
  var SECONDS_PER_MINUTE = 60;
  var HTTP_NOT_FOUND = 404;
  // 偶尔一次查不到不用打扰人，连着几次才说
  var OFFLINE_AFTER_FAILURES = 3;
  // 连续查不到时间隔逐次加倍，到这里为止；平时的间隔由服务端给（data-poll-seconds，3 秒）
  var POLL_BACKOFF_FACTOR = 2;
  var MAX_POLL_INTERVAL_MILLIS = 30 * MILLIS_PER_SECOND;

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
    var baseIntervalMillis = Number(panel.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND;
    var ignored = panel.getAttribute("data-ignored");
    var offline = document.querySelector("[data-poll-offline]");
    var failures = 0;
    var timer = null;
    var isPolling = false;
    if (!(baseIntervalMillis > 0)) {
      return;
    }

    function setReachable(isReachable) {
      failures = isReachable ? 0 : failures + 1;
      offline.hidden = failures < OFFLINE_AFTER_FAILURES;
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

    // 标签页在后台时不排下一次，回到前台时 handleVisibility 会立刻查一次
    function scheduleNext() {
      isPolling = false;
      window.clearTimeout(timer);
      if (document.hidden) {
        return;
      }
      var backoffMillis = baseIntervalMillis * Math.pow(POLL_BACKOFF_FACTOR, failures);
      timer = window.setTimeout(poll, Math.min(backoffMillis, MAX_POLL_INTERVAL_MILLIS));
    }

    function handleVisibility() {
      window.clearTimeout(timer);
      // 上一次还没有结果时不重复发，它结束后会自己排下一次
      if (!document.hidden && !isPolling) {
        poll();
      }
    }

    function poll() {
      isPolling = true;
      window
        .fetch(progressUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          // 登录失效会被带去登录页，服务器被删会返回 404：都交给页面自己去显示
          if (response.redirected || response.status === HTTP_NOT_FOUND) {
            goNext();
            return null;
          }
          setReachable(response.ok);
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
        .catch(function () {
          setReachable(false);
          scheduleNext();
        });
    }

    document.addEventListener("visibilitychange", handleVisibility);
    scheduleNext();
  }

  initWaited();
  initPolling();
})();
