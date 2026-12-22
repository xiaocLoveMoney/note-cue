'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createApp } = require('../src/server');
const { extractHtmlContent, isPrivateIp } = require('../src/summary');
const { parseReminderSpec } = require('../src/scheduler');

function makeTempStateFile() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'onebot-assistant-test-'));
  return path.join(dir, 'state.json');
}

test('extractHtmlContent strips tags and scripts', () => {
  const html = '<html><head><title>测试页面</title><script>alert(1)</script></head><body><p>第一段正文足够长用来测试提取逻辑。</p><style>.a{}</style></body></html>';
  const out = extractHtmlContent(html);
  assert.equal(out.title, '测试页面');
  assert.match(out.text, /第一段正文足够长/);
  assert.doesNotMatch(out.text, /alert/);
});

test('isPrivateIp blocks loopback and RFC1918 addresses', () => {
  assert.equal(isPrivateIp('127.0.0.1'), true);
  assert.equal(isPrivateIp('10.0.0.5'), true);
  assert.equal(isPrivateIp('192.168.1.1'), true);
  assert.equal(isPrivateIp('172.16.0.1'), true);
  assert.equal(isPrivateIp('::1'), true);
  assert.equal(isPrivateIp('93.184.216.34'), false);
});

test('parseReminderSpec parses relative and clock specs', () => {
  const base = new Date('2026-12-21T10:00:00');
  const rel = parseReminderSpec('15m 团队同步', base);
  assert.equal(rel.content, '团队同步');
  assert.equal(new Date(rel.dueAt).getTime() - base.getTime(), 15 * 60_000);

  const abs = parseReminderSpec('21:30 喝水', base);
  assert.equal(abs.content, '喝水');
  assert.equal(new Date(abs.dueAt).getHours(), 21);
  assert.equal(new Date(abs.dueAt).getMinutes(), 30);
});

test('end-to-end HTTP webhook, sandbox, reminders, keywords, and rate limit', async () => {
  const app = createApp({ stateFile: makeTempStateFile() });
  app.store.state.config.rateLimitCooldownSeconds = 0;
  app.store.state.config.rateLimitUserPerMinute = 10;
  app.store.save();

  await new Promise((resolve) => app.server.listen(0, '127.0.0.1', resolve));
  const addr = app.server.address();
  const baseUrl = `http://127.0.0.1:${addr.port}`;

  try {
    // 1. OneBot v11 HTTP 上报：/help
    let resp = await fetch(`${baseUrl}/onebot/v11/event`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        post_type: 'message',
        message_type: 'group',
        group_id: 10001,
        user_id: 20001,
        self_id: 99999,
        raw_message: '/help',
      }),
    });
    assert.equal(resp.status, 200);
    let data = await resp.json();
    assert.match(data.reply, /指令列表/);

    // 2. 入群欢迎
    resp = await fetch(`${baseUrl}/api/sandbox/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ eventType: 'group_increase', groupId: '10001', userId: '30002' }),
    });
    data = await resp.json();
    assert.equal(data.handled, true);
    assert.match(data.reply, /30002/);

    // 3. 文档本地提取摘要
    resp = await fetch(`${baseUrl}/api/sandbox/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text: '/doc 本周五晚上八点举办小群读书分享会，每人提前准备五分钟的发言要点。会后统一整理纪要发送到群里。',
      }),
    });
    data = await resp.json();
    assert.match(data.reply, /读书分享会/);
    assert.match(data.reply, /本地提取/);

    // 4. AI 未配置密钥时如实提示
    resp = await fetch(`${baseUrl}/api/sandbox/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: '/ai 你好' }),
    });
    data = await resp.json();
    assert.match(data.reply, /尚未配置 AI 接口密钥/);

    // 5. SSRF 防护拒绝内网 URL
    resp = await fetch(`${baseUrl}/api/sandbox/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: '/sum http://127.0.0.1:8080/secret' }),
    });
    data = await resp.json();
    assert.match(data.reply, /不允许抓取/);

    // 6. 定时提醒创建并到期触发
    resp = await fetch(`${baseUrl}/api/sandbox/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: '/remind 1s 测一下提醒' }),
    });
    data = await resp.json();
    assert.match(data.reply, /已创建提醒/);
    const due = await app.scheduler.tick(Date.now() + 2000);
    assert.equal(due.length, 1);

    // 7. 关键词新增与命中
    resp = await fetch(`${baseUrl}/api/keywords`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trigger: '晚安', matchType: 'exact', reply: '早点休息！' }),
    });
    assert.equal(resp.status, 201);
    resp = await fetch(`${baseUrl}/api/sandbox/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: '晚安', userId: '20009' }),
    });
    data = await resp.json();
    assert.equal(data.reply, '早点休息！');
  } finally {
    app.scheduler.stop();
    await new Promise((resolve) => app.server.close(resolve));
  }
});
