// QQ 接入页的槽位状态：分配、恢复完成或排队位置变化时刷新页面（列表页看全部位置）；出口异常时隔一会儿整页刷新，看是否已恢复。
// 查询与刷新的时机见 js/poll.js。没有 JS 时页面照常可用，只是需要手动刷新。
(function () {
  "use strict";

  const MILLIS_PER_SECOND = 1000;
  const poller = window.noteCuePoll;
  const panel = document.querySelector("[data-slot-panel]");
  if (!panel) {
    return;
  }

  function millisOf(name) {
    const seconds = Number(panel.getAttribute(name));
    return seconds > 0 ? seconds * MILLIS_PER_SECOND : 0;
  }

  // 刷新时去掉地址里的提示参数，免得状态已经变了还显示上一次操作的提示
  function refresh() {
    poller.refreshWhenIdle(function () {
      window.location.replace(panel.getAttribute("data-slot-page-url"));
    });
  }

  const reloadMillis = millisOf("data-slot-reload-seconds");
  const intervalMillis = millisOf("data-slot-poll-seconds");
  if (reloadMillis) {
    window.setTimeout(refresh, reloadMillis);
  } else if (intervalMillis) {
    const snapshot = JSON.parse(panel.getAttribute("data-slot-snapshot"));
    poller.watch({
      url: panel.getAttribute("data-slot-status-url"),
      intervalMillis: intervalMillis,
      isChanged: function (data) {
        return Object.keys(snapshot).some(function (key) {
          return data[key] !== snapshot[key];
        });
      },
      onChange: refresh,
    });
  }
})();
