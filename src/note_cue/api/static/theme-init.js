// 在首屏渲染前恢复主题、排列密度与侧栏开合，避免暗色模式下先闪一下亮色、列表与侧栏先按默认样子排一遍。
// 必须同步加载，不能加 defer。键名与取值和 app.js 一致。
//   <html data-js>          有脚本可用：样式据此显示要脚本才能用的按钮、把手机上的侧栏变成抽屉
//   <html data-theme-pref>  主题偏好 light / dark / system（跟随系统，也是没存过时的默认值）
//   <html data-theme>       实际生效的明暗
//   <html data-density>     default（默认）/ comfortable / compact；旧值 spacious 读作 default
//   <html data-sidebar>     expanded / collapsed；没存过时宽屏展开，窄屏（1024px 及以下）收起
(function () {
  "use strict";

  const THEME_KEY = "note-cue-theme";
  const DENSITY_KEY = "note-cue-density";
  const SIDEBAR_KEY = "note-cue-sidebar";
  const THEME_VALUES = ["light", "dark"];
  // 旧值 spacious 不在表里，自然落到 default
  const DENSITY_VALUES = ["default", "comfortable", "compact"];
  const SIDEBAR_VALUES = ["expanded", "collapsed"];
  const COMPACT_SHELL_QUERY = "(max-width: 1024px)";
  const root = document.documentElement;

  function read(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (error) {
      console.warn("theme-init: 浏览器不让读本地存储，按默认外观显示", error);
      return null;
    }
  }

  function pick(value, allowed, fallback) {
    return allowed.indexOf(value) === -1 ? fallback : value;
  }

  const preference = pick(read(THEME_KEY), THEME_VALUES, "system");
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  const defaultSidebar = window.matchMedia(COMPACT_SHELL_QUERY).matches ? "collapsed" : "expanded";
  root.setAttribute("data-js", "");
  root.setAttribute("data-theme-pref", preference);
  root.setAttribute("data-theme", preference === "system" ? systemTheme : preference);
  root.setAttribute("data-density", pick(read(DENSITY_KEY), DENSITY_VALUES, "default"));
  root.setAttribute("data-sidebar", pick(read(SIDEBAR_KEY), SIDEBAR_VALUES, defaultSidebar));
})();
