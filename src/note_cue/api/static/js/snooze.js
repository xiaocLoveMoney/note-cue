// 延后菜单（templates/_snooze.html）的增强：限定可选的时间范围、放不下时向上展开、方向键在选项间移动。
// 没有脚本时菜单照样能开合、能提交，时间是否合法由服务端判断。提交与撤销在 js/live.js，开合与 Esc 在 app.js。
(function () {
  "use strict";

  const MENU_SELECTOR = "details[data-snooze]";
  const PANEL_SELECTOR = ".snooze-panel";
  const OPTION_SELECTOR = ".snooze-option";
  const UNTIL_SELECTOR = "[data-snooze-until]";
  const SCROLLER_SELECTOR = "[data-keep-scroll]";
  const FLIP_ATTRIBUTE = "data-flip";
  // 与服务端 consts/snooze_consts.MAX_SNOOZE_DAYS 一致
  const MAX_DAYS = 365;
  const DEFAULT_HOUR = 8;
  const MILLIS_PER_MINUTE = 60000;
  const MINUTE_TEXT_LENGTH = 16;
  const STEPS = { ArrowDown: 1, ArrowUp: -1 };

  // datetime-local 的写法：本地时间，精确到分钟
  function inputText(time) {
    const local = new Date(time.getTime() - time.getTimezoneOffset() * MILLIS_PER_MINUTE);
    return local.toISOString().slice(0, MINUTE_TEXT_LENGTH);
  }

  function dayLater(days) {
    const time = new Date();
    time.setDate(time.getDate() + days);
    return time;
  }

  function prepare(menu) {
    const until = menu.querySelector(UNTIL_SELECTOR);
    const earliest = new Date(Date.now() + MILLIS_PER_MINUTE);
    const suggested = dayLater(1);
    suggested.setHours(DEFAULT_HOUR, 0, 0, 0);
    until.min = inputText(earliest);
    until.max = inputText(dayLater(MAX_DAYS));
    // 写成缺省值而不是填进去的值：没动过的菜单不算有未保存的内容（见 live.js 的 isDirty）
    until.defaultValue = inputText(suggested);
    until.value = until.defaultValue;
  }

  function place(menu) {
    const panel = menu.querySelector(PANEL_SELECTOR);
    const scroller = menu.closest(SCROLLER_SELECTOR);
    const area = scroller ? scroller.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
    const bottom = Math.min(area.bottom, window.innerHeight);
    const top = Math.max(area.top, 0);
    menu.removeAttribute(FLIP_ATTRIBUTE);
    const box = panel.getBoundingClientRect();
    const isTooLow = box.bottom > bottom;
    menu.toggleAttribute(FLIP_ATTRIBUTE, isTooLow && menu.getBoundingClientRect().top - box.height > top);
    panel.scrollIntoView({ block: "nearest" });
  }

  // toggle 事件不冒泡，在捕获阶段接
  document.addEventListener("toggle", function (event) {
    const menu = event.target;
    if (!(menu instanceof HTMLDetailsElement) || !menu.matches(MENU_SELECTOR)) {
      return;
    }
    if (!menu.open) {
      const until = menu.querySelector(UNTIL_SELECTOR);
      until.value = until.defaultValue;
      return;
    }
    prepare(menu);
    place(menu);
    menu.querySelector(OPTION_SELECTOR).focus({ preventScroll: true });
  }, true);

  document.addEventListener("keydown", function (event) {
    const option = event.target.closest(MENU_SELECTOR + " " + OPTION_SELECTOR);
    const step = STEPS[event.key];
    if (!option || !step) {
      return;
    }
    const options = Array.from(option.closest(PANEL_SELECTOR).querySelectorAll(OPTION_SELECTOR));
    const index = options.indexOf(option) + step;
    options[(index + options.length) % options.length].focus();
    event.preventDefault();
  });
})();
