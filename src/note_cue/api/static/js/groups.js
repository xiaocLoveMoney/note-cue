// 群分级页的增强（没有 JS 时复选框照样能勾选提交）：
// 表头「全选」勾选 / 取消当前列表里的全部群；勾选变化时实时显示已选数量。
(() => {
  "use strict";

  const ITEM_SELECTOR = "input[data-bulk-item]";
  const SELECT_ALL_SELECTOR = "input[data-bulk-select-all]";
  const COUNT_SELECTOR = "[data-bulk-count]";
  const REVEAL_SELECTOR = "[data-bulk-status], [data-bulk-apply-count]";

  const items = () => Array.from(document.querySelectorAll(ITEM_SELECTOR));

  const refresh = () => {
    const all = items();
    const checked = all.filter((item) => item.checked).length;
    document.querySelectorAll(COUNT_SELECTOR).forEach((element) => {
      element.textContent = String(checked);
    });
    const selectAll = document.querySelector(SELECT_ALL_SELECTOR);
    if (selectAll instanceof HTMLInputElement) {
      selectAll.checked = all.length > 0 && checked === all.length;
      selectAll.indeterminate = checked > 0 && checked < all.length;
    }
  };

  const handleChange = (event) => {
    const target = event.target;
    if (!(target instanceof HTMLInputElement)) {
      return;
    }
    if (target.matches(SELECT_ALL_SELECTOR)) {
      items().forEach((item) => {
        item.checked = target.checked;
      });
    }
    if (target.matches(`${SELECT_ALL_SELECTOR}, ${ITEM_SELECTOR}`)) {
      refresh();
    }
  };

  const init = () => {
    if (items().length === 0) {
      return;
    }
    document.querySelectorAll(`${SELECT_ALL_SELECTOR}, ${REVEAL_SELECTOR}`).forEach((element) => {
      element.hidden = false;
    });
    document.addEventListener("change", handleChange);
    // 浏览器后退时会恢复勾选状态，数量要跟着对上
    window.addEventListener("pageshow", refresh);
    refresh();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
