'use strict';

const { parseReminderSpec } = require('./scheduler');
const { summarizeText, summarizeUrl } = require('./summary');
const { isExam, formatExamLine } = require('./collector');

function extractPlainText(message, selfId) {
  if (typeof message === 'string') {
    const atRe = selfId && selfId !== '0' ? new RegExp(`\\[CQ:at,qq=${selfId}[^\\]]*\\]`, 'g') : null;
    const isAt = atRe ? atRe.test(message) : false;
    const text = message
      .replace(/\[CQ:at,qq=[^\]]*\]/g, '')
      .replace(/\[CQ:[^\]]*\]/g, '')
      .trim();
    return { text, isAt };
  }
  if (Array.isArray(message)) {
    let isAt = false;
    const parts = [];
    for (const seg of message) {
      if (seg?.type === 'text' && seg.data?.text) {
        parts.push(seg.data.text);
      } else if (seg?.type === 'at' && String(seg.data?.qq) === String(selfId)) {
        isAt = true;
      }
    }
    return { text: parts.join('').trim(), isAt };
  }
  return { text: '', isAt: false };
}

function extractQuotedMessageId(event) {
  const segments = Array.isArray(event.message) ? event.message : [];
  const seg = segments.find((it) => it?.type === 'reply');
  if (seg?.data?.id !== undefined) return String(seg.data.id);
  const raw = event.raw_message ?? (typeof event.message === 'string' ? event.message : '');
  const match = String(raw).match(/\[CQ:reply,[^\]]*?\bid=(-?\d+)/);
  return match ? match[1] : null;
}

