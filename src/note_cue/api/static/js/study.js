// 作业监督页与账号页：等同步结果、等扫码进展，有变化就刷新页面（不打断正在填的内容，见 js/poll.js）。
// 没有脚本时页面上有「刷新」链接。
//   [data-study-watch="状态地址"]  data-state / data-running / data-synced-at 是页面渲染时的状态，变了就刷新
//   [data-study-qr="进展地址"]     data-state 同上；data-seconds-left 还有多少秒过期，写进 [data-qr-left]
//   两者都有 data-refresh-url（刷新到哪里，不带提示）与 data-poll-seconds
(function () {
  "use strict";

  const MILLIS_PER_SECOND = 1000;
  const SECONDS_PER_MINUTE = 60;
  const EXPIRED_TEXT = "二维码过期了";

  function poll(element, url, isChanged) {
    window.noteCuePoll.watch({
      url: url,
      intervalMillis: Number(element.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND,
      isChanged: isChanged,
      // 二维码用完会从服务器上清掉，查不到也是有结果了
      isGoneChange: true,
      onChange: function () {
        window.noteCuePoll.refreshWhenIdle(function () {
          window.location.replace(element.getAttribute("data-refresh-url"));
        });
      },
    });
  }

  function watchSync(element) {
    poll(element, element.getAttribute("data-study-watch"), function (data) {
      return data.state !== element.getAttribute("data-state")
        || String(data.is_running) !== element.getAttribute("data-running")
        || String(data.last_success_at || "") !== element.getAttribute("data-synced-at");
    });
  }

  function leftText(seconds) {
    const minutes = Math.floor(seconds / SECONDS_PER_MINUTE);
    const rest = seconds % SECONDS_PER_MINUTE;
    return "二维码 " + (minutes ? minutes + " 分 " : "") + rest + " 秒后过期";
  }

  // 按本机走过的时间倒数：不拿服务器给的时刻和本机时钟比，两边可能不一致
  function countDown(element) {
    const label = element.querySelector("[data-qr-left]");
    const endsAt = window.performance.now() + Number(element.getAttribute("data-seconds-left")) * MILLIS_PER_SECOND;
    const timer = window.setInterval(show, MILLIS_PER_SECOND);
    function show() {
      const seconds = Math.ceil((endsAt - window.performance.now()) / MILLIS_PER_SECOND);
      if (seconds <= 0) {
        window.clearInterval(timer);
        label.textContent = EXPIRED_TEXT;
        return;
      }
      label.textContent = leftText(seconds);
    }
    show();
  }

  function watchQr(element) {
    countDown(element);
    poll(element, element.getAttribute("data-study-qr"), function (data) {
      return data.state !== element.getAttribute("data-state");
    });
  }

  document.querySelectorAll("[data-study-watch]").forEach(watchSync);
  document.querySelectorAll("[data-study-qr]").forEach(watchQr);
})();
