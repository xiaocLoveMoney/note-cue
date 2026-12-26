// js/live.js 与 js/day-strip.js 的行为用例：node cases.cjs <脚本目录> <用例名>。由 tests/test_live_behavior.py 逐条执行。
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { openPage, drain, FakeEvent } = require("./dom.cjs");

// 日概要条的脚本与它在同一个目录；页面上没有概要条时它什么都不做
const SOURCE = ["live.js", "day-strip.js"].map((name) => fs.readFileSync(path.join(process.argv[2], name), "utf8")).join("\n");
const LIST_PATH = "/inbox";
const IGNORE = "[data-verdict='irrelevant']";
const CONFIRM = "[data-verdict='relevant']";
const STAR = "[name='is_starred']";
const EXIT_MILLIS = 150;
const MOTION_MILLIS = 250;
const UNDO_MILLIS = 8000;
const STEP_MILLIS = 1000;

function rowHtml(id, isRead, isStarred, vanish = "relevant irrelevant snooze unstar") {
  return `<article data-item="${id}" data-vanish="${vanish}"${isRead ? "" : " data-unread"}>
    <input type="checkbox" name="item_ids" value="${id}" form="bulk" data-bulk-check>
    <a data-row-link href="/inbox?item=${id}">第 ${id} 条</a>
    <form action="/items/${id}/star" data-live-form="state" data-item-id="${id}" data-item-title="第 ${id} 条">
      <button name="is_starred" value="${isStarred ? "false" : "true"}">星标</button></form>
    <form action="/items/${id}/feedback" data-live-form="item" data-item-id="${id}" data-item-title="第 ${id} 条">
      <button data-verdict="irrelevant">忽略</button><button data-verdict="relevant">确认</button></form>
    <span data-confirmed-mark hidden>已确认</span>
  </article>`;
}

// 按时间分的一组：名字与里面的事务
function sectionHtml([bucket, ids]) {
  const rows = ids.map((id) => rowHtml(id, false, false, "irrelevant snooze")).join("");
  return `<section class="mail-section" data-bucket="${bucket}"><h2><span data-section-count>${ids.length}</span></h2>${rows}</section>`;
}

// 「今天」页的日概要条：几个数与两天里的事务都由服务端给
function stripHtml({ counts, upcoming, tomorrow }) {
  const total = (name) => `<li class="day-count"><span data-day-count="${name}">${counts[name]}</span></li>`;
  return `<div data-day-strip><div data-day-scroller><div data-live="days">
      <ul>${Object.keys(counts).map(total).join("")}</ul>
      ${upcoming.map((id) => `<a data-day-item="${id}" href="/items/${id}">第 ${id} 条</a>`).join("")}
      <section class="day-tomorrow"><p data-day-some><span data-day-total>${tomorrow.length}</span><span data-day-first>${tomorrow[0][1]}</span></p>
        <p data-day-none hidden>暂无安排</p>
        ${tomorrow.map(([id, clock]) => `<p data-day-item="${id}"><a href="/items/${id}"><span data-day-clock>${clock}</span></a></p>`).join("")}
      </section></div></div>
    <a data-day-next href="#day-tomorrow">明天</a></div>`;
}

// 一整页；unread 是侧栏的未读数，read 是已读的几条，open 是右栏打开的那条
function pageHtml({ ids, unread, read = [], open = "", notice = "", isStarred = false, sections = [], strip = null }) {
  const list = sections.length ? sections.map(sectionHtml).join("") : ids.length ? ids.map((id) => rowHtml(id, read.includes(id), isStarred)).join("") : '<p class="empty-state"><svg class="icon is-playing"></svg>空</p>';
  return `<nav data-live="nav"><span data-inbox-count>${unread}</span></nav>
    <div data-live="bulk"><form id="bulk" action="/items/bulk" data-live-form="bulk" data-bulk-form>
      <button name="action" value="irrelevant">忽略</button><button name="action" value="read">已读</button></form></div>
    <div data-live="notice">${notice}</div>
    ${strip ? stripHtml(strip) : ""}
    <div data-live="list">${list}</div>
    <aside data-live="pane" data-pane${open ? ` data-item="${open}"` : ""}></aside>
    <div data-snackbar hidden><span data-snackbar-text></span>
      <button type="button" data-snackbar-undo hidden>撤销</button><button type="button" data-snackbar-close>关闭</button></div>`;
}

