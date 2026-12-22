// QQ 接入页的槽位状态：分配、恢复完成或排队位置变化时刷新页面（列表页看全部位置）；出口异常时隔一会儿整页刷新，看是否已恢复。
// 没有 JS 时页面照常可用，只是需要手动刷新。
(function () {
  "use strict";

  var MILLIS_PER_SECOND = 1000;

  var panel = document.querySelector("[data-slot-panel]");
  if (!panel || !window.fetch) {
    return;
  }
  // 地址由模板给出：看的是哪个位置，服务端才知道
  var statusUrl = panel.getAttribute("data-slot-status-url");
  var pageUrl = panel.getAttribute("data-slot-page-url");

  // 刷新时去掉地址里的提示参数，免得状态已经变了还显示上一次操作的提示
  function refresh() {
    window.location.replace(pageUrl);
  }

  function secondsOf(panel, name) {
    var seconds = Number(panel.getAttribute(name));
    return seconds > 0 ? seconds : 0;
  }

  function initSlotPolling(panel, intervalMillis) {
    var snapshot = JSON.parse(panel.getAttribute("data-slot-snapshot"));
    function scheduleNext() {
      window.setTimeout(poll, intervalMillis);
    }
    function poll() {
      window
        .fetch(statusUrl, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          return response.ok && !response.redirected ? response.json() : null;
        })
        .then(function (data) {
          var isChanged =
            data !== null &&
            Object.keys(snapshot).some(function (key) {
              return data[key] !== snapshot[key];
            });
          if (isChanged) {
            refresh();
            return;
          }
          scheduleNext();
        })
        .catch(scheduleNext);
    }
    scheduleNext();
  }

  var reloadSeconds = secondsOf(panel, "data-slot-reload-seconds");
  var pollSeconds = secondsOf(panel, "data-slot-poll-seconds");
  if (reloadSeconds) {
    window.setTimeout(refresh, reloadSeconds * MILLIS_PER_SECOND);
  } else if (pollSeconds) {
    initSlotPolling(panel, pollSeconds * MILLIS_PER_SECOND);
  }
})();
