'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { StateStore } = require('../src/storage');
const { DeadlineTracker } = require('../src/collector');

const at = (s) => new Date(`${s}:00+08:00`);

function setup() {
  const store = new StateStore(path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'oa-exam-')), 's.json'));
  Object.assign(store.state.config, { collectorEnabled: true, targetUserId: '8' });
  const sent = [];
  const tracker = new DeadlineTracker({
    store, llmClient: {}, pushPrivate: async (u, m) => { sent.push(m); return { delivered: true, channel: 'ws' }; },
  });
  const add = (title, deadlineAt, remindBeforeDays) => tracker.addManual({ title, summary: '很长的复习建议', deadlineAt, remindBeforeDays });
  const english = add('英语考试', '2027-01-04T09:00:00+08:00', 14);
  const math = add('数学考试', '2027-01-06T09:00:00+08:00', 10);
  const say = (text, now, quotedText = '') =>
    tracker.handleTargetReply({ userId: '8', text, quotedText, hasQuote: Boolean(quotedText), now: at(now) });
  return { tracker, sent, english, math, say, tick: (t) => tracker.tick(at(t).getTime()) };
}

test('exam reminder is short, once a day, and combined', async () => {
  const { sent, tick } = setup();
  for (const t of ['2026-12-22T07:59', '2026-12-22T08:00', '2026-12-22T20:00']) await tick(t);
  assert.deepEqual(sent, ['【考试提醒】\n英语考试：1月4日 周一（还剩 13 天）']);
  await tick('2026-12-27T08:00');
  assert.equal(sent[1], '【考试提醒】\n英语考试：1月4日 周一（还剩 8 天）\n数学考试：1月6日 周三（还剩 10 天）');
  await tick('2027-01-04T08:00');
  assert.match(sent[2], /英语考试：1月4日 周一（今天）/);
  await tick('2027-01-05T08:00');
  assert.equal(sent[3], '【考试提醒】\n数学考试：1月6日 周三（明天）');
});

test('ack keeps the exam coming tomorrow; explicit stop ends only that exam', async () => {
  const { sent, english, math, say, tick } = setup();
  await tick('2026-12-28T08:00');
  assert.equal(say('收到', '2026-12-28T08:05').acked, false);
  assert.equal(say('我知道了', '2026-12-28T08:06', sent[0]).reply, '好的，明天再提醒你。');
  assert.equal(say('收到', '2026-12-28T08:07', `编号：${english.id}`).acked, false);
  assert.match(say('停止提醒', '2026-12-28T08:08', sent[0]).reply, /不确定/);
  await tick('2026-12-29T08:00');
  assert.equal(sent.length, 2);
  assert.equal(say('别提醒英语了', '2026-12-29T08:05').acked, true);
  assert.equal(english.status, 'acked');
  assert.equal(math.status, 'active');
});
