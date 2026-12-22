'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { StateStore } = require('../src/storage');
const { RateLimiter } = require('../src/rateLimiter');
const { BotEngine } = require('../src/botEngine');
const { DeadlineTracker } = require('../src/collector');

function setup({ getMessage } = {}) {
  const store = new StateStore(path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'oa-reply-')), 's.json'));
  Object.assign(store.state.config, { silentGroupMode: true, collectorEnabled: true, targetUserId: '8' });
  const ago = (min) => new Date(Date.now() - min * 60_000).toISOString();
  const later = (days) => new Date(Date.now() + days * 86_400_000).toISOString();
  const item = (id, title, extra) => ({
    id, title, groupId: '1', status: 'active', deadlineAt: later(1), initialNotifiedAt: ago(60),
    lastRemindedAt: null, createdAt: ago(60), ...extra,
  });
  store.state.trackedItems = [
    item('tk-talk-1', '宣讲会', { deadlineAt: null, initialNotifiedAt: ago(5) }),
    item('tk-form-1', '填表', { lastRemindedAt: ago(30) }),
    item('tk-examc-1', 'C语言考试', { groupId: 'manual', deadlineAt: later(20) }),
    item('tk-exame-1', '英语考试', { groupId: 'manual', deadlineAt: later(12) }),
  ];
  const tracker = new DeadlineTracker({ store, llmClient: {}, pushPrivate: async () => ({ delivered: true }) });
  const engine = new BotEngine({ store, rateLimiter: new RateLimiter(), llmClient: {}, scheduler: {}, deadlineTracker: tracker, getMessage });
  const say = (raw_message, message) =>
    engine.handleEvent({ post_type: 'message', message_type: 'private', user_id: '8', self_id: '9', raw_message, message });
  const stopped = () => store.state.trackedItems.filter((i) => i.status === 'acked').map((i) => i.title);
  return { store, say, stopped };
}

test('quoted reply stops only the quoted notice', async () => {
  const asked = [];
  const { say, stopped } = setup({
    getMessage: async (id) => { asked.push(id); return { message: [{ type: 'text', data: { text: '【群消息收集】\n编号：tk-form-1\n' } }] }; },
  });
  const r = await say('[CQ:reply,id=-123]我不去');
  assert.match(r.reply, /不再提醒「填表」/);
  await say('我不去', [{ type: 'reply', data: { id: '456' } }, { type: 'text', data: { text: '我不去' } }]);
  assert.deepEqual(asked, ['-123', '456']);
  assert.deepEqual(stopped(), ['填表']);
});

test('questions and ordinary chat stop nothing', async () => {
  const { say, stopped } = setup({ getMessage: async () => ({ raw_message: '编号：tk-form-1' }) });
  for (const t of ['查找一下聊天记录，我C语言密码多少', '今天好累', '[CQ:reply,id=1]这个几点开始？']) {
    const r = await say(t);
    assert.match(r.reply, /所有提醒照常/);
  }
  assert.deepEqual(stopped(), []);
});

test('plain ack stops only the latest pushed notice, never unpushed exams', async () => {
  const { say, stopped } = setup();
  await say('我知道了');
  assert.deepEqual(stopped(), ['宣讲会']);
  await say('收到！');
  assert.deepEqual(stopped(), ['宣讲会', '填表']);
  await say('收到');
  assert.deepEqual(stopped(), ['宣讲会', '填表']);
});

test('ambiguous batch, failed quote lookup and typed id', async () => {
  const { store, say, stopped } = setup({ getMessage: async () => { throw new Error('timeout'); } });
  const same = new Date().toISOString();
  for (const i of store.state.trackedItems.slice(2)) i.lastRemindedAt = same;
  assert.match((await say('停止提醒')).reply, /不确定你指哪一件/);
  await say('[CQ:reply,id=1]收到');
  assert.deepEqual(stopped(), []);
  await say('tk-exame-1');
  assert.deepEqual(stopped(), ['英语考试']);
});
