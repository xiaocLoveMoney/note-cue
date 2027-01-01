'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { StateStore } = require('../src/storage');
const { RateLimiter } = require('../src/rateLimiter');
const { ReminderScheduler } = require('../src/scheduler');
const { BotEngine } = require('../src/botEngine');
const { DeadlineTracker, isLikelyNoise, normalizeDeadlineIso } = require('../src/collector');

function makeTempStore() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'onebot-collector-'));
  const file = path.join(dir, 'state.json');
  return new StateStore(file);
}

test('isLikelyNoise filters short chatter but keeps deadline messages', () => {
  assert.equal(isLikelyNoise('收到'), true);
  assert.equal(isLikelyNoise('哈哈哈哈'), true);
  assert.equal(isLikelyNoise('明天交'), false);
  assert.equal(isLikelyNoise('各位同学请在12月25日晚上12点前提交实训报告'), false);
});

test('normalizeDeadlineIso handles date-only and +08:00 timestamps', () => {
  const iso = normalizeDeadlineIso('2026-12-25');
  assert.ok(iso);
  assert.equal(new Date(iso).toISOString(), new Date('2026-12-25T23:59:00+08:00').toISOString());
});

test('silent group mode collects via AI, pushes initial notice, reminds at <=3 days, and stops on reply', async () => {
  const store = makeTempStore();
  store.state.config.silentGroupMode = true;
  store.state.config.collectorEnabled = true;
  store.state.config.targetUserId = '888888';
  store.state.config.targetUserName = '主人';
  store.state.config.remindBeforeDays = 3;
  store.state.config.remindIntervalHours = 24;
  store.state.config.notifyOnExtract = true;
  store.save();

  const sent = [];
  const fakeLlm = {
    async chat() {
      return {
        ok: true,
        configured: true,
        reply: JSON.stringify({
          relevant: true,
          title: '提交期末实训报告',
          summary: '需要在截止前把 PDF 发到学习通',
          deadline: '2026-12-26T23:59:00+08:00',
          deadlineText: '12月26日晚上12点前',
        }),
      };
    },
  };

  const tracker = new DeadlineTracker({
    store,
    llmClient: fakeLlm,
    pushPrivate: async (userId, message) => {
      sent.push({ userId, message });
      return { delivered: true, channel: 'ws' };
    },
  });

  const scheduler = new ReminderScheduler(store, async () => {});
  const engine = new BotEngine({
    store,
    rateLimiter: new RateLimiter(),
    llmClient: fakeLlm,
    scheduler,
    deadlineTracker: tracker,
  });

  // 1. 群消息进入：静默模式不在群里回复，但应触发一次首次私聊通知
  const res = await engine.handleEvent({
    post_type: 'message',
    message_type: 'group',
    group_id: '55555',
    user_id: '12345',
    self_id: '10000',
    sender: { nickname: '班长' },
    raw_message: '通知：大家记得在12月26日晚上12点前把期末实训报告PDF交到学习通',
  });
  assert.equal(res.handled, false);
  assert.equal(res.reply, null);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].userId, '888888');
  assert.match(sent[0].message, /群消息收集/);
  assert.match(sent[0].message, /提交期末实训报告/);

  // 2. 距离截止 5 天时（12月21日）不应触发催办
  const day5 = new Date('2026-12-21T10:00:00+08:00').getTime();
  const r5 = await tracker.tick(day5);
  assert.equal(r5.length, 0);
  assert.equal(sent.length, 1);

  // 3. 进入截止前 3 天（12月24日 10:00，剩余约 2 天 14 小时）应触发第 1 次催办
  const day2 = new Date('2026-12-24T10:00:00+08:00').getTime();
  const r2 = await tracker.tick(day2);
  assert.equal(r2.length, 1);
  assert.equal(sent.length, 2);
  assert.match(sent[1].message, /截止临近催办/);

  // 4. 2 小时后再 tick 不应重复催办
  const r2Again = await tracker.tick(day2 + 2 * 3_600_000);
  assert.equal(r2Again.length, 0);
  assert.equal(sent.length, 2);

  // 5. 25 小时后（12月25日 11:00）仍未回应，应触发第 2 次催办
  const day1 = day2 + 25 * 3_600_000;
  const r1 = await tracker.tick(day1);
  assert.equal(r1.length, 1);
  assert.equal(sent.length, 3);

  // 6. 主人私聊回复“收到”，立即停止催办
  const ackEvent = await engine.handleEvent({
    post_type: 'message',
    message_type: 'private',
    user_id: '888888',
    self_id: '10000',
    raw_message: '收到',
  });
  assert.equal(ackEvent.handled, true);
  assert.equal(ackEvent.module, 'deadline_ack');
  assert.match(ackEvent.reply, /不再提醒/);

  // 7. 之后再过 25 小时也不应再催办
  const rAfterAck = await tracker.tick(day1 + 25 * 3_600_000);
  assert.equal(rAfterAck.length, 0);
  assert.equal(sent.length, 3);
});
