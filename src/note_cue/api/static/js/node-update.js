// 系统更新页：正在更新或等更新程序处理时，隔几秒看一次页面，步骤变了或做完了就刷新。
// 更新期间网站会短暂打不开，查询失败时越查越慢、恢复后继续（见 js/poll.js）。没有 JS 时手动刷新即可。
(function () {
  "use strict";

  const POLL_MILLIS = 5000;
  const STATE_ATTRIBUTE = "data-update-state";
  const poller = window.noteCuePoll;

  function stateOf(root) {
    const mark = root.querySelector("[" + STATE_ATTRIBUTE + "]");
    return mark && mark.getAttribute(STATE_ATTRIBUTE);
  }

  const shown = stateOf(document);
  if (!shown) {
    return;
  }
  const pageUrl = window.location.pathname;
  poller.watch({
    url: pageUrl,
    intervalMillis: POLL_MILLIS,
    read: async function (response) {
      return new DOMParser().parseFromString(await response.text(), "text/html");
    },
    isChanged: function (page) {
      return stateOf(page) !== shown;
    },
    onChange: function () {
      // 去掉地址里的提示参数，免得已经做完了还显示「已同意更新」
      poller.refreshWhenIdle(function () {
        window.location.replace(pageUrl);
      });
    },
  });
})();
