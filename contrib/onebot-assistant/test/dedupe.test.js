'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { StateStore } = require('../src/storage');
const { DeadlineTracker } = require('../src/collector');

const BODY = '参加编程基础结课测验的同学，请自带充电器和耳机到机房参加测验。如果确实没有设备需要借用，请于12月22日晚上23点前（今晚上23点前）填写借用登记表。需要借两件的同学，请填写两次登记表，谢谢！请注意登记截止时间。';
const A = `各位老师好，麻烦帮忙转发给选课的学生，${BODY}`;
const B = `各位${BODY}`;
const at = (s) => new Date(`2026-12-22T${s}:00+08:00`);

function setup() {
  const store = new StateStore(path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'oa-dedupe-')), 's.json'));
  Object.assign(store.state.config, { collectorEnabled: true, targetUserId: '8' });
  const sent = [];
  const llm = { deadline: '2026-12-22T23:00:00+08:00', n: 0 };
  const tracker = new DeadlineTracker({
    store,
    llmClient: { chat: async () => ({ ok: true, reply: JSON.stringify({ relevant: true, title: `标题${(llm.n += 1)}`, summary: 's', deadline: llm.deadline }) }) },
    pushPrivate: async (u, m) => { sent.push(m); return { delivered: true, channel: 'ws' }; },
  });
  return { tracker, sent, llm, store };
}

test('reworded and cross-group copies notify once, even after ack', async () => {
  const { tracker, sent, store } = setup();
  await tracker.processGroupMessage({ groupId: '1', text: A, now: at('09:44') });
  const r = await tracker.processGroupMessage({ groupId: '1', text: B, now: at('09:45') });
  assert.equal(r.reason, 'duplicate_similar');
  store.state.trackedItems[0].status = 'acked';
  await tracker.processGroupMessage({ groupId: '2', text: B, now: at('09:53') });
  assert.equal(sent.length, 1);
});

test('changed deadline, room or cancellation still notifies', async () => {
  const { tracker, sent, llm } = setup();
  const t = '请各位组长今天下午到教学楼101领取教材，清点完签字后再领走';
  await tracker.processGroupMessage({ groupId: '1', text: t, now: at('09:00') });
  await tracker.processGroupMessage({ groupId: '1', text: t.replace('101', '102'), now: at('09:01') });
  await tracker.processGroupMessage({ groupId: '1', text: `${t}（取消）`, now: at('09:02') });
  llm.deadline = '2026-12-23T23:00:00+08:00';
  await tracker.processGroupMessage({ groupId: '2', text: t, now: at('09:03') });
  assert.equal(sent.length, 4);
});

test('same-day item: no instant repeat, one final reminder, none after deadline', async () => {
  const { tracker, sent } = setup();
  await tracker.processGroupMessage({ groupId: '1', text: A, now: at('09:44') });
  for (const h of ['09:45', '12:00', '19:59']) await tracker.tick(at(h).getTime());
  assert.equal(sent.length, 1);
  for (const h of ['20:00', '20:01', '22:59']) await tracker.tick(at(h).getTime());
  assert.equal(sent.length, 2);
  await tracker.tick(at('23:30').getTime());
  await tracker.tick(at('20:30').getTime() + 86_400_000);
  assert.equal(sent.length, 2);
});
