// 延后菜单（templates/_snooze.html）的增强：限定可选的时间范围、放不下时向上展开、方向键在选项间移动。
// 没有脚本时菜单照样能开合、能提交，时间是否合法由服务端判断。提交与撤销在 js/live.js，开合与 Esc 在 app.js。
(function () {
  "use strict";

  const MENU_SELECTOR = "details[data-snooze]";
  const PANEL_SELECTOR = ".snooze-panel";
  const OPTION_SELECTOR = ".snooze-option";
  const UNTIL_SELECTOR = "[data-snooze-until]";
  const SCROLLER_SELECTOR = "[data-keep-scroll]";
  const ZONE_SELECTOR = "[data-snooze-zone]";
  const UNTIL_FIELD = "until";
  const OFFSET_FIELD = "utc_offset";
  const DEVICE_ZONE_TEXT = "（按这台设备的时间）";
  const ZONE_LOCALE = "zh-CN";
  const FLIP_ATTRIBUTE = "data-flip";
  // 量菜单大小时加上：展开动画从缩小的样子开始，不停掉会量小（css/snooze.css）
  const MEASURING_ATTRIBUTE = "data-measuring";
  // 最多延后多少天，由服务端写在时间框上
  const MAX_DAYS_ATTRIBUTE = "data-max-days";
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
    until.max = inputText(dayLater(Number(until.getAttribute(MAX_DAYS_ATTRIBUTE))));
    // 写成缺省值而不是填进去的值：没动过的菜单不算有未保存的内容（见 live.js 的 isDirty）
    until.defaultValue = inputText(suggested);
    until.value = until.defaultValue;
    showZone(menu.querySelector(ZONE_SELECTOR));
  }

  // 页面上原来写的是服务端的时区（没有脚本时按它解释）。这里提交时会带上本机时区，说明也跟着改；两边相同就不必说
  function showZone(zone) {
    const now = new Date();
    // 比钟点而不比名字：同一个时区可以有几个名字
    zone.hidden = now.toLocaleString(ZONE_LOCALE) === now.toLocaleString(ZONE_LOCALE, { timeZone: zone.getAttribute("data-snooze-zone") });
    zone.textContent = DEVICE_ZONE_TEXT;
  }

  function place(menu) {
    const panel = menu.querySelector(PANEL_SELECTOR);
    const scroller = menu.closest(SCROLLER_SELECTOR);
    const area = scroller ? scroller.getBoundingClientRect() : { top: 0, bottom: window.innerHeight };
    const bottom = Math.min(area.bottom, window.innerHeight);
    const top = Math.max(area.top, 0);
    menu.removeAttribute(FLIP_ATTRIBUTE);
    panel.setAttribute(MEASURING_ATTRIBUTE, "");
    const box = panel.getBoundingClientRect();
    const isTooLow = box.bottom > bottom;
    menu.toggleAttribute(FLIP_ATTRIBUTE, isTooLow && menu.getBoundingClientRect().top - box.height > top);
    panel.scrollIntoView({ block: "nearest" });
    panel.removeAttribute(MEASURING_ATTRIBUTE);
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

  // 时间框里是本机时间，而服务端不知道本机时区，不说明就会按它自己的时区算。偏移按选的那一刻取，夏令时才对。
  // js/live.js 用 new FormData 取表单、浏览器整页提交，都会触发这个事件
  document.addEventListener("formdata", function (event) {
    const until = event.formData.get(UNTIL_FIELD);
    if (until && event.target.querySelector(UNTIL_SELECTOR)) {
      event.formData.set(OFFSET_FIELD, String(-new Date(until).getTimezoneOffset()));
    }
  });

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
