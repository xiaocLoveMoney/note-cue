// 在首屏渲染前恢复主题与强调色，避免暗色模式下先闪一下亮色。必须同步加载，不能加 defer。
(function () {
  var root = document.documentElement;
  var theme = null;
  var accent = null;
  try {
    theme = window.localStorage.getItem("note-cue-theme");
    accent = window.localStorage.getItem("note-cue-accent");
  } catch (error) {
    // 浏览器禁用了本地存储：按系统偏好显示，不记忆选择
    theme = null;
  }
  if (theme !== "dark" && theme !== "light") {
    theme = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  root.setAttribute("data-theme", theme);
  if (accent && /^[a-z]+$/.test(accent)) {
    root.setAttribute("data-accent", accent);
  }
})();
