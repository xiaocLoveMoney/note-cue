// 日历页的增强（没有 JS 时 <details> 照样能点开卡片）：
// 同时只展开一张卡片，展开后滚到看得见的地方；点卡片以外的地方或按 Esc 关闭；进入页面时把网格滚到当前时间附近。
(() => {
  "use strict";

  const POP_SELECTOR = "details.cal-pop";
  const CARD_SELECTOR = ".event-card";
  const GUTTER_SELECTOR = ".cal-gutter";
  const SCROLL_ID = "cal-scroll";
  const NOW_ID = "cal-now";
  const ESCAPE_KEY = "Escape";
  const NOW_POSITION_RATIO = 1 / 3;

  const openPops = () => Array.from(document.querySelectorAll(`${POP_SELECTOR}[open]`));

  const closeAll = (except) => {
    openPops()
      .filter((pop) => pop !== except)
      .forEach((pop) => {
        pop.open = false;
      });
  };

  const handleToggle = (event) => {
    const target = event.target;
    if (target instanceof HTMLDetailsElement && target.matches(POP_SELECTOR) && target.open) {
      closeAll(target);
      target.querySelector(CARD_SELECTOR)?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  };

  const handleClick = (event) => {
    const isInsidePop = event.target instanceof Element && event.target.closest(POP_SELECTOR) !== null;
    if (!isInsidePop) {
      closeAll(null);
    }
  };

  // 与 app.js 约定一致：Esc 一次只收起一层，收了什么就 preventDefault，别的脚本据此不再处理
  const handleKeydown = (event) => {
    if (event.key !== ESCAPE_KEY || event.isComposing || event.defaultPrevented) {
      return;
    }
    const pops = openPops();
    if (pops.length === 0 || document.querySelector("dialog[open]")) {
      return;
    }
    event.preventDefault();
    closeAll(null);
    pops[0].querySelector("summary")?.focus();
  };

  // 竖向滚到当前时间；手机上七天放不下，横向再滚到今天
  const scrollToNow = () => {
    const scroller = document.getElementById(SCROLL_ID);
    const marker = document.getElementById(NOW_ID);
    if (!scroller || !marker) {
      return;
    }
    const frame = scroller.getBoundingClientRect();
    const position = marker.getBoundingClientRect();
    const gutterWidth = scroller.querySelector(GUTTER_SELECTOR)?.offsetWidth ?? 0;
    scroller.scrollTop += position.top - frame.top - scroller.clientHeight * NOW_POSITION_RATIO;
    scroller.scrollLeft += position.left - frame.left - gutterWidth;
  };

  document.addEventListener("toggle", handleToggle, true);
  document.addEventListener("click", handleClick);
  document.addEventListener("keydown", handleKeydown);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", scrollToNow);
  } else {
    scrollToNow();
  }
})();
