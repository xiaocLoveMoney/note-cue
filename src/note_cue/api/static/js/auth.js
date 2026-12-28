// 登录、注册等账号入口页的增强，事务前台与管理后台共用。没有脚本时页面照常可用，只是没有「显示口令」与提交中的转圈，
// 注册链接里的邀请码也要自己粘贴。
//   button[data-reveal="输入框 id"]  显示 / 隐藏那一栏口令；data-reveal-name 给出时换成那个叫法（如「密码」）
//   details[data-focus-input]        展开后把光标放进里面的输入框，收起后放回前面表单的输入框
//   提交按钮里的 .auth-busy          提交中的转圈图标，平时由 css/auth.css 藏着
//   #invite_code                     注册链接（/register#invite=邀请码）打开时，把邀请码填进来
(function () {
  "use strict";

  const DEFAULT_SECRET_NAME = "口令";
  const SHOW_VERB = "显示";
  const HIDE_VERB = "隐藏";
  const SHAKE_ANIMATION = "auth-shake";
  const SHAKEN_ATTRIBUTE = "data-shaken";
  const INVITE_INPUT_ID = "invite_code";
  // 与服务端 consts/web_consts.py 的 INVITE_FRAGMENT_KEY 一致
  const INVITE_FRAGMENT_KEY = "invite";
  // 邀请码只会有这些字符（secrets.token_urlsafe）
  const INVITE_CODE_PATTERN = /^[A-Za-z0-9_-]+$/;

  function setShown(button, input, isShown) {
    const name = button.getAttribute("data-reveal-name") || DEFAULT_SECRET_NAME;
    const text = (isShown ? HIDE_VERB : SHOW_VERB) + name;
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

  // js/front.js（管理后台是 js/hub.js）让按钮变忙时会清掉里面的图标，换成「正在处理…」：
  // 等它换完再把转圈放回最前面。恢复按钮时它会把原来的内容整个放回去，这里不用收拾
  function initBusyIcon(loader) {
    const button = loader.parentElement;
    button.form.addEventListener("submit", function () {
      window.setTimeout(function () {
        if (button.getAttribute("aria-busy") === "true") {
          button.prepend(loader);
        }
      }, 0);
    });
  }

  // 出错的那一栏晃过了就记下来，免得它藏起来再显示时又晃一次
  function initShake() {
    document.addEventListener("animationend", function (event) {
      if (event.animationName === SHAKE_ANIMATION) {
        event.target.setAttribute(SHAKEN_ATTRIBUTE, "");
      }
    });
  }

  // 邀请码放在片段里，不会发给服务器；读完就从地址栏去掉，免得留在屏幕上或被连着地址转发出去
  function fillInvite(input) {
    const code = new URLSearchParams(window.location.hash.slice(1)).get(INVITE_FRAGMENT_KEY);
    if (code === null) {
      return;
    }
    // 已有内容（出错后回填的）以它为准。管理后台的 js/hub.js 先执行，它找回的内容这时已经在框里
    if (!input.value && code.length <= input.maxLength && INVITE_CODE_PATTERN.test(code)) {
      input.value = code;
    }
    window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
  }

  function initInvite() {
    const input = document.getElementById(INVITE_INPUT_ID);
    if (!input) {
      return;
    }
    fillInvite(input);
    // 注册页已经开着时再打开注册链接，浏览器只换片段、不重新加载
    window.addEventListener("hashchange", function () {
      fillInvite(input);
    });
  }

  document.querySelectorAll("[data-reveal]").forEach(initReveal);
  document.querySelectorAll(".auth-busy").forEach(initBusyIcon);
  initShake();
  initInvite();
  document.querySelectorAll("details[data-focus-input]").forEach(initSwitch);
})();