function open(state) {
  const page = openPage(SOURCE, pageHtml(state), LIST_PATH);
  const find = (selector) => page.document.querySelector(selector);
  const row = (id) => find(`[data-live='list'] [data-item='${id}']`);
  return Object.assign(page, {
    find,
    row,
    act: (id, selector) => row(id).querySelector(selector).click(),
    pick: (ids) => ids.forEach((id) => { row(id).querySelector("[data-bulk-check]").checked = true; }),
    bulkButton: () => find("[data-bulk-form] [value='irrelevant']"),
    unread: () => find("[data-inbox-count]").textContent,
    shown: () => page.document.querySelectorAll("[data-live='list'] [data-item]:not([hidden])").map((item) => item.getAttribute("data-item")),
    sentTo: (path) => page.sent.filter((request) => request.path === path).length,
    // 答复发往 path 的那个请求
    async answer(path, answerState, url) {
      const request = page.requests.find((other) => other.path === path);
      assert.ok(request, "没有等答复的请求：" + path);
      await request.answer(pageHtml(answerState), url);
    },
  });
}

const cases = {
  // 点星标后马上批量忽略：答复还挂着没落地，提交时工具栏整块换新
  async bulk_sends_once_when_a_held_answer_lands() {
    const page = open({ ids: ["1", "2", "3", "4"], unread: 4 });
    page.pick(["3", "4"]);
    page.act("1", STAR);
    await drain();
    await page.answer("/items/1/star", { ids: ["1", "2", "3", "4"], unread: 4 });
    const oldButton = page.bulkButton();
    oldButton.click();
    assert.notEqual(page.bulkButton(), oldButton, "这条用例要求工具栏已经换新");
    assert.ok(page.bulkButton().disabled, "换新后的按钮也要标忙");
    page.bulkButton().click();
    page.find("[data-bulk-form]").requestSubmit(page.bulkButton());
    await drain();
    await page.answer("/items/bulk", { ids: ["1", "2"], unread: 2, notice: "<p>已忽略 2 条</p>" });
    await page.advance(STEP_MILLIS);
    assert.equal(page.sentTo("/items/bulk"), 1);
    assert.match(page.find("[data-live='notice']").textContent, /已忽略 2 条/);
    assert.ok(!page.bulkButton().disabled && !page.find("[aria-busy]"), "做完要能再点");
  },

  // 前一条单条操作的答复在批量标忙之后才落地，同样会换掉工具栏
  async bulk_sends_once_when_an_earlier_answer_lands_later() {
    const page = open({ ids: ["1", "2", "3", "4"], unread: 4 });
    page.act("1", IGNORE);
    page.pick(["3", "4"]);
    page.bulkButton().click();
    await page.advance(MOTION_MILLIS);
    const oldButton = page.bulkButton();
    await page.answer("/items/1/feedback", { ids: ["2", "3", "4"], unread: 3 });
    assert.notEqual(page.bulkButton(), oldButton, "这条用例要求工具栏已经换新");
    assert.ok(page.bulkButton().disabled && page.bulkButton().hasAttribute("data-busy"));
    page.find("[data-bulk-form]").requestSubmit(page.bulkButton());
    await drain();
    await page.answer("/items/bulk", { ids: ["2"], unread: 1 });
    await page.advance(STEP_MILLIS);
    assert.equal(page.sentTo("/items/bulk"), 1);
    page.pick(["2"]);
    page.bulkButton().click();
    await drain();
    assert.equal(page.sentTo("/items/bulk"), 2, "上一次做完后可以接着批量处理");
  },

  // 挂着的旧答复要在打开事务之前落地，不能盖掉打开之后的未读数
  async held_answer_never_overrides_newer_count() {
    const page = open({ ids: ["1", "2"], unread: 2 });
    page.act("1", STAR);
    await drain();
    await page.answer("/items/1/star", { ids: ["1", "2"], unread: 2 });
    page.row("2").querySelector("[data-row-link]").click();
    await drain();
    await page.answer(LIST_PATH, { ids: ["1", "2"], unread: 1, open: "2" });
    assert.equal(page.unread(), "1");
    await page.advance(STEP_MILLIS);
    assert.equal(page.unread(), "1");
    assert.ok(!page.row("2").hasAttribute("data-unread"));
  },

  // 操作的答复在打开事务之后才到：未读数重新取，不用答复里的
  async late_answer_never_overrides_newer_count() {
    const page = open({ ids: ["1", "2"], unread: 2 });
    page.act("1", STAR);
    await drain();
    page.row("2").querySelector("[data-row-link]").click();
    await drain();
    await page.answer(LIST_PATH, { ids: ["1", "2"], unread: 1, open: "2" });
    await page.answer("/items/1/star", { ids: ["1", "2"], unread: 2 });
    await page.advance(STEP_MILLIS);
    assert.equal(page.unread(), "1");
    await page.answer(LIST_PATH, { ids: ["1", "2"], unread: 1, read: ["2"], open: "2" });
    await page.advance(STEP_MILLIS);
    assert.equal(page.unread(), "1");
    assert.ok(!page.row("2").hasAttribute("data-unread"));
  },

  // 连着处理几条：前一条的答复里后面几条还在，不能让它们闪回来
  async unanswered_rows_stay_hidden() {
    const page = open({ ids: ["1", "2", "3", "4"], unread: 4 });
    ["1", "2", "3"].forEach((id) => page.act(id, IGNORE));
    assert.equal(page.unread(), "1");
    await drain();
    await page.answer("/items/1/feedback", { ids: ["2", "3", "4"], unread: 3 });
    await page.advance(MOTION_MILLIS);
    assert.deepEqual(page.shown(), ["4"]);
    assert.equal(page.unread(), "1");
    page.find("[data-snackbar-undo]").click();
    assert.deepEqual(page.shown(), ["3", "4"]);
    assert.equal(page.unread(), "2");
  },

  // 自动打开的下一条还没到就撤销：服务器已经把它记为已读
  async interrupted_open_still_marks_read() {
    const page = open({ ids: ["1", "2"], unread: 2 });
    page.row("1").querySelector("[data-row-link]").click();
    await drain();
    await page.answer(LIST_PATH, { ids: ["1", "2"], unread: 1, open: "1" });
    page.act("1", IGNORE);
    await drain();
    const interrupted = page.requests[0];
    page.find("[data-snackbar-undo]").click();
    await drain();
    await interrupted.answer("", "/inbox?item=2");
    assert.ok(!page.row("2").hasAttribute("data-unread"));
  },

  // 收起提示条的动画期间，「撤销」已经无效，快捷键不能点中它
  async undo_is_gone_while_the_snackbar_leaves() {
    const page = open({ ids: ["1", "2"], unread: 2 });
    page.act("1", IGNORE);
    page.find("[data-snackbar-close]").click();
    assert.ok(!page.find("[data-snackbar]").hidden && page.find("[data-snackbar-undo]").hidden);
    await page.advance(EXIT_MILLIS);
    assert.ok(page.find("[data-snackbar]").hidden);
  },

  // 停在提示条上时倒计时暂停，移开后走完剩下的时间才提交
  async undo_countdown_pauses_while_held() {
    const page = open({ ids: ["1", "2"], unread: 2 });
    const snackbar = page.find("[data-snackbar]");
    page.act("1", IGNORE);
    await page.advance(UNDO_MILLIS - STEP_MILLIS);
    page.document.hovered = snackbar;
    snackbar.dispatchEvent(new FakeEvent("mouseenter"));
    assert.equal(snackbar.getAttribute("data-countdown"), "paused");
    await page.advance(UNDO_MILLIS * 2);
    assert.equal(page.sent.length, 0);
    page.document.hovered = null;
    snackbar.dispatchEvent(new FakeEvent("mouseleave"));
    assert.equal(snackbar.getAttribute("data-countdown"), "running");
    await page.advance(STEP_MILLIS - 1);
    assert.equal(page.sent.length, 0);
    await page.advance(1);
    assert.equal(page.sentTo("/items/1/feedback"), 1);
  },

  // 取消星标的行收起来，焦点要移到下一行，不能留在看不见的行里
  async focus_leaves_the_unstarred_row() {
    const page = open({ ids: ["1", "2", "3"], unread: 3, isStarred: true });
    const star = page.row("2").querySelector(STAR);
    star.focus();
    star.click();
    assert.deepEqual(page.shown(), ["1", "3"]);
    assert.equal(page.document.activeElement, page.row("3").querySelector("[data-row-link]"));
  },

  // 分组标题里的条数跟着收起来的行减，撤销时加回来
  async section_count_follows_hidden_rows() {
    const page = open({ ids: [], unread: 3, sections: [["today", ["1", "2"]], ["tomorrow", ["3"]]] });
    const counts = () => page.document.querySelectorAll("[data-section-count]").map((count) => count.textContent);
    page.act("1", IGNORE);
    assert.deepEqual(counts(), ["1", "1"]);
    page.find("[data-snackbar-undo]").click();
    assert.deepEqual(counts(), ["2", "1"]);
  },

  // 收起、撤销、确认时，概要条在提交之前就跟着列表走；提交后换成服务端给的，滚动位置不动
  async day_strip_follows_the_list() {
    const strip = { counts: { overdue: 0, today: 2, confirmed: 0 }, upcoming: ["1", "2"], tomorrow: [["3", "09:00"], ["4", "14:00"]] };
    const sections = [["today", ["1", "2"]], ["tomorrow", ["3", "4"]]];
    const page = open({ ids: [], unread: 4, sections, strip });
    const count = (name) => page.find(`[data-day-count='${name}']`).textContent;
    const isShown = (id) => !page.find(`[data-day-item='${id}']`).hidden;
    const undo = () => page.find("[data-snackbar-undo]").click();
    const scroller = page.find("[data-day-scroller]");
    scroller.scrollLeft = 300;

    page.act("1", IGNORE);
    assert.deepEqual([count("today"), isShown("1"), isShown("2")], ["1", false, true]);
    undo();
    assert.deepEqual([count("today"), isShown("1")], ["2", true]);
    page.act("2", CONFIRM);
    assert.deepEqual([count("today"), count("confirmed"), isShown("2")], ["2", "1", true]);
    undo();
    assert.equal(count("confirmed"), "0");

    page.act("3", IGNORE);
    assert.deepEqual([page.find("[data-day-total]").textContent, page.find("[data-day-first]").textContent], ["1", "14:00"]);
    page.act("4", IGNORE);
    assert.ok(page.find("[data-day-some]").hidden && !page.find("[data-day-none]").hidden);

    // 第 3 条的答复先到，第 4 条还没提交：换上的内容里它还在，仍要藏着
    await drain();
    await page.answer("/items/3/feedback", { ids: [], unread: 3, sections: [["today", ["1", "2"]], ["tomorrow", ["4"]]], strip: { ...strip, tomorrow: [["4", "14:00"]] } });
    await page.advance(MOTION_MILLIS);
    assert.ok(!page.find("[data-day-item='3']") && !isShown("4") && page.find("[data-day-some]").hidden);
    undo();
    assert.deepEqual([isShown("4"), page.find("[data-day-total]").textContent], [true, "1"]);
    assert.ok(page.find("[data-day-scroller]") === scroller && scroller.scrollLeft === 300);
  },

  // 右侧分屏时点概要条里的一件事，等于点列表里的那一行；点箭头只滚动，不算离开页面，还能撤销
  async day_strip_links_stay_on_the_page() {
    const strip = { counts: { today: 2 }, upcoming: ["1", "2"], tomorrow: [["3", "09:00"]] };
    const page = open({ ids: [], unread: 3, sections: [["today", ["1", "2"]], ["tomorrow", ["3"]]], strip });
    const scrolled = [];
    page.find(".day-tomorrow").setAttribute("id", "day-tomorrow");
    page.find(".day-tomorrow").scrollIntoView = () => scrolled.push("tomorrow");
    page.act("1", IGNORE);
    page.find("[data-day-next]").click();
    await drain();
    assert.deepEqual(scrolled, ["tomorrow"]);
    assert.equal(page.sent.length, 0);
    page.find("[data-snackbar-undo]").click();
    page.find("[data-day-item='3'] a").click();
    await drain();
    assert.deepEqual(page.sent.map((request) => request.path), [LIST_PATH]);
    assert.equal(page.document.location.search, "?item=3");
  },

  // 空列表换成空列表时图标不再动；刚变空时动一次

  async empty_icon_plays_only_when_the_list_becomes_empty() {
    const page = open({ ids: ["1"], unread: 1 });
    const refresh = async () => {
      page.act(page.shown()[0], IGNORE);
      page.find("[data-snackbar-close]").click();
      await drain();
      await page.answer("/items/1/feedback", { ids: [], unread: 0 });
      await page.advance(STEP_MILLIS);
    };
    await refresh();
    assert.ok(page.find(".empty-state .is-playing"));
    page.document.dispatchEvent(new FakeEvent("note-cue:changed", { detail: "已保存" }));
    await drain();
    await page.answer(LIST_PATH, { ids: [], unread: 0 });
    await page.advance(STEP_MILLIS);
    assert.ok(page.find(".empty-state .icon") && !page.find(".empty-state .is-playing"));
  },
};

cases[process.argv[3]]().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
