// QQ 切换器与筛选菜单的增强：点到外面或按 Esc 时收起。没有脚本时 <details> 照样能开合、链接照样能点。
(() => {
  "use strict";

  const OPEN_MENU_SELECTOR = "details[data-qq-menu][open]";
  const openMenus = () => Array.from(document.querySelectorAll(OPEN_MENU_SELECTOR));

  document.addEventListener("click", (event) => {
    openMenus().forEach((menu) => {
      if (!menu.contains(event.target)) {
        menu.open = false;
      }
    });
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") {
      return;
    }
    openMenus().forEach((menu) => {
      const hadFocus = menu.contains(document.activeElement);
      menu.open = false;
      if (hadFocus) {
        menu.querySelector("summary").focus();
      }
    });
  });
})();
