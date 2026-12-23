// 登录、注册等账号入口页的增强，事务前台与管理后台共用。没有脚本时页面照常可用，只是没有「显示口令」。
//   button[data-reveal="输入框 id"]  显示 / 隐藏那一栏口令
//   details[data-focus-input]        展开后把光标放进里面的输入框，收起后放回前面表单的输入框
(function () {
  "use strict";

  const SHOW_LABEL = "显示口令";
  const HIDE_LABEL = "隐藏口令";

  function setShown(button, input, isShown) {
    const text = isShown ? HIDE_LABEL : SHOW_LABEL;
    input.type = isShown ? "text" : "password";
    button.toggleAttribute("data-shown", isShown);
    button.setAttribute("aria-label", text);
    button.title = text;
  }

  function initReveal(button) {
    const input = document.getElementById(button.getAttribute("data-reveal"));
    button.hidden = false;
    button.addEventListener("click", function () {
      setShown(button, input, input.type === "password");
    });
    // 提交时变回口令框：浏览器才认得出这是口令，也不会把它当普通文字记进输入历史
    input.form.addEventListener("submit", function () {
      setShown(button, input, false);
    });
  }

  function initSwitch(details) {
    details.addEventListener("toggle", function () {
      const scope = details.open ? details : details.parentElement;
      scope.querySelector("input:not([type='hidden'])").focus();
    });
  }

  document.querySelectorAll("[data-reveal]").forEach(initReveal);
  document.querySelectorAll("details[data-focus-input]").forEach(initSwitch);
})();
