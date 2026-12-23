// 动效的唯一入口：只有这里能用 GSAP，其余脚本调 window.noteCueMotion，并先判断它存在。约定见 docs/design/motion/CONTRACT.md。
// 只动 transform 与 opacity。每段动画都能被打断：打断时直接落到终态，内联样式清干净，该调的回调恰好调一次。
// 没有 GSAP、用户要求减少动效、或页面在后台时，各入口都同步完成，不留样式。
// 同一个元素上不要另写带动画或过渡的 transform / opacity 样式：CSS 动画会盖过这里写的内联样式。
(function () {
  "use strict";

  const gsap = window.gsap;
  const Flip = window.Flip;
  const REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";
  // 写在 <html> 上：enter / leave 能播。样式里的兜底动画写在 html:not([data-motion]) 之下，免得两边同时动
  const MOTION_ATTRIBUTE = "data-motion";
  const ITEM_ATTRIBUTE = "data-item";
  // 跟着事务一起补位的其他元素，如分组标题，值是 scope 内唯一的键。空值不算：js/snooze.js 用空的 data-flip 表示菜单朝上开
  const FLIP_ATTRIBUTE = "data-flip";
  const MEMBER_SELECTOR = "[" + ITEM_ATTRIBUTE + "], [" + FLIP_ATTRIBUTE + "]:not([" + FLIP_ATTRIBUTE + "=''])";
  // Flip 按这个属性认出「换了节点但还是同一条」
  const FLIP_ID_ATTRIBUTE = "data-flip-id";
  const PLAYING_CLASS = "is-playing";
  const LOOP_CLASS = "icon-loop";
  const EASE_ENTER = "power3.out";
  const EASE_LEAVE = "power2.in";
  const EASE_MOVE = "power2.inOut";
  const FROM_BOTTOM = "bottom";
  // 浮层从哪里来，也回到哪里去
  const OFFSETS = { bottom: { y: 8 }, right: { x: 8 } };
  // 处理掉的行向右滑出的距离，撤销时从这里滑回来
  const ROW_SHIFT = 24;
  const CLEARED_PROPS = "transform,opacity";
  const MILLIS_PER_SECOND = 1000;
  // 浏览器迟迟不刷新画面时，超过应有的时长这么久就直接收尾
  const FINISH_GRACE_MILLIS = 500;
  // 离开的行脱离布局、留在原处时要写的内联样式，结束后逐个去掉
  const PINNED_PROPS = ["display", "position", "top", "left", "width", "height", "margin", "pointer-events"];

  const reducedMotion = window.matchMedia(REDUCED_MOTION_QUERY);
  // 放在其余初始化之前，首屏还没画出来就写好
  markMotion();
  const rootStyle = window.getComputedStyle(document.documentElement);
  const DURATION_FAST = readSeconds("--duration-fast");
  const DURATION_BASE = readSeconds("--duration-base");
  // 图标动画单次的上限
  const DURATION_REVEAL = readSeconds("--duration-reveal");

  // 进行中的动画。每条记着涉及的元素，与「立刻落到终态」的 finish
  const running = new Set();
  // 正在播的图标，值是兜底定时器的编号；同一个图标重播后编号会换，上一次的收尾就不作数
  const playingIcons = new Map();

  if (gsap && Flip) {
    gsap.registerPlugin(Flip);
  }

  function markMotion() {
    document.documentElement.toggleAttribute(MOTION_ATTRIBUTE, Boolean(gsap) && !reducedMotion.matches);
  }

  // 时长 token 换成 GSAP 用的秒；token 写成 150ms 或 0.15s 都认
  function readSeconds(token) {
    const text = rootStyle.getPropertyValue(token).trim();
    const value = Number.parseFloat(text) || 0;
    return text.endsWith("ms") ? value / MILLIS_PER_SECOND : value;
  }

  // 页面在后台时浏览器不刷新画面，动画停着，收尾也会跟着停：直接落终态
  function isStill() {
    return !gsap || reducedMotion.matches || document.hidden;
  }

  function isShown(element) {
    return element.getClientRects().length > 0;
  }

  // ---------------------------------------------------------------- 打断与收尾

  function clearStyles(elements) {
    // 目标为空时 GSAP 会在控制台报警告
    if (elements.length === 0) {
      return;
    }
    gsap.set(elements, { clearProps: CLEARED_PROPS });
    elements.forEach(dropEmptyStyle);
  }

  // 要用 getAttribute 判断：Chrome 等到有人读才把样式写回属性，没写回之前 removeAttribute 不起作用，随后又冒出空的 style=""
  function dropEmptyStyle(element) {
    if (element.getAttribute("style") === "") {
      element.removeAttribute("style");
    }
  }

  // 登记一段动画。播完或被打断都走 finish，只有第一次有效；onFinish 在清样式之前调，免得退场的元素闪回来
  function track(elements, animation, onFinish) {
    const record = {
      elements: elements,
      finish: function () {
        if (!running.delete(record)) {
          return;
        }
        animation.progress(1);
        animation.kill();
        try {
          onFinish();
        } finally {
          clearStyles(elements);
        }
      },
    };
    running.add(record);
    animation.eventCallback("onComplete", record.finish);
    // 窗口被挡住时浏览器可能不刷新画面、又不算在后台，动画停着，onComplete 等不到
    window.setTimeout(record.finish, animation.totalDuration() * MILLIS_PER_SECOND + FINISH_GRACE_MILLIS);
  }

  function finishWhere(isWanted) {
    Array.from(running).forEach(function (record) {
      if (isWanted(record)) {
        record.finish();
      }
    });
  }

  function settleElement(element) {
    finishWhere(function (record) {
      return record.elements.indexOf(element) !== -1;
    });
  }

  function settleMotion(scope) {
    finishWhere(function (record) {
      return !scope || record.elements.some(function (element) {
        return scope.contains(element);
      });
    });
  }

  /**
   * 把进行中的动画推到终态，清掉内联样式，挂起的 done 立刻执行；正在播的图标也停下。替换一块内容之前先调它。
   * @param {Element=} scope 只处理它自己与里面的；缺省整页。
   * @returns {void}
   */
  function settle(scope) {
    settleMotion(scope);
    Array.from(playingIcons.keys()).forEach(function (svg) {
      if (!scope || scope.contains(svg)) {
        stopIcon(svg);
      }
    });
  }

  // ---------------------------------------------------------------- 列表：补位、移走、回来

  // 离开视口超过一屏的行，移动了也看不见，不必做动画
  function isNearViewport(rect) {
    const height = window.innerHeight;
    return rect.bottom > -height && rect.top < 2 * height;
  }

  // 键前面带上属性名：事务编号与 data-flip 的键各算各的，写成一样也不会认错
  function memberName(element) {
    const attribute = element.hasAttribute(ITEM_ATTRIBUTE) ? ITEM_ATTRIBUTE : FLIP_ATTRIBUTE;
    return attribute + ":" + element.getAttribute(attribute);
  }

  // scope 里每个成员此刻的样子。同一条可能出现几次（列表与窗格），键里带上是第几次；没有显示的 rect 为 null
  function snapshot(scope) {
    const counts = new Map();
    return Array.from(scope.querySelectorAll(MEMBER_SELECTOR)).map(function (element) {
      const name = memberName(element);
      const order = counts.get(name) || 0;
      counts.set(name, order + 1);
      return { element: element, key: name + ":" + order, rect: isShown(element) ? element.getBoundingClientRect() : null };
    });
  }

  function isVisibleEntry(entry) {
    return entry.rect !== null && isNearViewport(entry.rect);
  }

  function elementsOf(entries) {
    return entries.map(function (entry) {
      return entry.element;
    });
  }

  // Flip 只在取状态与建动画时读这个属性，用完就去掉
  function withFlipIds(entries, action) {
    entries.forEach(function (entry) {
      entry.element.setAttribute(FLIP_ID_ATTRIBUTE, entry.key);
    });
    try {
      return action(elementsOf(entries));
    } finally {
      entries.forEach(function (entry) {
        entry.element.removeAttribute(FLIP_ID_ATTRIBUTE);
      });
    }
  }

  // 让已经隐藏的行脱离布局、显示在原来的位置上。Flip 的 absoluteOnLeave 用不了：它写的 display 没有 !important，
  // 盖不过 css/shell.css 的 [hidden] 规则
  function pin(entry) {
    const element = entry.element;
    const style = element.style;
    style.setProperty("display", entry.display, "important");
    style.position = "absolute";
    style.margin = "0";
    style.top = "0";
    style.left = "0";
    style.width = entry.rect.width + "px";
    style.height = entry.rect.height + "px";
    style.pointerEvents = "none";
    const origin = element.getBoundingClientRect();
    style.top = entry.rect.top - origin.top + "px";
    style.left = entry.rect.left - origin.left + "px";
  }

  function unpin(element) {
    PINNED_PROPS.forEach(function (name) {
      element.style.removeProperty(name);
    });
    dropEmptyStyle(element);
  }

  // 刚才还看得见、现在藏起来了的行，钉在原处；外层也藏起来了的显示不出来，不管它。返回钉住的元素
  function pinLeaving(before, shownKeys) {
    return elementsOf(before.filter(function (entry) {
      if (!isVisibleEntry(entry) || shownKeys.has(entry.key) || !entry.element.isConnected) {
        return false;
      }
      pin(entry);
      if (isShown(entry.element)) {
        return true;
      }
      unpin(entry.element);
      return false;
    }));
  }

  function keysOf(entries) {
    return new Set(entries.map(function (entry) {
      return entry.key;
    }));
  }

  /**
   * 列表变动：留下的行滑到新位置，藏起来的右滑淡出，原来藏着的滑回来，新出现的淡入。
   * 带 data-flip="键" 的元素（如分组标题）同样处理；它不要套着事务行，否则行会跟着动两遍。
   * @param {Element} scope 列表所在的一块，按里面的 data-item 与 data-flip 认出同一个元素。
   * @param {function(): void} mutate 真正的改动（改 hidden 或换节点），同步执行，返回前一定已经执行。
   * @param {{leave: (boolean|undefined)}=} options leave 为 false 时，藏起来的行直接消失。
   * @returns {void}
   */
  function flip(scope, mutate, options) {
    // 只收尾位移动画：行里的图标（如刚点亮的星标）接着播
    settleMotion(scope);
    if (!scope || !Flip || isStill()) {
      mutate();
      return;
    }
    const before = snapshot(scope);
    const measured = before.filter(isVisibleEntry);
    measured.forEach(function (entry) {
      entry.display = window.getComputedStyle(entry.element).display;
    });
    const state = withFlipIds(measured, function (targets) {
      return Flip.getState(targets, { simple: true });
    });
    // 量位置时 GSAP 会在元素上写 translate: none 之类；接下来不一定都参与动画，先清掉
    clearStyles(elementsOf(measured));
    mutate();

    const after = snapshot(scope);
    const knownKeys = keysOf(before);
    const oldShownKeys = keysOf(before.filter(function (entry) {
      return entry.rect !== null;
    }));
    const newShownKeys = keysOf(after.filter(function (entry) {
      return entry.rect !== null;
    }));
    const measuredKeys = keysOf(measured);
    const visible = after.filter(isVisibleEntry);
    const moving = visible.filter(function (entry) {
      return measuredKeys.has(entry.key);
    });
    const arriving = visible.filter(function (entry) {
      return !oldShownKeys.has(entry.key);
    });
    const leaving = options && options.leave === false ? [] : pinLeaving(before, newShownKeys);
    const elements = elementsOf(moving.concat(arriving)).concat(leaving);
    if (elements.length === 0) {
      return;
    }

    const timeline = gsap.timeline();
    if (moving.length > 0) {
      timeline.add(withFlipIds(moving, function (targets) {
        return Flip.from(state, {
          targets: targets, simple: true, scale: true, prune: true, duration: DURATION_BASE, ease: EASE_MOVE,
        });
      }), 0);
    }
    if (leaving.length > 0) {
      timeline.to(leaving, { x: ROW_SHIFT, opacity: 0, duration: DURATION_FAST, ease: EASE_LEAVE }, 0);
    }
    arriving.forEach(function (entry) {
      const shift = knownKeys.has(entry.key) ? ROW_SHIFT : 0;
      timeline.from(entry.element, { x: shift, opacity: 0, duration: DURATION_BASE, ease: EASE_ENTER }, 0);
    });
    track(elements, timeline, function () {
      leaving.forEach(unpin);
    });
  }

  // ---------------------------------------------------------------- 浮层进出

  function offsetOf(options) {
    return OFFSETS[(options && options.from) || FROM_BOTTOM];
  }

  /**
   * 浮层进场。先把元素显示出来再调。
   * @param {HTMLElement} element 浮层。
   * @param {{from: ("bottom"|"right"|undefined)}=} options 从哪里来，缺省自下方。
   * @returns {void}
   */
  function enter(element, options) {
    // 正在退场时又要显示：退场的 done 会把它藏起来，收尾之后按调用方刚设的来
    const isHidden = element.hidden;
    settleElement(element);
    element.hidden = isHidden;
    if (isStill()) {
      return;
    }
    const start = Object.assign({ opacity: 0, duration: DURATION_BASE, ease: EASE_ENTER }, offsetOf(options));
    track([element], gsap.from(element, start), function () {});
  }

  /**
   * 浮层退场。
   * @param {HTMLElement} element 浮层。
   * @param {function(): void} done 收尾（藏起来或移除节点），播完、被打断或不做动画时都恰好调一次。
   * @param {{from: ("bottom"|"right"|undefined)}=} options 与进场时相同，原路退回。
   * @returns {void}
   */
  function leave(element, done, options) {
    settleElement(element);
    if (isStill() || !isShown(element)) {
      done();
      return;
    }
    const end = Object.assign({ opacity: 0, duration: DURATION_FAST, ease: EASE_LEAVE }, offsetOf(options));
    track([element], gsap.to(element, end), done);
  }

  // ---------------------------------------------------------------- 图标（样式在 css/icons-motion.css，不需要 GSAP）

  function stopIcon(svg) {
    window.clearTimeout(playingIcons.get(svg));
    playingIcons.delete(svg);
    svg.classList.remove(PLAYING_CLASS);
  }

  /**
   * 图标播一次，用在操作成功时。
   * @param {SVGElement} svg icon 宏输出的图标。
   * @returns {void}
   */
  function playIcon(svg) {
    if (reducedMotion.matches || svg.classList.contains(LOOP_CLASS)) {
      return;
    }
    // 鼠标还停在按钮上时动画已经播过，只加类不会重播：先让它不显示一下，样式动画才会从头开始
    const display = svg.style.display;
    svg.style.display = "none";
    svg.getBoundingClientRect();
    svg.style.display = display;
    dropEmptyStyle(svg);
    svg.classList.add(PLAYING_CLASS);

    // 不听 animationend / animationcancel：还没出第一帧容器就藏起来时两个都没有，节点被移走时又冒泡不到 document
    const stops = svg.getAnimations({ subtree: true }).filter(function (animation) {
      return animation instanceof window.CSSAnimation;
    }).map(function (animation) {
      return animation.finished;
    });
    window.clearTimeout(playingIcons.get(svg));
    // 浏览器不刷新画面时 finished 也等不到，到点直接收
    const timer = window.setTimeout(function () {
      stopIcon(svg);
    }, DURATION_REVEAL * MILLIS_PER_SECOND + FINISH_GRACE_MILLIS);
    playingIcons.set(svg, timer);
    // 一个图标有几个部件各自在动，全部播完或取消才算停；本来就没有动画的（没显示出来）随即去掉
    Promise.allSettled(stops).then(function () {
      if (playingIcons.get(svg) === timer) {
        stopIcon(svg);
      }
    });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      settle();
    }
  });
  reducedMotion.addEventListener("change", function () {
    markMotion();
    settle();
  });

  window.noteCueMotion = {
    flip: flip,
    enter: enter,
    leave: leave,
    playIcon: playIcon,
    settle: settle,
  };
})();
