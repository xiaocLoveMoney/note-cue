// 外壳的交互，事务前台与管理后台共用：明暗与排列密度、侧栏开合、快速设置、弹出菜单、搜索快捷键、顶部进度条、
// 滚动位置、下拉框自动提交。没有脚本时页面照常可用（见 css/shell.css 里 [data-js] 的说明）。
// 页面自己的脚本放在 js/ 下，由各页面模板的 scripts 块引入；单键快捷键一律在 js/keys.js。
(function () {
  "use strict";

  // 键名与取值和 theme-init.js 一致
  const THEME_KEY = "note-cue-theme";
  const DENSITY_KEY = "note-cue-density";
  const SIDEBAR_KEY = "note-cue-sidebar";
  const SCROLL_KEY = "note-cue-scroll";
  const THEME_SYSTEM = "system";
  const DENSITY_VALUES = ["default", "comfortable", "compact"];
  const SIDEBAR_EXPANDED = "expanded";
  const SIDEBAR_COLLAPSED = "collapsed";
  const THEME_ATTRIBUTE = "data-theme";
  const PREFERENCE_ATTRIBUTE = "data-theme-pref";
  const THEME_CHOICE_ATTRIBUTE = "data-theme-choice";
  const DENSITY_ATTRIBUTE = "data-density";
  const DENSITY_CHOICE_ATTRIBUTE = "data-density-choice";
  const SIDEBAR_ATTRIBUTE = "data-sidebar";
  const DRAWER_ATTRIBUTE = "data-drawer-open";
  const COMPACT_SHELL_QUERY = "(max-width: 1024px)";
  const DRAWER_QUERY = "(max-width: 768px)";
  const MENU_SELECTOR = "details[data-menu]";
  const SCROLLER_SELECTOR = "#main, [data-keep-scroll]";
  const BEHIND_DRAWER_SELECTOR = ".topbar, #main, .side-strip, .side-panel, .compose-fab";
  const PAGE_SCROLL_KEYS = [" ", "PageDown", "PageUp", "Home", "End", "ArrowDown", "ArrowUp"];
  const RESTORED_NAVIGATIONS = ["back_forward", "reload"];
  const SCROLL_ENTRY_LIMIT = 50;
  const CROSSFADE_MILLIS = 350;
  const TRICKLE_MILLIS = 300;
  const BUSY_EVENT = "note-cue:busy";
  const NAV_ITEM_SELECTOR = ".sidebar .nav-item[href]";
  const NAV_PENDING_ATTRIBUTE = "data-nav-pending";
  const NAV_REGION_SELECTOR = "[data-live='nav']";
  const NAV_COUNT_SELECTOR = ".nav-count";
  const BUMPED_CLASS = "is-bumped";
  const PROGRESS_START = 0.08;
  const PROGRESS_MAX = 0.994;
  const root = document.documentElement;

  function read(storage, key) {
    try {
      return storage.getItem(key);
    } catch (error) {
      console.warn("app: 浏览器不让读本地存储", error);
      return null;
    }
  }

  // 本地存储不可用时只影响「记住选择」，当前页面的切换照常生效
  function remember(storage, key, value) {
    try {
      storage.setItem(key, value);
    } catch (error) {
      console.warn("app: 浏览器不让写本地存储，这次的选择不会记住", error);
    }
  }

  // 普通的左键点击；按着修饰键点是想在新标签页、新窗口打开或下载，脚本不能接管
  function isPlainClick(event) {
    return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
  }

  // 本文件最先加载，后面的脚本（js/live.js、js/compose.js、js/side-panel.js）也用
  window.noteCueShell = { isPlainClick: isPlainClick };

  // ---------------------------------------------------------------- 主题与密度

  // 只用颜色渐变，不用 View Transitions：它的整页快照盖在最上层，动画没放完时点什么都没反应
  function applyWithCrossfade(change) {
    root.classList.add("theme-transition");
    change();
    window.setTimeout(function () {
      root.classList.remove("theme-transition");
    }, CROSSFADE_MILLIS);
  }

  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");

  function resolveTheme(preference) {
    if (preference === THEME_SYSTEM) {
      return systemDark.matches ? "dark" : "light";
    }
    return preference;
  }

  // 标出当前档
  function markChoices(attribute, current) {
    document.querySelectorAll("[" + attribute + "]").forEach(function (choice) {
      const isActive = choice.getAttribute(attribute) === current;
      choice.setAttribute("aria-pressed", String(isActive));
      choice.setAttribute("data-state", isActive ? "active" : "inactive");
    });
  }

  function setThemePreference(preference) {
    applyWithCrossfade(function () {
      root.setAttribute(PREFERENCE_ATTRIBUTE, preference);
      root.setAttribute(THEME_ATTRIBUTE, resolveTheme(preference));
    });
    remember(window.localStorage, THEME_KEY, preference);
    markChoices(THEME_CHOICE_ATTRIBUTE, preference);
    playThemeIcon();
  }

  // 换成哪种明暗，就让那一项的日 / 月图标播一次。管理后台没有 js/motion.js，只有悬停动画
  function playThemeIcon() {
    if (window.noteCueMotion) {
      const choice = "[" + THEME_CHOICE_ATTRIBUTE + "='" + root.getAttribute(THEME_ATTRIBUTE) + "']";
      document.querySelectorAll(choice + " > .icon").forEach(window.noteCueMotion.playIcon);
    }
  }

  function setDensity(density) {
    root.setAttribute(DENSITY_ATTRIBUTE, density);
    remember(window.localStorage, DENSITY_KEY, density);
    markChoices(DENSITY_CHOICE_ATTRIBUTE, density);
  }

  // 快速设置与设置页「外观」用同样的标记，用事件委托处理，后插入的按钮也生效
  function initAppearance() {
    document.addEventListener("click", function (event) {
      const theme = event.target.closest("[" + THEME_CHOICE_ATTRIBUTE + "]");
      const density = event.target.closest("[" + DENSITY_CHOICE_ATTRIBUTE + "]");
      if (theme) {
        setThemePreference(theme.getAttribute(THEME_CHOICE_ATTRIBUTE));
      } else if (density && DENSITY_VALUES.indexOf(density.getAttribute(DENSITY_CHOICE_ATTRIBUTE)) !== -1) {
        setDensity(density.getAttribute(DENSITY_CHOICE_ATTRIBUTE));
      }
    });
    // 跟随系统时，系统切换明暗后页面跟着变
    systemDark.addEventListener("change", function () {
      if (root.getAttribute(PREFERENCE_ATTRIBUTE) === THEME_SYSTEM) {
        applyWithCrossfade(function () {
          root.setAttribute(THEME_ATTRIBUTE, resolveTheme(THEME_SYSTEM));
        });
      }
    });
    markChoices(THEME_CHOICE_ATTRIBUTE, root.getAttribute(PREFERENCE_ATTRIBUTE));
    markChoices(DENSITY_CHOICE_ATTRIBUTE, root.getAttribute(DENSITY_ATTRIBUTE));
  }

  // ---------------------------------------------------------------- 侧栏
  // 宽屏：展开与收起两档，记在本地。手机：平时藏在左边，点菜单按钮滑出来，不记状态。

  const drawerMedia = window.matchMedia(DRAWER_QUERY);
  const navToggle = document.querySelector("[data-nav-toggle]");
  const sidebar = document.getElementById("sidebar");

  function isDrawerOpen() {
    return root.hasAttribute(DRAWER_ATTRIBUTE);
  }

  function markNavToggle() {
    const isOpen = drawerMedia.matches ? isDrawerOpen() : root.getAttribute(SIDEBAR_ATTRIBUTE) === SIDEBAR_EXPANDED;
    navToggle.setAttribute("aria-expanded", String(isOpen));
  }

  function setDrawer(isOpen) {
    if (isOpen === isDrawerOpen()) {
      return;
    }
    root.toggleAttribute(DRAWER_ATTRIBUTE, isOpen);
    // 抽屉开着时，后面的内容不能点，也不能用 Tab 走进去
    document.querySelectorAll(BEHIND_DRAWER_SELECTOR).forEach(function (element) {
      element.inert = isOpen;
    });
    markNavToggle();
    if (isOpen) {
      sidebar.querySelector("a[href]").focus({ preventScroll: true });
    } else if (drawerMedia.matches) {
      navToggle.focus({ preventScroll: true });
    }
  }

  function initSidebar() {
    if (!navToggle || !sidebar) {
      return;
    }
    navToggle.addEventListener("click", function () {
      if (drawerMedia.matches) {
        setDrawer(true);
        return;
      }
      const isExpanded = root.getAttribute(SIDEBAR_ATTRIBUTE) === SIDEBAR_EXPANDED;
      const next = isExpanded ? SIDEBAR_COLLAPSED : SIDEBAR_EXPANDED;
      root.setAttribute(SIDEBAR_ATTRIBUTE, next);
      remember(window.localStorage, SIDEBAR_KEY, next);
      markNavToggle();
    });
    document.querySelectorAll("[data-drawer-close]").forEach(function (element) {
      element.addEventListener("click", function () {
        setDrawer(false);
      });
    });
    drawerMedia.addEventListener("change", function () {
      setDrawer(false);
      markNavToggle();
    });
    // 没有手动开合过时，跟着窗口宽度走
    window.matchMedia(COMPACT_SHELL_QUERY).addEventListener("change", function (event) {
      if (read(window.localStorage, SIDEBAR_KEY) === null) {
        root.setAttribute(SIDEBAR_ATTRIBUTE, event.matches ? SIDEBAR_COLLAPSED : SIDEBAR_EXPANDED);
        markNavToggle();
      }
    });
    window.addEventListener("pageshow", function (event) {
      if (event.persisted) {
        setDrawer(false);
      }
    });
    markNavToggle();
  }

  // ---------------------------------------------------------------- 导航的反馈

  function clearNavPending() {
    document.querySelectorAll("[" + NAV_PENDING_ATTRIBUTE + "]").forEach(function (item) {
      item.removeAttribute(NAV_PENDING_ATTRIBUTE);
    });
  }

  // 点了导航就把高亮移过去，不等新页面。aria-current 不动：当前页还没换
  function initNavPending() {
    document.addEventListener("click", function (event) {
      const item = event.target.closest(NAV_ITEM_SELECTOR);
      // 上一次没走成（比如在离开确认里选了留下），再点别处时还原
      clearNavPending();
      if (item && isPlainClick(event)) {
        afterDispatch(event, function () {
          item.setAttribute(NAV_PENDING_ATTRIBUTE, "");
        });
      }
    });
    window.addEventListener("pageshow", clearNavPending);
  }

  function navCounts(region) {
    return new Map(Array.from(region.querySelectorAll(NAV_COUNT_SELECTOR)).map(function (count) {
      return [count.closest("a").getAttribute("href"), count.textContent];
    }));
  }

  // js/live.js 会改写数字，也会把整块导航换成新的：比对前后，只让真的变了的弹一下
  function initCountBump() {
    const region = document.querySelector(NAV_REGION_SELECTOR);
    if (!region) {
      return;
    }
    let known = navCounts(region);
    new MutationObserver(function () {
      const before = known;
      known = navCounts(region);
      region.querySelectorAll(NAV_COUNT_SELECTOR).forEach(function (count) {
        const isChanged = before.get(count.closest("a").getAttribute("href")) !== count.textContent;
        if (isChanged) {
          count.classList.remove(BUMPED_CLASS);
          // 读一次布局，去掉再加上同一个类才会从头播
          count.getBoundingClientRect();
          count.classList.add(BUMPED_CLASS);
        }
      });
    }).observe(region, { childList: true, characterData: true, subtree: true });
    region.addEventListener("animationend", function (event) {
      event.target.classList.remove(BUMPED_CLASS);
    });
  }

  // ---------------------------------------------------------------- 快速设置

  const quickSettings = document.getElementById("quick-settings");
  const quickTriggers = Array.from(document.querySelectorAll("[data-quick-settings]"));
  let quickOpener = null;

  function setQuickSettings(isOpen) {
    quickSettings.hidden = !isOpen;
    quickTriggers.forEach(function (trigger) {
      trigger.setAttribute("aria-expanded", String(isOpen));
    });
    if (isOpen) {
      quickSettings.querySelector("[data-quick-settings-close]").focus({ preventScroll: true });
    } else if (quickOpener) {
      quickOpener.focus({ preventScroll: true });
    }
  }

  function initQuickSettings() {
    if (!quickSettings) {
      return;
    }
    quickTriggers.forEach(function (trigger) {
      trigger.setAttribute("role", "button");
      trigger.setAttribute("aria-controls", quickSettings.id);
      trigger.setAttribute("aria-expanded", "false");
      trigger.addEventListener("click", function (event) {
        // 按着 ⌘ / Ctrl 点是想在新标签页打开设置页
        if (event.metaKey || event.ctrlKey || event.shiftKey) {
          return;
        }
        event.preventDefault();
        const menu = trigger.closest(MENU_SELECTOR);
        if (menu) {
          menu.open = false;
        }
        // 从菜单里打开的，关掉后焦点回到菜单按钮：菜单项那时已经收起来了
        quickOpener = menu ? menu.querySelector("summary") : trigger;
        setQuickSettings(quickSettings.hidden);
      });
      trigger.addEventListener("keydown", function (event) {
        if (event.key === " ") {
          event.preventDefault();
          trigger.click();
        }
      });
    });
    quickSettings.querySelector("[data-quick-settings-close]").addEventListener("click", function () {
      setQuickSettings(false);
    });
  }

  // ---------------------------------------------------------------- 弹出菜单

  function openMenus() {
    return Array.from(document.querySelectorAll(MENU_SELECTOR + "[open]"));
  }

  function closeMenus() {
    const menus = openMenus();
    menus.forEach(function (menu) {
      const hadFocus = menu.contains(document.activeElement);
      menu.open = false;
      if (hadFocus) {
        menu.querySelector("summary").focus();
      }
    });
    return menus.length > 0;
  }

  // Esc 一次只收起最上面的一层；收了什么就 preventDefault，别的脚本据此不再处理
  function closeTopLayer() {
    if (closeMenus()) {
      return true;
    }
    if (quickSettings && !quickSettings.hidden) {
      setQuickSettings(false);
      return true;
    }
    if (isDrawerOpen()) {
      setDrawer(false);
      return true;
    }
    return false;
  }

  function initLayers() {
    document.addEventListener("click", function (event) {
      // 点了菜单外面、或选了菜单里的一项，菜单就收起
      const isChosen = Boolean(event.target.closest(".menu-item"));
      openMenus().forEach(function (menu) {
        if (isChosen || !menu.contains(event.target)) {
          menu.open = false;
        }
      });
    });
    document.addEventListener("keydown", function (event) {
      // 模态框开着时 Esc 归它；输入法组字时 Esc 是取消组字
      const isPlainEscape = event.key === "Escape" && !event.isComposing && !event.defaultPrevented;
      if (isPlainEscape && !document.querySelector("dialog[open]") && closeTopLayer()) {
        event.preventDefault();
      }
    });
  }

  // ---------------------------------------------------------------- 滚动
  // 内容在白色卡片里滚动，不是整页滚动：浏览器不会替它记位置，按空格、翻页键时也不知道该滚谁

  function scrollers() {
    return Array.from(document.querySelectorAll(SCROLLER_SELECTOR));
  }

  function savedScrolls() {
    const saved = JSON.parse(read(window.sessionStorage, SCROLL_KEY) || "[]");
    return Array.isArray(saved) ? saved : [];
  }

  function pageAddress() {
    return window.location.pathname + window.location.search;
  }

  function initScroll() {
    const navigation = window.performance.getEntriesByType("navigation")[0];
    const entry = savedScrolls().find(function (saved) {
      return saved.address === pageAddress();
    });
    if (entry && navigation && RESTORED_NAVIGATIONS.indexOf(navigation.type) !== -1) {
      scrollers().forEach(function (scroller, index) {
        scroller.scrollTop = entry.tops[index] || 0;
      });
    }
    window.addEventListener("pagehide", function () {
      const address = pageAddress();
      const tops = scrollers().map(function (scroller) {
        return scroller.scrollTop;
      });
      const others = savedScrolls().filter(function (saved) {
        return saved.address !== address;
      });
      const entries = others.concat({ address: address, tops: tops }).slice(-SCROLL_ENTRY_LIMIT);
      remember(window.sessionStorage, SCROLL_KEY, JSON.stringify(entries));
    });
    document.addEventListener("keydown", function (event) {
      const main = document.getElementById("main");
      if (main && document.activeElement === document.body && PAGE_SCROLL_KEYS.indexOf(event.key) !== -1) {
        // 焦点移进内容区后，浏览器自己会按这个键滚动它
        main.focus({ preventScroll: true });
      }
    });
  }

  // ---------------------------------------------------------------- 顶部进度条

  // 离开当前页面时显示顶部进度条，进度按 NProgress 的规则缓慢爬升
  function initTopProgress() {
    const bar = document.querySelector(".top-progress-bar");
    if (!bar) {
      return;
    }
    let progress = 0;
    let timer = null;

    function render() {
      bar.style.transform = "translateX(" + (progress - 1) * 100 + "%)";
    }

    function trickle() {
      let amount = 0.005;
      if (progress < 0.2) {
        amount = 0.1;
      } else if (progress < 0.5) {
        amount = 0.04;
      } else if (progress < 0.8) {
        amount = 0.02;
      }
      progress = Math.min(progress + amount * (0.5 + Math.random()), PROGRESS_MAX);
      render();
    }

    function start() {
      if (timer !== null) {
        return;
      }
      progress = PROGRESS_START;
      bar.style.opacity = "1";
      render();
      timer = window.setInterval(trickle, TRICKLE_MILLIS);
    }

    function reset() {
      window.clearInterval(timer);
      timer = null;
      progress = 0;
      bar.style.opacity = "0";
      render();
    }

    document.addEventListener("click", function (event) {
      const link = event.target.closest("a[href]");
      const isPageLink = link && !link.target && !link.hasAttribute("download") && link.origin === window.location.origin;
      // 跳到本页锚点、或被页面脚本接管的链接不会离开页面，进度条也就不该走
      const isAnchor = isPageLink && link.hash && link.pathname + link.search === window.location.pathname + window.location.search;
      if (isPageLink && isPlainClick(event) && !isAnchor) {
        afterDispatch(event, start);
      }
    });
    document.addEventListener("submit", function (event) {
      afterDispatch(event, function () {
        if (isLeavingSubmit(event)) {
          start();
        }
      });
    });
    // 页面脚本自己发请求时（js/live.js）也用这根进度条
    document.addEventListener(BUSY_EVENT, function (event) {
      if (event.detail) {
        start();
      } else {
        reset();
      }
    });
    // 从浏览器的前进 / 后退缓存恢复页面时，把上次留下的进度条清掉
    window.addEventListener("pageshow", reset);
  }

  // 等其他监听函数都跑完再看事件有没有被接管
  function afterDispatch(event, action) {
    window.setTimeout(function () {
      if (!event.defaultPrevented) {
        action();
      }
    }, 0);
  }

  function submitTarget(event) {
    return (event.submitter && event.submitter.getAttribute("formtarget")) || event.target.target;
  }

  // 新标签页打开与下载文件都不会离开当前页面
  function isLeavingSubmit(event) {
    return !submitTarget(event) && !event.target.hasAttribute("data-download");
  }

  // ---------------------------------------------------------------- 表单与搜索

  function initAutoSubmit() {
    document.addEventListener("change", function (event) {
      if (event.target.matches("[data-autosubmit]")) {
        event.target.form.requestSubmit();
      }
    });
    document.querySelectorAll("[data-js-hidden]").forEach(function (element) {
      element.hidden = true;
    });
  }

  // ⌘K / Ctrl+K 聚焦顶栏的搜索框
  function initSearchShortcut() {
    const input = document.getElementById("global-search");
    if (!input) {
      return;
    }
    document.addEventListener("keydown", function (event) {
      const isShortcut = (event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k";
      if (isShortcut) {
        event.preventDefault();
        input.focus();
        input.select();
      }
    });
  }

  initAppearance();
  initSidebar();
  initNavPending();
  initCountBump();
  initQuickSettings();
  initLayers();
  initScroll();
  initSearchShortcut();
  initTopProgress();
  initAutoSubmit();
})();
