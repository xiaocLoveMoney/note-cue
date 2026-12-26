// 「今天」页的日概要条（templates/lists/_day_strip.html）。没有这个脚本时照样能横向滚动，箭头是页内链接。
//   1. 箭头：滚动而不改地址，滚到头的那一侧不显示；
//   2. 列表里的一条先收起来、过了撤销时间才提交（js/live.js），这期间几个数、「下一件」与明天的安排按列表现在的样子重数；
//   3. 右侧分屏时，点概要条里的一件事等于点列表里的那一行，不整页打开。
(function () {
  "use strict";

  const SWAPPED_EVENT = "note-cue:swapped";
  const ROWS_SELECTOR = "[data-live='list'] [data-item]";
  const SHOWN_SELECTOR = ":not([hidden])";
  const CONFIRMED_COUNT = "confirmed";
  const CONFIRMED_BUCKET = "today";
  const ITEM_ATTRIBUTE = "data-day-item";
  const COUNT_ATTRIBUTE = "data-day-count";
  const TOMORROW_ITEM_SELECTOR = ".day-tomorrow [data-day-item]:not([hidden])";
  // 没有滚到头时，两侧的箭头才显示（css/day-strip.css）
  const CAN_PREV_ATTRIBUTE = "data-can-prev";
  const CAN_NEXT_ATTRIBUTE = "data-can-next";
  // 缩放时滚动位置带小数，差不到一个像素也算到头
  const EDGE_TOLERANCE = 1;
  // 已经在明天里时，每按一次往后翻半屏
  const PAGE_RATIO = 0.5;

  const strip = document.querySelector("[data-day-strip]");
  if (!strip) {
    return;
  }
  const scroller = strip.querySelector("[data-day-scroller]");

  // ---------------------------------------------------------------- 与列表对齐

  function countShown(bucket, extraSelector) {
    const selector = ".mail-section[data-bucket='" + bucket + "'] [data-item]" + SHOWN_SELECTOR;
    return document.querySelectorAll(selector + (extraSelector || "")).length;
  }

  function showCounts() {
    strip.querySelectorAll("[" + COUNT_ATTRIBUTE + "]").forEach(function (element) {
      const name = element.getAttribute(COUNT_ATTRIBUTE);
      const count = name === CONFIRMED_COUNT
        ? countShown(CONFIRMED_BUCKET, " [data-confirmed-mark]" + SHOWN_SELECTOR)
        : countShown(name);
      element.textContent = String(count);
      element.closest(".day-count").toggleAttribute("data-zero", count === 0);
    });
  }

  function showTomorrow() {
    const items = strip.querySelectorAll(TOMORROW_ITEM_SELECTOR);
    strip.querySelector("[data-day-some]").hidden = items.length === 0;
    strip.querySelector("[data-day-none]").hidden = items.length > 0;
    if (items.length > 0) {
      strip.querySelector("[data-day-total]").textContent = String(items.length);
      strip.querySelector("[data-day-first]").textContent = items[0].querySelector("[data-day-clock]").textContent;
    }
  }

  function followList() {
    const hiddenIds = new Set(Array.from(document.querySelectorAll(ROWS_SELECTOR + "[hidden]")).map(function (row) {
      return row.getAttribute("data-item");
    }));
    strip.querySelectorAll("[" + ITEM_ATTRIBUTE + "]").forEach(function (element) {
      element.hidden = hiddenIds.has(element.getAttribute(ITEM_ATTRIBUTE));
    });
    showCounts();
    showTomorrow();
    showArrows();
  }

  // ---------------------------------------------------------------- 滚动

  function showArrows() {
    const end = scroller.scrollWidth - scroller.clientWidth;
    strip.toggleAttribute(CAN_PREV_ATTRIBUTE, scroller.scrollLeft > EDGE_TOLERANCE);
    strip.toggleAttribute(CAN_NEXT_ATTRIBUTE, scroller.scrollLeft < end - EDGE_TOLERANCE);
  }

  // 平滑与否由样式决定（scroll-behavior），减弱动效时在那里关掉
  function scrollToCard(link) {
    const card = strip.querySelector(link.getAttribute("href"));
    card.scrollIntoView({ block: "nearest", inline: "start" });
  }

  function turn(link) {
    const isPastToday = link.matches("[data-day-next]") && strip.hasAttribute(CAN_PREV_ATTRIBUTE);
    if (isPastToday) {
      scroller.scrollBy({ left: scroller.clientWidth * PAGE_RATIO });
    } else {
      scrollToCard(link);
    }
  }

  // ---------------------------------------------------------------- 点击

  // 右侧分屏时列表里对应的那一行；不分屏、或列表里没有它时为 null，照常跟着链接走
  function rowLinkOf(link) {
    const owner = link.closest("[" + ITEM_ATTRIBUTE + "]");
    if (!owner || !document.querySelector("[data-pane]")) {
      return null;
    }
    const itemId = owner.getAttribute(ITEM_ATTRIBUTE);
    return document.querySelector("[data-live='list'] [data-item='" + itemId + "'] [data-row-link]");
  }

  // 挂在概要条上：比 js/live.js 挂在 document 上的先执行，它看到已经处理过就不再管
  strip.addEventListener("click", function (event) {
    const link = event.target.closest("a[href]");
    if (!link || !window.noteCueShell.isPlainClick(event)) {
      return;
    }
    if (link.matches("[data-day-prev], [data-day-next]")) {
      event.preventDefault();
      turn(link);
      return;
    }
    const rowLink = rowLinkOf(link);
    if (rowLink) {
      event.preventDefault();
      rowLink.click();
    }
  });

  scroller.addEventListener("scroll", showArrows, { passive: true });
  new ResizeObserver(showArrows).observe(scroller);
  document.addEventListener(SWAPPED_EVENT, followList);
  showArrows();
})();
