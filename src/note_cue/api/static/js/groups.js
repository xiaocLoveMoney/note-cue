// 群分级页的增强（没有 JS 时复选框照样能勾选提交）：
// 表头「全选」勾选 / 取消当前列表里的全部群；勾选变化时实时显示已选数量。
(() => {
  "use strict";

  const ITEM_SELECTOR = "input[data-bulk-item]";
  const SELECT_ALL_SELECTOR = "input[data-bulk-select-all]";
  const COUNT_SELECTOR = "[data-bulk-count]";
  const REVEAL_SELECTOR = "[data-bulk-status], [data-bulk-apply-count]";

  const APPLY_SELECTOR = "[data-bulk-apply]";
  const SWAPPED_EVENT = "note-cue:swapped";

  const items = () => Array.from(document.querySelectorAll(ITEM_SELECTOR));

  const refresh = () => {
    const all = items();
    const checked = all.filter((item) => item.checked).length;
    document.querySelectorAll(COUNT_SELECTOR).forEach((element) => {
      element.textContent = String(checked);
    });
    // 一个都没勾时按钮点了也没用，直接变灰
    document.querySelectorAll(APPLY_SELECTOR).forEach((button) => {
      button.disabled = checked === 0;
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

  const show = () => {
    if (items().length === 0) {
      return;
    }
    document.querySelectorAll(`${SELECT_ALL_SELECTOR}, ${REVEAL_SELECTOR}`).forEach((element) => {
      element.hidden = false;
    });
    refresh();
  };

  const init = () => {
    document.addEventListener("change", handleChange);
    // 改完一个群的分级后列表是新换上的（js/live.js）；浏览器后退时会恢复勾选状态，数量都要重新对上
    document.addEventListener(SWAPPED_EVENT, show);
    window.addEventListener("pageshow", show);
    show();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
