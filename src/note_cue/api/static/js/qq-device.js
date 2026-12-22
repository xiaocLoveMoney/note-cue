// QQ 接入页：账号密码登录进行中（登录中、等滑块、等新设备确认）时定时查询阶段，LLBot 自行推进后刷新页面。
// 同时查询登录阶段：Token 校验完成、扫码成功或二维码过期时刷新页面。查询地址由模板给出，带着是第几个 QQ。
// 没有 JS 时页面照常可用，只是需要手动刷新。
(function () {
  "use strict";

  var MILLIS_PER_SECOND = 1000;

  function initPasswordPolling() {
    var panel = document.querySelector("[data-password-poll]");
    if (!panel || !window.fetch) {
      return;
    }
    var statusUrl = panel.getAttribute("data-status-url");
    var phase = panel.getAttribute("data-phase");
    var intervalMillis = Number(panel.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND;
    if (!(intervalMillis > 0)) {
      return;
    }
    function scheduleNext() {
      window.setTimeout(poll, intervalMillis);
    }
    function poll() {
      window
        .fetch(statusUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          return response.ok ? response.json() : null;
        })
        .then(function (data) {
          if (data && data.phase && data.phase !== phase) {
            window.location.reload();
            return;
          }
          scheduleNext();
        })
        .catch(scheduleNext);
    }
    scheduleNext();
  }

  function initStagePolling() {
    var panel = document.querySelector("[data-qq-poll-url]");
    if (!panel || !window.fetch) {
      return;
    }
    var statusUrl = panel.getAttribute("data-qq-poll-url");
    var stage = panel.getAttribute("data-stage");
    var intervalMillis = Number(panel.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND;
    var expireMillis = Number(panel.getAttribute("data-qrcode-expire")) * MILLIS_PER_SECOND;
    if (expireMillis > 0) {
      window.setTimeout(function () {
        window.location.reload();
      }, expireMillis);
    }
    if (!(intervalMillis > 0)) {
      return;
    }
    function scheduleNext() {
      window.setTimeout(poll, intervalMillis);
    }
    function poll() {
      window
        .fetch(statusUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          return response.ok ? response.json() : null;
        })
        .then(function (data) {
          if (data && data.stage && data.stage !== stage) {
            window.location.reload();
            return;
          }
          scheduleNext();
        })
        .catch(scheduleNext);
    }
    scheduleNext();
  }

  initPasswordPolling();
  initStagePolling();
})();
