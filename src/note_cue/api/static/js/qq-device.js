// QQ 接入页：账号密码登录进行中（登录中、等滑块、等新设备确认）时查询阶段，LLBot 自行推进后刷新页面；
// 同时查询登录阶段：Token 校验完成、扫码成功或二维码过期时刷新页面。查询地址与间隔由模板给出，带着是第几个 QQ。
// 查询与刷新的时机见 js/poll.js。没有 JS 时页面照常可用，只是需要手动刷新。
(function () {
  "use strict";

  const MILLIS_PER_SECOND = 1000;
  const poller = window.noteCuePoll;

  function reload() {
    poller.refreshWhenIdle(function () {
      window.location.reload();
    });
  }

  function watchValue(panel, urlAttribute, valueAttribute, key) {
    const current = panel.getAttribute(valueAttribute);
    const intervalMillis = Number(panel.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND;
    if (!(intervalMillis > 0)) {
      return;
    }
    poller.watch({
      url: panel.getAttribute(urlAttribute),
      intervalMillis: intervalMillis,
      isChanged: function (data) {
        return Boolean(data[key]) && data[key] !== current;
      },
      onChange: reload,
    });
  }

  const passwordPanel = document.querySelector("[data-password-poll]");
  if (passwordPanel) {
    watchValue(passwordPanel, "data-status-url", "data-phase", "phase");
  }
  const stagePanel = document.querySelector("[data-qq-poll-url]");
  if (stagePanel) {
    const expireMillis = Number(stagePanel.getAttribute("data-qrcode-expire")) * MILLIS_PER_SECOND;
    if (expireMillis > 0) {
      window.setTimeout(reload, expireMillis);
    }
    watchValue(stagePanel, "data-qq-poll-url", "data-stage", "stage");
  }
})();