function formatTime(iso) {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

class BotEngine {
  constructor({ store, rateLimiter, llmClient, scheduler, deadlineTracker = null, getMessage = null }) {
    this.store = store;
    this.rateLimiter = rateLimiter;
    this.llmClient = llmClient;
    this.scheduler = scheduler;
    this.deadlineTracker = deadlineTracker;
    this.getMessage = getMessage;
    this.startedAt = Date.now();
  }

  // 取回被引用的原消息，据此确定主人说的是哪一项
  async _quotedText(messageId) {
    if (!messageId || typeof this.getMessage !== 'function') return '';
    try {
      return JSON.stringify((await this.getMessage(messageId)) ?? '');
    } catch {
      return '';
    }
  }

  _isGroupDisabled(groupId) {
    if (!groupId) return false;
    return this.store.state.config.disabledGroups.map(String).includes(String(groupId));
  }

  _record({ source, moduleName, eventType, groupId, userId, input, reply, status, elapsedMs }) {
    return this.store.addLog({
      source,
      module: moduleName,
      eventType,
      groupId: groupId ? String(groupId) : '',
      userId: userId ? String(userId) : '',
      input: String(input || '').slice(0, 120),
      reply: String(reply || '').slice(0, 220),
      status,
      elapsedMs,
    });
  }

  async handleEvent(event, { source = 'onebot' } = {}) {
    const t0 = Date.now();
    if (!event || typeof event !== 'object') {
      return { handled: false, reply: null, reason: 'invalid_event' };
    }

    if (event.self_id && String(event.self_id) !== '0') {
      this.store.state.config.selfId = String(event.self_id);
    }

    // 心跳元事件
    if (event.post_type === 'meta_event') {
      return { handled: false, reply: null, reason: 'meta_event' };
    }

    // 入群欢迎通知
    if (event.post_type === 'notice' && event.notice_type === 'group_increase') {
      const groupId = String(event.group_id || '');
      const userId = String(event.user_id || '');
      if (this.store.state.config.silentGroupMode) {
        return { handled: false, reply: null, reason: 'silent_group_mode' };
      }
      if (!this.store.state.config.welcomeEnabled || this._isGroupDisabled(groupId)) {
        return { handled: false, reply: null, reason: 'welcome_disabled' };
      }
      const reply = this.store.state.config.welcomeTemplate
        .replaceAll('{user_id}', userId)
        .replaceAll('{group_id}', groupId);
      this.store.bumpStat('welcomeSent');
      this._record({
        source,
        moduleName: '入群欢迎',
        eventType: 'notice.group_increase',
        groupId,
        userId,
        input: `新成员 ${userId} 入群`,
        reply,
        status: 'ok',
        elapsedMs: Date.now() - t0,
      });
      return { handled: true, module: 'welcome', reply, groupId, userId, messageType: 'group' };
    }

    if (event.post_type !== 'message') {
      return { handled: false, reply: null, reason: 'unsupported_event' };
    }

    const messageType = event.message_type === 'private' ? 'private' : 'group';
    const groupId = messageType === 'group' ? String(event.group_id || '') : '';
    const userId = String(event.user_id || '');
    const selfId = String(event.self_id || this.store.state.config.selfId || '0');

    if (messageType === 'group' && this._isGroupDisabled(groupId)) {
      return { handled: false, reply: null, reason: 'group_disabled' };
    }

    const { text, isAt } = extractPlainText(event.raw_message ?? event.message, selfId);
    if (!text) {
      return { handled: false, reply: null, reason: 'empty_message' };
    }

    this.store.bumpStat('totalMessages');

    // 实时记录目标用户（主人）发来的所有消息（无论群聊还是私聊），便于控制台与日志实时查看
    if (
      this.store.state.config.targetUserId &&
      String(userId) === String(this.store.state.config.targetUserId)
    ) {
      const label = messageType === 'private' ? '私聊' : `群 ${groupId}`;
      console.log(`[monitor:target] (${label}) ${userId}: ${text}`);
      this._record({
        source,
        moduleName: '目标消息监听',
        eventType: `target.${messageType}`,
        groupId,
        userId,
        input: text,
        reply: '(已实时记录)',
        status: 'ok',
        elapsedMs: Date.now() - t0,
      });
    }

    // 群消息静默收集模式：不在群里发言，后台交给 DeadlineTracker 用 AI 提取通知/截止日期并私聊发给目标 QQ
    if (messageType === 'group' && this.store.state.config.silentGroupMode) {
      if (this.deadlineTracker && this.store.state.config.collectorEnabled) {
        const senderName =
          (event.sender && (event.sender.card || event.sender.nickname)) || '';
        const groupName = event.group_name || '';
        await this.deadlineTracker.processGroupMessage({
          groupId,
          groupName,
          senderId: userId,
          senderName,
          text,
        });
      }
      return { handled: false, reply: null, reason: 'silent_group_collected' };
    }

    // 非静默模式下若也开启了收集器，后台顺带收集普通群消息
    if (messageType === 'group' && this.deadlineTracker && this.store.state.config.collectorEnabled) {
      const senderName =
        (event.sender && (event.sender.card || event.sender.nickname)) || '';
      const groupName = event.group_name || '';
      this.deadlineTracker
        .processGroupMessage({ groupId, groupName, senderId: userId, senderName, text })
        .catch(() => {});
    }

    // 目标接收人私聊回应：支持 /tasks 查询，引用通知或回复「收到」则停止对应事项催办
    if (
      messageType === 'private' &&
      this.deadlineTracker &&
      this.store.state.config.targetUserId &&
      String(userId) === String(this.store.state.config.targetUserId)
    ) {
      if (/^\/(tasks|deadlines|待办|催办)$/i.test(text)) {
        const active = this.deadlineTracker.listActive();
        const reply = active.length
          ? [
              `【当前进行中的群事项（${active.length}）】`,
              ...active.slice(0, 15).map((it) => {
                if (isExam(it) && it.deadlineAt) return `- [${it.id}] ${formatExamLine(it)}`;
                const ddl = it.deadlineAt ? formatTime(it.deadlineAt) : '无截止日期';
                return `- [${it.id}] ${it.title}（截止：${ddl}｜已催 ${it.reminderCount || 0} 次）`;
              }),
              '想停止某一项：引用那条通知回复「收到」，或直接发编号（如 tk-xxx）。',
            ].join('\n')
          : '当前没有待催办的群事项。';
        this._record({
          source,
          moduleName: '待办查询',
          eventType: 'message.private',
          groupId: '',
          userId,
          input: text,
          reply,
          status: 'ok',
          elapsedMs: Date.now() - t0,
        });
        return { handled: true, module: 'tasks', reply, groupId: '', userId, messageType: 'private' };
      }

      if (!text.startsWith('/')) {
        const quotedMessageId = extractQuotedMessageId(event);
        const ackRes = this.deadlineTracker.handleTargetReply({
          userId,
          text,
          hasQuote: Boolean(quotedMessageId),
          quotedText: await this._quotedText(quotedMessageId),
        });
        if (!ackRes.reply && !this._matchCommandOrKeyword(text, isAt)) {
          ackRes.reply = [
            '这句话我没当成「停止提醒」，所有提醒照常。',
            '想停止某一项：引用那条通知回复「收到」。',
            '查看待办发 /tasks，提问发 /ai 加问题。',
          ].join('\n');
        }
        if (ackRes.reply) {
          this._record({
            source,
            moduleName: ackRes.acked ? '停止催办' : '私聊回复',
            eventType: 'message.private',
            groupId: '',
            userId,
            input: text,
            reply: ackRes.reply,
            status: 'ok',
            elapsedMs: Date.now() - t0,
          });
          return {
            handled: true,
            module: ackRes.acked ? 'deadline_ack' : 'private_hint',
            reply: ackRes.reply,
            groupId: '',
            userId,
            messageType: 'private',
          };
        }
      }
    }

    // 先判断是否为命令或关键词命中，再执行频率限制
    const matched = this._matchCommandOrKeyword(text, isAt);
    if (!matched) {
      return { handled: false, reply: null, reason: 'not_matched' };
    }

    const limit = this.rateLimiter.check({
      userId,
      groupId: groupId || null,
      config: this.store.state.config,
    });
    if (!limit.allowed) {
      this.store.bumpStat('rateLimited');
      this._record({
        source,
        moduleName: '频率控制',
        eventType: `message.${messageType}`,
        groupId,
        userId,
        input: text,
        reply: limit.message,
        status: 'limited',
        elapsedMs: Date.now() - t0,
      });
      return {
        handled: true,
        module: 'rate_limit',
        reply: limit.message,
        groupId,
        userId,
        messageType,
      };
    }

    const result = await this._executeMatched(matched, { groupId, userId });
    this._record({
      source,
      moduleName: result.moduleLabel,
      eventType: `message.${messageType}`,
      groupId,
      userId,
      input: text,
      reply: result.reply,
      status: result.status || 'ok',
      elapsedMs: Date.now() - t0,
    });

    return {
      handled: true,
      module: result.module,
      reply: result.reply,
      groupId,
      userId,
      messageType,
    };
  }

  _matchCommandOrKeyword(text, isAt) {
    if (/^\/(help|菜单|指令)$/i.test(text)) {
      return { type: 'help' };
    }
    if (/^\/status$/i.test(text)) {
      return { type: 'status' };
    }
    if (/^\/reset$/i.test(text)) {
      return { type: 'reset' };
    }
    if (/^\/(ai|ask)\b/i.test(text)) {
      return { type: 'ai', arg: text.replace(/^\/(ai|ask)\s*/i, '').trim() };
    }
    if (/^\/sum\b/i.test(text)) {
      return { type: 'sum', arg: text.replace(/^\/sum\s*/i, '').trim() };
    }
    if (/^\/doc\b/i.test(text)) {
      return { type: 'doc', arg: text.replace(/^\/doc\s*/i, '').trim() };
    }
    if (/^\/reminders$/i.test(text)) {
      return { type: 'reminders' };
    }
    if (/^\/remind\b/i.test(text)) {
      return { type: 'remind', arg: text.replace(/^\/remind\s*/i, '').trim() };
    }
    if (/^\/kw\b/i.test(text)) {
      return { type: 'kw', arg: text.replace(/^\/kw\s*/i, '').trim() };
    }
    if (isAt) {
      return { type: 'ai', arg: text };
    }

    const kw = this.store.state.keywords.find((item) => {
      if (!item.enabled) return false;
      if (item.matchType === 'exact') return text === item.trigger;
      return text.includes(item.trigger);
    });
    if (kw) {
      return { type: 'keyword', keyword: kw };
    }
    return null;
  }

  async _executeMatched(matched, { groupId, userId }) {
    if (matched.type === 'help') {
      this.store.bumpStat('commandCalls');
      return {
        module: 'help',
        moduleLabel: '帮助指令',
        reply: [
          `【${this.store.state.config.botName} · 指令列表】`,
          '1. /ai <问题>（或 @机器人）：群内 AI 对话问答',
          '2. /reset：清空当前群 AI 上下文',
          '3. /sum <网址>：网页正文摘要',
          '4. /doc <文本>：长文本要点摘要',
          '5. /remind <时间> <内容>：定时提醒（如 10m 开会 / 21:30 喝水）',
          '6. /reminders：查看待触发提醒；/remind del <ID> 删除',
          '7. /kw list | add 词=>回复 | del 词：关键词回复管理',
          '8. /status：查看运行状态与限流配置',
        ].join('\n'),
      };
    }

    if (matched.type === 'status') {
      this.store.bumpStat('commandCalls');
      const cfg = this.store.state.config;
      const stats = this.store.state.stats;
      const pending = this.scheduler.listPending(groupId || null).length;
      const upSec = Math.floor((Date.now() - this.startedAt) / 1000);
      return {
        module: 'status',
        moduleLabel: '状态查询',
        reply: [
          `【${cfg.botName} · 运行状态】`,
          `运行时长：${upSec}s | AI 接口：${cfg.llmApiKey ? `已配置（${cfg.llmModel}）` : '未配置密钥'}`,
          `今日处理消息：${stats.totalMessages} | 限流拦截：${stats.rateLimited}`,
          `关键词规则：${this.store.state.keywords.filter((k) => k.enabled).length} 条 | 待触发提醒：${pending} 条`,
          `限流阈值：单人 ${cfg.rateLimitUserPerMinute}/分钟，本群 ${cfg.rateLimitGroupPerMinute}/分钟`,
        ].join('\n'),
      };
    }

    if (matched.type === 'reset') {
      this.store.bumpStat('commandCalls');
      const existed = this.llmClient.resetContext(groupId || null, userId);
      return {
        module: 'reset',
        moduleLabel: 'AI 对话',
        reply: existed ? '已清空当前会话的 AI 对话上下文。' : '当前没有可清空的对话上下文。',
      };
    }

    if (matched.type === 'ai') {
      this.store.bumpStat('commandCalls');
      this.store.bumpStat('aiCalls');
      if (!matched.arg) {
        return {
          module: 'ai',
          moduleLabel: 'AI 对话',
          status: 'warn',
          reply: '请输入问题，例如：/ai 帮我总结下番茄工作法的核心步骤。',
        };
      }
      const res = await this.llmClient.chat({ prompt: matched.arg, groupId: groupId || null, userId });
      return {
        module: 'ai',
        moduleLabel: 'AI 对话',
        status: res.ok ? 'ok' : 'warn',
        reply: res.reply,
      };
    }

    if (matched.type === 'sum') {
      this.store.bumpStat('commandCalls');
      this.store.bumpStat('summaryCalls');
      if (!matched.arg) {
        return {
          module: 'sum',
          moduleLabel: '网页摘要',
          status: 'warn',
          reply: '请提供要摘要的网址，例如：/sum https://example.com',
        };
      }
      try {
        const res = await summarizeUrl({
          url: matched.arg.split(/\s+/)[0],
          llmClient: this.llmClient,
          groupId: groupId || null,
          userId,
        });
        return {
          module: 'sum',
          moduleLabel: '网页摘要',
          status: 'ok',
          reply: res.reply,
        };
      } catch (err) {
        return {
          module: 'sum',
          moduleLabel: '网页摘要',
          status: 'warn',
          reply: `无法生成网页摘要：${err.message}`,
        };
      }
    }

    if (matched.type === 'doc') {
      this.store.bumpStat('commandCalls');
      this.store.bumpStat('summaryCalls');
      if (!matched.arg) {
        return {
          module: 'doc',
          moduleLabel: '文档摘要',
          status: 'warn',
          reply: '请粘贴需要总结的正文，例如：/doc 这里放一段较长的通知或文章正文……',
        };
      }
      const res = await summarizeText({
        text: matched.arg,
        llmClient: this.llmClient,
        groupId: groupId || null,
        userId,
      });
      return {
        module: 'doc',
        moduleLabel: '文档摘要',
        status: 'ok',
        reply: res.reply,
      };
    }

    if (matched.type === 'reminders') {
      this.store.bumpStat('commandCalls');
      const items = this.scheduler.listPending(groupId || null);
      if (!items.length) {
        return {
          module: 'remind',
          moduleLabel: '定时提醒',
          reply: '当前没有待触发的定时提醒。',
        };
      }
      const lines = items.slice(0, 10).map((it) => `- [${it.id}] ${formatTime(it.dueAt)}：${it.content}`);
      return {
        module: 'remind',
        moduleLabel: '定时提醒',
        reply: `【待触发提醒（${items.length}）】\n${lines.join('\n')}`,
      };
    }

    if (matched.type === 'remind') {
      this.store.bumpStat('commandCalls');
      const arg = matched.arg;
      if (/^del\s+/i.test(arg)) {
        const id = arg.replace(/^del\s+/i, '').trim();
        const removed = this.scheduler.remove(id, groupId || null);
        return {
          module: 'remind',
          moduleLabel: '定时提醒',
          status: removed ? 'ok' : 'warn',
          reply: removed ? `已删除提醒 ${id}。` : `未找到待删除的提醒：${id}`,
        };
      }
      const parsed = parseReminderSpec(arg);
      if (!parsed) {
        return {
          module: 'remind',
          moduleLabel: '定时提醒',
          status: 'warn',
          reply: '格式示例：/remind 10m 站会 | /remind 21:30 吃药 | /remind 2026-12-22 09:00 交作业',
        };
      }
      if (parsed.error) {
        return {
          module: 'remind',
          moduleLabel: '定时提醒',
          status: 'warn',
          reply: parsed.error,
        };
      }
      const item = this.scheduler.add({
        dueAt: parsed.dueAt,
        content: parsed.content,
        groupId: groupId || null,
        userId,
      });
      return {
        module: 'remind',
        moduleLabel: '定时提醒',
        reply: `已创建提醒 [${item.id}]，将于 ${formatTime(item.dueAt)} 提醒：${item.content}`,
      };
    }

    if (matched.type === 'kw') {
      this.store.bumpStat('commandCalls');
      const arg = matched.arg;
      if (!arg || arg === 'list') {
        const list = this.store.state.keywords;
        if (!list.length) {
          return { module: 'kw', moduleLabel: '群管关键词', reply: '当前暂无关键词回复规则。' };
        }
        const lines = list.map(
          (k) => `- ${k.trigger}（${k.matchType === 'exact' ? '精确' : '包含'}${k.enabled ? '' : '/停用'}）=> ${k.reply.slice(0, 40)}`,
        );
        return {
          module: 'kw',
          moduleLabel: '群管关键词',
          reply: `【关键词规则（${list.length}）】\n${lines.join('\n')}`,
        };
      }
      if (arg.startsWith('add ')) {
        const body = arg.slice(4).trim();
        const sep = body.indexOf('=>');
        if (sep <= 0) {
          return {
            module: 'kw',
            moduleLabel: '群管关键词',
            status: 'warn',
            reply: '格式：/kw add 触发词=>回复内容',
          };
        }
        const trigger = body.slice(0, sep).trim();
        const replyText = body.slice(sep + 2).trim();
        if (!trigger || !replyText) {
          return {
            module: 'kw',
            moduleLabel: '群管关键词',
            status: 'warn',
            reply: '触发词和回复内容不能为空。',
          };
        }
        const item = {
          id: `kw-${Date.now().toString(36)}`,
          trigger,
          matchType: 'contains',
          reply: replyText,
          enabled: true,
          hits: 0,
          createdAt: new Date().toISOString(),
        };
        this.store.state.keywords.push(item);
        this.store.save();
        return {
          module: 'kw',
          moduleLabel: '群管关键词',
          reply: `已添加关键词「${trigger}」。`,
        };
      }
      if (arg.startsWith('del ')) {
        const trigger = arg.slice(4).trim();
        const idx = this.store.state.keywords.findIndex((k) => k.trigger === trigger || k.id === trigger);
        if (idx === -1) {
          return {
            module: 'kw',
            moduleLabel: '群管关键词',
            status: 'warn',
            reply: `未找到关键词：${trigger}`,
          };
        }
        const [removed] = this.store.state.keywords.splice(idx, 1);
        this.store.save();
        return {
          module: 'kw',
          moduleLabel: '群管关键词',
          reply: `已删除关键词「${removed.trigger}」。`,
        };
      }
      return {
        module: 'kw',
        moduleLabel: '群管关键词',
        status: 'warn',
        reply: '支持指令：/kw list、/kw add 触发词=>回复、/kw del 触发词',
      };
    }

    if (matched.type === 'keyword') {
      matched.keyword.hits = (matched.keyword.hits || 0) + 1;
      this.store.bumpStat('keywordHits');
      return {
        module: 'keyword',
        moduleLabel: '关键词回复',
        reply: matched.keyword.reply,
      };
    }

    return { module: 'unknown', moduleLabel: '未识别', status: 'warn', reply: '暂不支持该指令，发送 /help 查看菜单。' };
  }
}

module.exports = { BotEngine, extractPlainText };
