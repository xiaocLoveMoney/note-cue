// 等后台进展的页面共用的轮询（QQ 接入、更新网站）：标签页藏在后面时停，回到前面立刻查一次；连续失败时越查越慢，成功后恢复；
// 有进展要刷新整页时，只在页面看得见、而且没有正在填的内容时刷新，否则先提示，等填完或点「刷新」再换。
(function () {
  "use strict";

  const BACKOFF_FACTOR = 2;
  const MAX_INTERVAL_MILLIS = 30000;
  const IDLE_CHECK_MILLIS = 1000;
  const HTTP_NOT_FOUND = 404;
  const FIELD_SELECTOR = "input:not([type='hidden']):not([type='checkbox']):not([type='radio']), textarea";
  const PENDING_TEXT = "页面有新进展。你填的内容还没提交，所以没有自动刷新。";

  function isEditing() {
    const active = document.activeElement;
    const isTyping = Boolean(active) && active.matches(FIELD_SELECTOR) && active.value !== "";
    const isSubmitting = document.querySelector("form[data-submitting], dialog[open]") !== null;
    const hasInput = Array.from(document.querySelectorAll(FIELD_SELECTOR)).some(function (field) {
      return field.value !== field.defaultValue;
    });
    return isTyping || isSubmitting || hasInput;
  }

  function showPending(refresh) {
    const bar = document.createElement("div");
    bar.className = "snackbar";
    bar.setAttribute("role", "status");
    const text = document.createElement("span");
    text.textContent = PENDING_TEXT;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "snackbar-undo";
    button.textContent = "刷新";
    button.addEventListener("click", refresh);
    bar.append(text, button);
    document.body.append(bar);
  }

  /**
   * 等到不打扰人的时候再刷新页面。
   * @param {function(): void} refresh 真正刷新页面的函数。
   */
  function refreshWhenIdle(refresh) {
    let isPending = false;
    (function check() {
      if (document.hidden) {
        document.addEventListener("visibilitychange", check, { once: true });
        return;
      }
      if (!isEditing()) {
        refresh();
        return;
      }
      if (!isPending) {
        isPending = true;
        showPending(refresh);
      }
      window.setTimeout(check, IDLE_CHECK_MILLIS);
    })();
  }

  /**
   * 定时查询一个地址，直到有变化。
   * @param {{url: string, intervalMillis: number, isChanged: function(*): boolean, onChange: function(): void,
   *   read: (function(Response): Promise<*>|undefined), isGoneChange: (boolean|undefined)}} options
   *   查询地址、正常间隔、怎样算有变化、变化后做什么（只调用一次）、怎样读响应（缺省按 JSON）、
   *   404 算不算有变化（缺省算查询失败）。
   */
  function watch(options) {
    const read = options.read || function (response) {
      return response.json();
    };
    let delay = options.intervalMillis;
    let timer = null;
    let isRunning = false;
    let isDone = false;

    function schedule() {
      window.clearTimeout(timer);
      if (!isDone && !document.hidden) {
        timer = window.setTimeout(query, delay);
      }
    }

    async function query() {
      if (isRunning || isDone || document.hidden) {
        return;
      }
      isRunning = true;
      try {
        const response = await window.fetch(options.url, {
          credentials: "same-origin",
        });
        if (options.isGoneChange && response.status === HTTP_NOT_FOUND) {
          isDone = true;
          options.onChange();
          return;
        }
        if (!response.ok || response.redirected) {
          throw new Error("status " + response.status);
        }
        const data = await read(response);
        delay = options.intervalMillis;
        if (options.isChanged(data)) {
          isDone = true;
          options.onChange();
        }
      } catch (error) {
        delay = Math.min(delay * BACKOFF_FACTOR, MAX_INTERVAL_MILLIS);
        console.warn("poll: 查询失败，稍后再试", error);
      } finally {
        isRunning = false;
        schedule();
      }
    }

    document.addEventListener("visibilitychange", function () {
      window.clearTimeout(timer);
      if (!document.hidden) {
        query();
      }
    });
    schedule();
  }

  window.noteCuePoll = { watch: watch, refreshWhenIdle: refreshWhenIdle };
})();
