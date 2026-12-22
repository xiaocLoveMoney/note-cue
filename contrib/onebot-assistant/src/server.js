'use strict';

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { StateStore, loadEnvFile } = require('./storage');
const { RateLimiter } = require('./rateLimiter');
const { LLMClient } = require('./llm');
const { ReminderScheduler } = require('./scheduler');
const { BotEngine } = require('./botEngine');
const { OneBotWSServer } = require('./wsServer');
const { DeadlineTracker } = require('./collector');

loadEnvFile(path.join(__dirname, '..', '.env'));

const PUBLIC_DIR = path.join(__dirname, '..', 'public');
const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
};

function readJsonBody(req, maxBytes = 512 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > maxBytes) {
        reject(new Error('请求体过大'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8').trim();
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new Error('JSON 格式无效'));
      }
    });
    req.on('error', reject);
  });
}

function sendJson(res, statusCode, payload) {
  res.writeHead(statusCode, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(payload));
}

function createApp({ stateFile } = {}) {
  const store = new StateStore(stateFile);
  const rateLimiter = new RateLimiter();
  const llmClient = new LLMClient(store);

  const wsServer = new OneBotWSServer({
    path: '/onebot/v11/ws',
    getToken: () => store.state.config.onebotAccessToken,
    onMessage: async (data, client) => {
      if (!data || !data.post_type) return;
      const result = await engine.handleEvent(data, { source: 'onebot-ws' });
      if (result.handled && result.reply) {
        const action = result.messageType === 'private' ? 'send_private_msg' : 'send_group_msg';
        const params =
          result.messageType === 'private'
            ? { user_id: Number(result.userId) || result.userId, message: result.reply }
            : { group_id: Number(result.groupId) || result.groupId, message: result.reply };
        client.sendJson({ action, params, echo: `reply-${Date.now()}` });
      }
    },
  });

  async function pushOneBotReply({ messageType, groupId, userId, reply }) {
    const action = messageType === 'private' ? 'send_private_msg' : 'send_group_msg';
    const params =
      messageType === 'private'
        ? { user_id: Number(userId) || userId, message: reply }
        : { group_id: Number(groupId) || groupId, message: reply };

    if (wsServer.sendAction(action, params)) {
      return { delivered: true, channel: 'ws' };
    }

    const base = store.state.config.onebotHttpApiUrl;
    if (base) {
      const endpoint = `${base.replace(/\/+$/, '')}/${action}`;
      const headers = { 'Content-Type': 'application/json' };
      if (store.state.config.onebotAccessToken) {
        headers.Authorization = `Bearer ${store.state.config.onebotAccessToken}`;
      }
      try {
        const resp = await fetch(endpoint, {
          method: 'POST',
          headers,
          body: JSON.stringify(params),
        });
        return { delivered: resp.ok, channel: 'http', status: resp.status };
      } catch {
        return { delivered: false, channel: 'http' };
      }
    }
    return { delivered: false, channel: 'local-only' };
  }

  const scheduler = new ReminderScheduler(store, async (item) => {
    const messageType = item.groupId ? 'group' : 'private';
    const reply = `【定时提醒】${item.content}`;
    const delivery = await pushOneBotReply({
      messageType,
      groupId: item.groupId,
      userId: item.userId,
      reply,
    });
    store.bumpStat('remindersTriggered');
    store.addLog({
      source: delivery.delivered ? `onebot-${delivery.channel}` : 'scheduler',
      module: '定时提醒',
      eventType: 'reminder.trigger',
      groupId: item.groupId || '',
      userId: item.userId || '',
      input: `提醒 [${item.id}] 到期`,
      reply,
      status: 'ok',
      elapsedMs: 0,
    });
  });

  const deadlineTracker = new DeadlineTracker({
    store,
    llmClient,
    pushPrivate: (userId, message) =>
      pushOneBotReply({ messageType: 'private', groupId: null, userId, reply: message }),
  });

  const engine = new BotEngine({
    store,
    rateLimiter,
    llmClient,
    scheduler,
    deadlineTracker,
    getMessage: async (messageId) => {
      const resp = await wsServer.callAction('get_msg', { message_id: Number(messageId) });
      return resp?.data;
    },
  });
  scheduler.start(2000);
  deadlineTracker.start(60_000);

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    const pathname = url.pathname;

    try {
      // OneBot v11 HTTP 上报接口
      if (req.method === 'POST' && pathname === '/onebot/v11/event') {
        const token = store.state.config.onebotAccessToken;
        if (token && req.headers.authorization !== `Bearer ${token}`) {
          return sendJson(res, 401, { error: 'Unauthorized' });
        }
        const event = await readJsonBody(req);
        const result = await engine.handleEvent(event, { source: 'onebot-http' });
        if (result.handled && result.reply) {
          if (store.state.config.onebotHttpApiUrl || wsServer.clients.size > 0) {
            await pushOneBotReply(result);
          }
          return sendJson(res, 200, { reply: result.reply });
        }
        return sendJson(res, 204, {});
      }

      // 管理台状态概览
      if (req.method === 'GET' && pathname === '/api/state') {
        return sendJson(res, 200, {
          config: store.getPublicConfig(),
          stats: store.state.stats,
          ws: wsServer.status(),
          uptimeSeconds: Math.floor((Date.now() - engine.startedAt) / 1000),
          keywords: store.state.keywords,
          reminders: store.state.reminders.slice(0, 50),
          trackedItems: store.state.trackedItems.slice(0, 80),
          logs: store.state.logs.slice(0, 60),
        });
      }

      // OneBot 好友与群列表查询（用于确认目标 QQ 号与群名）
      if (req.method === 'GET' && pathname === '/api/onebot/friends') {
        const resp = await wsServer.callAction('get_friend_list', {});
        const list = Array.isArray(resp?.data) ? resp.data : [];
        return sendJson(res, 200, { count: list.length, friends: list });
      }

      if (req.method === 'GET' && pathname === '/api/onebot/groups') {
        const resp = await wsServer.callAction('get_group_list', {});
        const list = Array.isArray(resp?.data) ? resp.data : [];
        for (const g of list) {
          if (g?.group_id && g?.group_name) {
            deadlineTracker.setGroupName(g.group_id, g.group_name);
          }
        }
        return sendJson(res, 200, { count: list.length, groups: list });
      }

      // 群消息收集与截止催办管理
      if (req.method === 'GET' && pathname === '/api/tracked') {
        return sendJson(res, 200, { items: store.state.trackedItems.slice(0, 100) });
      }

      if (req.method === 'POST' && pathname === '/api/tracked') {
        const body = await readJsonBody(req);
        const title = String(body.title || '').trim();
        if (!title) return sendJson(res, 400, { error: '事项标题不能为空。' });
        const item = deadlineTracker.addManual({
          title,
          summary: body.summary || title,
          deadlineAt: body.deadlineAt || null,
          deadlineText: body.deadlineText || '',
          remindBeforeDays: body.remindBeforeDays ?? null,
          groupName: body.groupName || '手动添加',
        });
        return sendJson(res, 201, item);
      }

      if (req.method === 'POST' && pathname.startsWith('/api/tracked/') && pathname.endsWith('/ack')) {
        const id = decodeURIComponent(pathname.slice('/api/tracked/'.length, -'/ack'.length));
        const item = deadlineTracker.ackById(id, '控制台手动停止');
        return sendJson(res, item ? 200 : 404, item || { error: '未找到待办事项。' });
      }

      if (req.method === 'DELETE' && pathname.startsWith('/api/tracked/')) {
        const id = decodeURIComponent(pathname.slice('/api/tracked/'.length));
        const ok = deadlineTracker.removeById(id);
        return sendJson(res, ok ? 200 : 404, ok ? { ok: true } : { error: '未找到待办事项。' });
      }

      // 本地测试沙盒：走同一套真实 BotEngine 路由引擎
      if (req.method === 'POST' && pathname === '/api/sandbox/send') {
        const body = await readJsonBody(req);
        const eventType = body.eventType === 'group_increase' ? 'group_increase' : 'message';
        const groupId = String(body.groupId || '10001');
        const userId = String(body.userId || '20001');
        const event =
          eventType === 'group_increase'
            ? {
                post_type: 'notice',
                notice_type: 'group_increase',
                group_id: groupId,
                user_id: userId,
              }
            : {
                post_type: 'message',
                message_type: body.messageType === 'private' ? 'private' : 'group',
                group_id: groupId,
                user_id: userId,
                self_id: store.state.config.selfId || '99999',
                raw_message: String(body.text || ''),
              };

        const result = await engine.handleEvent(event, { source: 'sandbox' });
        return sendJson(res, 200, {
          ...result,
          stats: store.state.stats,
          logs: store.state.logs.slice(0, 60),
          keywords: store.state.keywords,
          reminders: store.state.reminders.slice(0, 50),
        });
      }

      // 关键词 CRUD
      if (req.method === 'POST' && pathname === '/api/keywords') {
        const body = await readJsonBody(req);
        const trigger = String(body.trigger || '').trim();
        const reply = String(body.reply || '').trim();
        if (!trigger || !reply) {
          return sendJson(res, 400, { error: '触发词和回复内容不能为空。' });
        }
        const item = {
          id: `kw-${Date.now().toString(36)}`,
          trigger,
          matchType: body.matchType === 'exact' ? 'exact' : 'contains',
          reply,
          enabled: body.enabled !== false,
          hits: 0,
          createdAt: new Date().toISOString(),
        };
        store.state.keywords.push(item);
        store.save();
        return sendJson(res, 201, item);
      }

      if (req.method === 'PATCH' && pathname.startsWith('/api/keywords/')) {
        const id = decodeURIComponent(pathname.slice('/api/keywords/'.length));
        const item = store.state.keywords.find((k) => k.id === id);
        if (!item) return sendJson(res, 404, { error: '未找到关键词规则。' });
        const body = await readJsonBody(req);
        if (typeof body.enabled === 'boolean') item.enabled = body.enabled;
        if (typeof body.trigger === 'string' && body.trigger.trim()) item.trigger = body.trigger.trim();
        if (typeof body.reply === 'string' && body.reply.trim()) item.reply = body.reply.trim();
        if (body.matchType === 'exact' || body.matchType === 'contains') item.matchType = body.matchType;
        store.save();
        return sendJson(res, 200, item);
      }

      if (req.method === 'DELETE' && pathname.startsWith('/api/keywords/')) {
        const id = decodeURIComponent(pathname.slice('/api/keywords/'.length));
        const idx = store.state.keywords.findIndex((k) => k.id === id);
        if (idx === -1) return sendJson(res, 404, { error: '未找到关键词规则。' });
        store.state.keywords.splice(idx, 1);
        store.save();
        return sendJson(res, 200, { ok: true });
      }

      // 提醒管理
      if (req.method === 'DELETE' && pathname.startsWith('/api/reminders/')) {
        const id = decodeURIComponent(pathname.slice('/api/reminders/'.length));
        const ok = scheduler.remove(id);
        return sendJson(res, ok ? 200 : 404, ok ? { ok: true } : { error: '未找到提醒。' });
      }

      // 配置更新
      if (req.method === 'POST' && pathname === '/api/config') {
        const body = await readJsonBody(req);
        const cfg = store.state.config;
        if (typeof body.botName === 'string' && body.botName.trim()) cfg.botName = body.botName.trim().slice(0, 32);
        if (typeof body.onebotHttpApiUrl === 'string') cfg.onebotHttpApiUrl = body.onebotHttpApiUrl.trim();
        if (typeof body.onebotAccessToken === 'string' && body.onebotAccessToken !== '__KEEP__') {
          cfg.onebotAccessToken = body.onebotAccessToken.trim();
        }
        if (typeof body.llmApiBaseUrl === 'string') cfg.llmApiBaseUrl = body.llmApiBaseUrl.trim();
        if (typeof body.llmApiKey === 'string' && body.llmApiKey !== '__KEEP__') {
          cfg.llmApiKey = body.llmApiKey.trim();
        }
        if (typeof body.llmModel === 'string' && body.llmModel.trim()) cfg.llmModel = body.llmModel.trim();
        if (typeof body.llmSystemPrompt === 'string') cfg.llmSystemPrompt = body.llmSystemPrompt.trim();
        if (typeof body.welcomeEnabled === 'boolean') cfg.welcomeEnabled = body.welcomeEnabled;
        if (typeof body.welcomeTemplate === 'string') cfg.welcomeTemplate = body.welcomeTemplate.trim();
        if (body.rateLimitUserPerMinute !== undefined) {
          cfg.rateLimitUserPerMinute = Math.max(1, Math.min(60, Number(body.rateLimitUserPerMinute) || 6));
        }
        if (body.rateLimitGroupPerMinute !== undefined) {
          cfg.rateLimitGroupPerMinute = Math.max(1, Math.min(300, Number(body.rateLimitGroupPerMinute) || 25));
        }
        if (body.rateLimitCooldownSeconds !== undefined) {
          cfg.rateLimitCooldownSeconds = Math.max(0, Math.min(60, Number(body.rateLimitCooldownSeconds) || 0));
        }
        if (typeof body.silentGroupMode === 'boolean') cfg.silentGroupMode = body.silentGroupMode;
        if (typeof body.collectorEnabled === 'boolean') cfg.collectorEnabled = body.collectorEnabled;
        if (typeof body.targetUserId === 'string') cfg.targetUserId = body.targetUserId.trim();
        if (typeof body.targetUserName === 'string') cfg.targetUserName = body.targetUserName.trim().slice(0, 32);
        if (body.remindBeforeDays !== undefined) {
          cfg.remindBeforeDays = Math.max(1, Math.min(30, Number(body.remindBeforeDays) || 3));
        }
        if (body.remindIntervalHours !== undefined) {
          cfg.remindIntervalHours = Math.max(1, Math.min(168, Number(body.remindIntervalHours) || 24));
        }
        if (typeof body.notifyOnExtract === 'boolean') cfg.notifyOnExtract = body.notifyOnExtract;
        if (Array.isArray(body.watchGroups)) {
          cfg.watchGroups = body.watchGroups.map((g) => String(g).trim()).filter(Boolean);
        }
        store.save();
        return sendJson(res, 200, { config: store.getPublicConfig() });
      }

      // 静态资源
      if (req.method === 'GET') {
        const safePath = pathname === '/' ? '/index.html' : pathname;
        const resolved = path.resolve(PUBLIC_DIR, `.${safePath}`);
        if (!resolved.startsWith(PUBLIC_DIR) || !fs.existsSync(resolved) || fs.statSync(resolved).isDirectory()) {
          return sendJson(res, 404, { error: 'Not Found' });
        }
        const ext = path.extname(resolved);
        res.writeHead(200, { 'Content-Type': MIME_TYPES[ext] || 'application/octet-stream' });
        return fs.createReadStream(resolved).pipe(res);
      }

      return sendJson(res, 405, { error: 'Method Not Allowed' });
    } catch (err) {
      return sendJson(res, 400, { error: err.message || '请求处理失败' });
    }
  });

  server.on('upgrade', (req, socket) => {
    wsServer.handleUpgrade(req, socket);
  });

  return { server, store, scheduler, engine, wsServer, deadlineTracker };
}

if (require.main === module) {
  const port = Number(process.env.PORT) || 3820;
  const host = process.env.HOST || '127.0.0.1';
  const app = createApp();
  app.server.listen(port, host, () => {
    console.log(`[onebot-assistant] 控制台已启动: http://${host}:${port}`);
    console.log(`[onebot-assistant] OneBot v11 反向 WS: ws://${host}:${port}/onebot/v11/ws`);
    console.log(`[onebot-assistant] OneBot v11 HTTP 上报: http://${host}:${port}/onebot/v11/event`);
  });
}

module.exports = { createApp };
