// 群分级页的增强（没有 JS 时复选框照样能勾选提交）：
// 工具栏「全选」勾选 / 取消当前列表里的全部群；勾选变化时实时显示已选数量。按钮的显隐由 css/list.css 决定。
// 改完一个群的分级后，选中的底色从原来那一档过渡到新的一档（样式在 css/groups.css）。
(() => {
  "use strict";

  const ITEM_SELECTOR = "input[data-bulk-item]";
  const SELECT_ALL_SELECTOR = "input[data-bulk-select-all]";
  const COUNT_SELECTOR = "[data-bulk-count]";
  const REVEAL_SELECTOR = "[data-bulk-status]";
  const SWAPPED_EVENT = "note-cue:swapped";
  const CONTAINER_SELECTOR = ".groups";
  // 勾选过之后写在容器上，工具栏换按钮时淡入（css/list.css）；刚打开页面时不写，免得一进来就播
  const SWITCHED_ATTRIBUTE = "data-bulk-switched";
  const ROW_SELECTOR = ".group-row";
  const TIER_OPTION_SELECTOR = ".tier-option";
  const ARRIVING_CLASS = "is-arriving";
  const LEAVING_CLASS = "is-leaving";

  // 群号 → 屏幕上这一刻的分级
  let shownTiers = new Map();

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
      document.querySelector(CONTAINER_SELECTOR)?.toggleAttribute(SWITCHED_ATTRIBUTE, true);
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

  const optionOf = (row, tier) =>
    Array.from(row.querySelectorAll(TIER_OPTION_SELECTOR)).find((option) => option.value === tier);

  // 列表是整块换掉的，新按钮没有「之前」可过渡：先摆成旧的样子，量一次让浏览器记下，再去掉，样式里的过渡就会播
  const showTierChanges = () => {
    const previousTiers = shownTiers;
    shownTiers = new Map();
    const marked = [];
    document.querySelectorAll(ROW_SELECTOR).forEach((row) => {
      const groupId = row.querySelector(ITEM_SELECTOR)?.value;
      const tier = row.dataset.tier;
      const previousTier = previousTiers.get(groupId);
      shownTiers.set(groupId, tier);
      if (previousTier !== undefined && previousTier !== tier) {
        marked.push([optionOf(row, tier), ARRIVING_CLASS], [optionOf(row, previousTier), LEAVING_CLASS]);
      }
    });
    if (marked.length === 0) {
      return;
    }
    marked.forEach(([option, name]) => option?.classList.add(name));
    document.body.getBoundingClientRect();
    marked.forEach(([option, name]) => option?.classList.remove(name));
  };

  const init = () => {
    document.addEventListener("change", handleChange);
    // 改完一个群的分级后列表是新换上的（js/live.js）；浏览器后退时会恢复勾选状态，数量都要重新对上
    document.addEventListener(SWAPPED_EVENT, show);
    document.addEventListener(SWAPPED_EVENT, showTierChanges);
    window.addEventListener("pageshow", show);
    show();
    showTierChanges();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
