'use strict';

const crypto = require('node:crypto');

const NOISE_ONLY_RE = /^(收到|好的|好|ok|okay|嗯|嗯嗯|谢谢|感谢|哈哈+|呵呵+|赞|牛|666+|1|\+1|加油|辛苦了?|明白|了解|知道了?|[。，,.!?！？~～\s]+)$/i;
const DATE_HINT_RE = /(截止|截稿|截至|之前|前交|提交|报名|作业|考试|答辩|汇报|会议|开会|打卡|填表|填写|收集|通知|明天|后天|大后天|本周|下周|周[一二三四五六日天]|星期[一二三四五六日天]|\d{1,2}月\d{1,2}[日号]?|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[:：]\d{2}|deadline|ddl)/i;

function formatShanghaiTime(iso) {
  if (!iso) return '无明确截止日期';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(d);
  } catch {
    return d.toISOString();
  }
}

function formatRemaining(ms) {
  if (ms <= 0) return '已到截止时间';
  const totalHours = Math.floor(ms / 3_600_000);
  const days = Math.floor(totalHours / 24);
  const hours = totalHours % 24;
  if (days >= 1) {
    return hours > 0 ? `${days} 天 ${hours} 小时` : `${days} 天`;
  }
  const mins = Math.max(1, Math.floor(ms / 60_000));
  return totalHours >= 1 ? `${totalHours} 小时` : `${mins} 分钟`;
}

function getShanghaiNowString(now = new Date()) {
  try {
    return new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      weekday: 'long',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(now);
  } catch {
    return now.toISOString();
  }
}

function isLikelyNoise(text) {
  const clean = String(text || '').trim();
  if (!clean) return true;
  if (DATE_HINT_RE.test(clean)) return false;
  if (clean.length < 6) return true;
  if (NOISE_ONLY_RE.test(clean)) return true;
  return false;
}

const DUPLICATE_WINDOW_MS = 7 * 86_400_000;
const DUPLICATE_SIMILARITY = 0.7;
const FINAL_REMINDER_MS = 3 * 3_600_000;
const FINAL_REMINDER_MIN_GAP_MS = 2 * 3_600_000;
// 数字、星期、时段或「取消/延期」等不同，视为通知有更新，不能当重复过滤
const KEY_FACT_RE = /\d+|(?:周|星期)[一二三四五六日天]|今天|明天|后天|上午|中午|下午|晚上|取消|延期|推迟|延长|提前|改为|改到|更正|更新/g;

const ITEM_ID_RE = /tk-[a-z0-9]+-[a-z0-9]+/i;
const ACK_RE = /^(?:我)?(?:已经|已|都)?(?:收到|知道|好的?|ok|okay|嗯+|了解|明白|完成|搞定|弄好|弄完|做完|做好|办完|交|填|填完|填好|领|领完|不去|不参加|不用|不需要|不用提醒|不用催|别催|别提醒|停止|停止催办|停止提醒)(?:了|啦)?$/i;
const QUESTION_RE = /[?？]|吗|呢$|几点|多少|什么|哪|怎么|为什么|查一下|查找|帮我/;

const STOP_RE = /停止|取消提醒|(?:别|不用|不要|不必)再?(?:提醒|催)/;
const EXAM_HEADER = '【考试提醒】';
const EXAM_REMIND_HOUR = 8;

// 手动添加的考试日程：每天只报一次日期，回复「收到」不会让后面几天漏提醒
function isExam(item) {
  return item.groupId === 'manual';
}

function shanghaiDay(ms) {
  return Math.floor((ms + 8 * 3_600_000) / 86_400_000);
}

function formatExamLine(item, nowMs = Date.now()) {
  const ms = new Date(item.deadlineAt).getTime();
  const d = new Date(ms + 8 * 3_600_000);
  const left = shanghaiDay(ms) - shanghaiDay(nowMs);
  const when = left <= 0 ? '今天' : left === 1 ? '明天' : `还剩 ${left} 天`;
  return `${item.title}：${d.getUTCMonth() + 1}月${d.getUTCDate()}日 周${'日一二三四五六'[d.getUTCDay()]}（${when}）`;
}

function keyFacts(text) {
  return [...new Set(String(text || '').match(KEY_FACT_RE) || [])].sort().join('|');
}

function textSimilarity(a, b) {
  const bigrams = (text) => {
    const clean = String(text || '').replace(/[^\p{L}\p{N}]/gu, '').toLowerCase();
    const set = new Set();
    for (let i = 0; i < clean.length - 1; i += 1) set.add(clean.slice(i, i + 2));
    return set;
  };
  const x = bigrams(a);
  const y = bigrams(b);
  if (!x.size || !y.size) return 0;
  let common = 0;
  for (const g of x) if (y.has(g)) common += 1;
  return (2 * common) / (x.size + y.size);
}

function isSameNotice(item, { text, deadlineAt, nowMs }) {
  if (item.groupId === 'manual' || !['active', 'acked'].includes(item.status)) return false;
  if ((item.deadlineAt || null) !== (deadlineAt || null)) return false;
  if (nowMs - new Date(item.createdAt).getTime() > DUPLICATE_WINDOW_MS) return false;
  const stored = String(text).slice(0, 400);
  return (
    keyFacts(item.rawText) === keyFacts(stored) &&
    textSimilarity(item.rawText, stored) >= DUPLICATE_SIMILARITY
  );
}

function parseJsonObjectFromReply(raw) {
  const str = String(raw || '').trim();
  if (!str) return null;
  const fenced = str.match(/```(?:json)?\s*([\s\S]*?)```/i);
  const candidate = fenced ? fenced[1].trim() : str;
  const start = candidate.indexOf('{');
  const end = candidate.lastIndexOf('}');
  if (start === -1 || end === -1 || end <= start) return null;
  try {
    return JSON.parse(candidate.slice(start, end + 1));
  } catch {
    return null;
  }
}

function normalizeDeadlineIso(val) {
  if (!val || typeof val !== 'string') return null;
  const trimmed = val.trim();
  if (!trimmed || /^null$/i.test(trimmed)) return null;
  const hasTz = /[zZ]|[+-]\d{2}:?\d{2}$/.test(trimmed);
  let normalized = trimmed.replace(' ', 'T');
  if (/^\d{4}-\d{2}-\d{2}$/.test(normalized)) {
    normalized = `${normalized}T23:59:00+08:00`;
  } else if (!hasTz && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(normalized)) {
    normalized = normalized.length === 16 ? `${normalized}:00+08:00` : `${normalized}+08:00`;
  }
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
}

async function extractGroupNotice({ text, groupId, groupName, senderName, llmClient, now = new Date() }) {
  if (isLikelyNoise(text)) {
    return { relevant: false, reason: 'noise' };
  }

  const systemPrompt = [
    '你是一个专门负责从 QQ 群消息中提取「重要通知、任务、作业、报名、会议、活动或带截止日期事项」的助手。',
    `当前北京时间：${getShanghaiNowString(now)}（时区 +08:00）。`,
    '请判断用户发来的这条群消息是否属于需要收集并提醒主人的重要事项/通知/待办。闲聊、表情、附和、无实质内容的消息返回 relevant=false。',
    '请严格只输出一个 JSON 对象，不要输出任何额外解释或 markdown，格式如下：',
    '{"relevant": true/false, "title": "简短标题(<=28字)", "summary": "核心要点(<=120字)", "deadline": "YYYY-MM-DDTHH:mm:ss+08:00 或 null", "deadlineText": "原文中的时间表述或空字符串"}',
    '规则：',
    '1. 如果提到了明确或相对日期（如明天、本周五、12月25日前），请结合当前北京时间换算成准确的 +08:00 ISO 时间；若只说了日期没说具体几点，默认 23:59:00+08:00。',
    '2. 如果完全没有截止日期，deadline 填 null，但若是重要群公告/需要关注的任务，relevant 仍可为 true。',
  ].join('\n');

  const prompt = [
    `群：${groupName || groupId}`,
    `发送人：${senderName || '群成员'}`,
    `消息内容：${text}`,
  ].join('\n');

  const res = await llmClient.chat({
    prompt,
    groupId: null,
    userId: 'collector',
    systemPromptOverride: systemPrompt,
  });

  if (!res.ok) {
    return { relevant: false, reason: 'llm_error', error: res.reply };
  }

  const parsed = parseJsonObjectFromReply(res.reply);
  if (!parsed || typeof parsed.relevant !== 'boolean') {
    return { relevant: false, reason: 'parse_failed' };
  }
  if (!parsed.relevant) {
    return { relevant: false, reason: 'not_relevant' };
  }

  return {
    relevant: true,
    title: String(parsed.title || text.slice(0, 28)).trim().slice(0, 40),
    summary: String(parsed.summary || text.slice(0, 120)).trim().slice(0, 200),
    deadlineAt: normalizeDeadlineIso(parsed.deadline),
    deadlineText: String(parsed.deadlineText || '').trim().slice(0, 60),
  };
}

class DeadlineTracker {
  constructor({ store, llmClient, pushPrivate }) {
    this.store = store;
    this.llmClient = llmClient;
    this.pushPrivate = pushPrivate;
    this.timer = null;
    this.groupNameCache = new Map();
  }

  start(intervalMs = 60_000) {
    if (this.timer) return;
    this.timer = setInterval(() => {
      this.tick().catch(() => {});
    }, intervalMs);
    if (this.timer.unref) this.timer.unref();
  }

  stop() {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  setGroupName(groupId, name) {
    if (groupId && name) {
      this.groupNameCache.set(String(groupId), String(name));
    }
  }

  _isWatchedGroup(groupId) {
    const cfg = this.store.state.config;
    if (!groupId) return false;
    const gid = String(groupId);
    if (Array.isArray(cfg.disabledGroups) && cfg.disabledGroups.map(String).includes(gid)) {
      return false;
    }
    if (Array.isArray(cfg.watchGroups) && cfg.watchGroups.length > 0) {
      return cfg.watchGroups.map(String).includes(gid);
    }
    return true;
  }

  _hashMessage(groupId, text) {
    return crypto.createHash('sha1').update(`${groupId}:${String(text).trim()}`).digest('hex').slice(0, 12);
  }

  async processGroupMessage({ groupId, groupName = '', senderId = '', senderName = '', text, now = new Date() }) {
    const cfg = this.store.state.config;
    if (!cfg.collectorEnabled) {
      return { collected: false, reason: 'collector_disabled' };
    }
    if (!this._isWatchedGroup(groupId)) {
      return { collected: false, reason: 'group_not_watched' };
    }

    const cleanText = String(text || '').trim();
    if (isLikelyNoise(cleanText)) {
      return { collected: false, reason: 'noise' };
    }

    const msgHash = this._hashMessage(groupId, cleanText);
    const dup = this.store.state.trackedItems.find(
      (it) => it.msgHash === msgHash && it.status === 'active',
    );
    if (dup) {
      return { collected: false, reason: 'duplicate', item: dup };
    }

    const resolvedGroupName = groupName || this.groupNameCache.get(String(groupId)) || '';
    const extracted = await extractGroupNotice({
      text: cleanText,
      groupId,
      groupName: resolvedGroupName,
      senderName,
      llmClient: this.llmClient,
      now,
    });

    if (!extracted.relevant) {
      return { collected: false, reason: extracted.reason || 'not_relevant' };
    }

    const sameTitleDup = this.store.state.trackedItems.find(
      (it) =>
        it.status === 'active' &&
        String(it.groupId) === String(groupId) &&
        it.title === extracted.title &&
        it.deadlineAt === extracted.deadlineAt,
    );
    if (sameTitleDup) {
      return { collected: false, reason: 'duplicate_title', item: sameTitleDup };
    }

    // 同一通知被转发到其他群、或换个说法重发：只保留第一条
    const similarDup = this.store.state.trackedItems.find((it) =>
      isSameNotice(it, { text: cleanText, deadlineAt: extracted.deadlineAt, nowMs: now.getTime() }),
    );
    if (similarDup) {
      this.store.addLog({
        source: 'collector',
        module: '重复通知过滤',
        eventType: 'collector.duplicate',
        groupId: String(groupId),
        userId: String(senderId || ''),
        input: extracted.title,
        reply: `与 ${similarDup.id} 重复，未推送`,
        status: 'ok',
        elapsedMs: 0,
      });
      return { collected: false, reason: 'duplicate_similar', item: similarDup };
    }

    const nowIso = now.toISOString();
    const item = {
      id: `tk-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      msgHash,
      groupId: String(groupId),
      groupName: resolvedGroupName,
      senderId: String(senderId || ''),
      senderName: String(senderName || ''),
      rawText: cleanText.slice(0, 400),
      title: extracted.title,
      summary: extracted.summary,
      deadlineAt: extracted.deadlineAt,
      deadlineText: extracted.deadlineText,
      status: 'active',
      initialNotifiedAt: null,
      lastRemindedAt: null,
      reminderCount: 0,
      ackedAt: null,
      ackMessage: null,
      createdAt: nowIso,
    };

    this.store.state.trackedItems.unshift(item);
    if (this.store.state.trackedItems.length > 200) {
      this.store.state.trackedItems.length = 200;
    }
    this.store.bumpStat('collectedItems');

    let delivered = false;
    if (cfg.notifyOnExtract !== false && cfg.targetUserId && typeof this.pushPrivate === 'function') {
      const deadlineLine = item.deadlineAt
        ? `${formatShanghaiTime(item.deadlineAt)}${item.deadlineText ? `（${item.deadlineText}）` : ''}`
        : '无明确截止日期';
      const msg = [
        '【群消息收集】',
        `来源群：${item.groupName || item.groupId}${item.senderName ? `（${item.senderName}）` : ''}`,
        `事项：${item.title}`,
        `要点：${item.summary}`,
        `截止：${deadlineLine}`,
        `编号：${item.id}`,
        item.deadlineAt
          ? `（将在截止前 ${cfg.remindBeforeDays || 3} 天起每日催办，引用本条回复「收到」即可停止）`
          : '（无明确截止日期，仅作通知不重复催办）',
      ].join('\n');

      const res = await this.pushPrivate(cfg.targetUserId, msg);
      delivered = Boolean(res?.delivered);
      item.initialNotifiedAt = nowIso;
      this.store.save();

      this.store.addLog({
        source: delivered ? `onebot-${res.channel}` : 'collector',
        module: '群消息收集',
        eventType: 'collector.notify',
        groupId: item.groupId,
        userId: String(cfg.targetUserId),
        input: item.title,
        reply: msg,
        status: delivered ? 'ok' : 'warn',
        elapsedMs: 0,
      });
    } else {
      this.store.addLog({
        source: 'collector',
        module: '群消息收集',
        eventType: 'collector.saved',
        groupId: item.groupId,
        userId: String(senderId || ''),
        input: item.title,
        reply: cfg.targetUserId ? '已入库（未开启即时推送）' : '已入库（尚未配置目标接收 QQ 号）',
        status: 'ok',
        elapsedMs: 0,
      });
    }

    return { collected: true, item, delivered };
  }

  addManual({ title, summary = '', deadlineAt, deadlineText = '', remindBeforeDays = null, groupName = '手动添加' }) {
    const nowIso = new Date().toISOString();
    const normalizedDeadline = normalizeDeadlineIso(deadlineAt);
    const item = {
      id: `tk-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      msgHash: this._hashMessage('manual', `${title}:${normalizedDeadline || ''}`),
      groupId: 'manual',
      groupName: String(groupName || '手动添加'),
      senderId: String(this.store.state.config.targetUserId || 'owner'),
      senderName: String(this.store.state.config.targetUserName || '主人'),
      rawText: String(summary || title).slice(0, 400),
      title: String(title || '').trim().slice(0, 40),
      summary: String(summary || title).trim().slice(0, 200),
      deadlineAt: normalizedDeadline,
      deadlineText: String(deadlineText || '').trim().slice(0, 60),
      remindBeforeDays: remindBeforeDays !== null && remindBeforeDays !== undefined
        ? Math.max(1, Math.min(60, Number(remindBeforeDays) || 3))
        : null,
      status: 'active',
      initialNotifiedAt: nowIso,
      lastRemindedAt: null,
      reminderCount: 0,
      ackedAt: null,
      ackMessage: null,
      createdAt: nowIso,
    };
    this.store.state.trackedItems.unshift(item);
    if (this.store.state.trackedItems.length > 200) {
      this.store.state.trackedItems.length = 200;
    }
    this.store.bumpStat('collectedItems');
    this.store.save();
    return item;
  }

  async tick(nowMs = Date.now()) {
    const cfg = this.store.state.config;
    if (!cfg.collectorEnabled) return [];

    const defaultRemindBeforeDays = Math.max(1, Number(cfg.remindBeforeDays) || 3);
    const intervalMs = Math.max(1, Number(cfg.remindIntervalHours) || 24) * 3_600_000;
    const initialGraceMs = Math.min(intervalMs, 12 * 3_600_000);
    const triggered = [];
    const dueExams = [];
    let dirty = false;

    for (const item of this.store.state.trackedItems) {
      if (item.status !== 'active' || !item.deadlineAt) continue;
      const deadlineMs = new Date(item.deadlineAt).getTime();
      if (Number.isNaN(deadlineMs)) continue;

      if (nowMs > deadlineMs + 86_400_000) {
        item.status = 'expired';
        dirty = true;
        continue;
      }

      const itemRemindBeforeMs =
        Math.max(1, Number(item.remindBeforeDays ?? defaultRemindBeforeDays) || defaultRemindBeforeDays) * 86_400_000;
      const remainingMs = deadlineMs - nowMs;
      if (isExam(item)) {
        const daysLeft = shanghaiDay(deadlineMs) - shanghaiDay(nowMs);
        const hour = new Date(nowMs + 8 * 3_600_000).getUTCHours();
        const remindedToday =
          item.lastRemindedAt && shanghaiDay(new Date(item.lastRemindedAt).getTime()) === shanghaiDay(nowMs);
        if (remainingMs > 0 && daysLeft * 86_400_000 <= itemRemindBeforeMs && hour >= EXAM_REMIND_HOUR && !remindedToday) {
          dueExams.push(item);
        }
        continue;
      }
      if (remainingMs <= 0 || remainingMs > itemRemindBeforeMs) continue;

      if (item.lastRemindedAt) {
        const sinceLast = nowMs - new Date(item.lastRemindedAt).getTime();
        if (sinceLast < intervalMs) continue;
      } else if (item.initialNotifiedAt) {
        const sinceInitial = nowMs - new Date(item.initialNotifiedAt).getTime();
        // 首次通知后 12 小时内不催办；当天截止的事项只在最后 3 小时补一次提醒
        const finalReminderDue =
          remainingMs <= FINAL_REMINDER_MS && sinceInitial >= FINAL_REMINDER_MIN_GAP_MS;
        if (sinceInitial < initialGraceMs && !finalReminderDue) continue;
      }

      if (!cfg.targetUserId || typeof this.pushPrivate !== 'function') continue;

      const msg = [
        `【截止临近催办】还剩 ${formatRemaining(remainingMs)}`,
        `事项：${item.title}`,
        `截止：${formatShanghaiTime(item.deadlineAt)}${item.deadlineText ? `（${item.deadlineText}）` : ''}`,
        `来源群：${item.groupName || item.groupId}`,
        `要点：${item.summary}`,
        `编号：${item.id}`,
        '（引用本条回复「收到」，即可停止提醒这一项）',
      ].join('\n');

      const res = await this.pushPrivate(cfg.targetUserId, msg);
      item.lastRemindedAt = new Date(nowMs).toISOString();
      item.reminderCount = (item.reminderCount || 0) + 1;
      dirty = true;
      triggered.push(item);

      this.store.bumpStat('deadlineRemindersSent');
      this.store.addLog({
        source: res?.delivered ? `onebot-${res.channel}` : 'collector',
        module: '截止催办',
        eventType: 'collector.remind',
        groupId: item.groupId,
        userId: String(cfg.targetUserId),
        input: `${item.title}（第 ${item.reminderCount} 次）`,
        reply: msg,
        status: res?.delivered ? 'ok' : 'warn',
        elapsedMs: 0,
      });
    }

    if (dueExams.length && cfg.targetUserId && typeof this.pushPrivate === 'function') {
      dueExams.sort((a, b) => new Date(a.deadlineAt) - new Date(b.deadlineAt));
      const msg = [EXAM_HEADER, ...dueExams.map((it) => formatExamLine(it, nowMs))].join('\n');
      const res = await this.pushPrivate(cfg.targetUserId, msg);
      for (const item of dueExams) {
        item.lastRemindedAt = new Date(nowMs).toISOString();
        item.reminderCount = (item.reminderCount || 0) + 1;
        triggered.push(item);
      }
      dirty = true;
      this.store.bumpStat('deadlineRemindersSent');
      this.store.addLog({
        source: res?.delivered ? `onebot-${res.channel}` : 'collector',
        module: '考试提醒',
        eventType: 'collector.remind',
        groupId: 'manual',
        userId: String(cfg.targetUserId),
        input: dueExams.map((it) => it.title).join('、'),
        reply: msg,
        status: res?.delivered ? 'ok' : 'warn',
        elapsedMs: 0,
      });
    }

    if (dirty) this.store.save();
    return triggered;
  }

  // 只在能确定指的是哪一项时才停止催办：写了编号、引用了某条通知，或对最近一条通知说「收到」之类
  handleTargetReply({ userId, text, quotedText = '', hasQuote = false, now = new Date() }) {
    const cfg = this.store.state.config;
    if (!cfg.targetUserId || String(userId) !== String(cfg.targetUserId)) {
      return { acked: false, items: [] };
    }

    const cleanText = String(text || '').trim();
    if (QUESTION_RE.test(cleanText)) return { acked: false, items: [] };

    const wantsStop = STOP_RE.test(cleanText);
    const active = this.listActive();
    if (wantsStop) {
      const named = active.filter((it) => isExam(it) && cleanText.includes(it.title.replace(/考试$/, '')));
      if (named.length === 1) return this._ackOne(named[0], cleanText, now);
      if (named.length > 1) return this._askWhich(named);
    }

    const typedId = cleanText.match(ITEM_ID_RE)?.[0];
    const targetId = typedId || quotedText.match(ITEM_ID_RE)?.[0];
    if (!targetId && quotedText.includes(EXAM_HEADER)) {
      return this._replyToExams(active.filter((it) => isExam(it) && quotedText.includes(it.title)), wantsStop, cleanText, now);
    }
    if (targetId) {
      const target = this.store.state.trackedItems.find(
        (it) => it.id.toLowerCase() === targetId.toLowerCase(),
      );
      if (!target) return { acked: false, items: [], reply: `没有找到编号 ${targetId}，提醒没有变化。` };
      if (target.status !== 'active') {
        return { acked: false, items: [], reply: `「${target.title}」之前就已经停止提醒了，其他提醒没有变化。` };
      }
      if (isExam(target) && !typedId) return this._replyToExams([target], wantsStop, cleanText, now);
      return this._ackOne(target, cleanText, now);
    }

    if (hasQuote || !ACK_RE.test(cleanText.replace(/[\s\p{P}~～]/gu, ''))) {
      return { acked: false, items: [] };
    }

    const nowMs = now.getTime();
    const pushedAt = (it) =>
      Math.max(
        it.lastRemindedAt ? new Date(it.lastRemindedAt).getTime() : 0,
        it.initialNotifiedAt && !isExam(it) ? new Date(it.initialNotifiedAt).getTime() : 0,
      );
    const recent = active
      .filter((it) => pushedAt(it) > nowMs - 86_400_000)
      .sort((a, b) => pushedAt(b) - pushedAt(a));
    if (!recent.length) return { acked: false, items: [] };

    const latest = recent.filter((it) => pushedAt(it) === pushedAt(recent[0]));
    if (latest.every(isExam)) return this._replyToExams(latest, wantsStop, cleanText, now);
    if (latest.length > 1) return this._askWhich(latest);
    return this._ackOne(latest[0], cleanText, now);
  }

  _replyToExams(exams, wantsStop, text, now) {
    if (!exams.length) return { acked: false, items: [], reply: '这场考试的提醒已经停止了，其他提醒没有变化。' };
    if (!wantsStop) return { acked: false, items: [], reply: '好的，明天再提醒你。' };
    return exams.length === 1 ? this._ackOne(exams[0], text, now) : this._askWhich(exams);
  }

  _askWhich(items) {
    return {
      acked: false,
      items: [],
      reply: [
        '不确定你指哪一件，先都保留：',
        ...items.map((it) => `- ${it.title}（${it.id}）`),
        '直接发对应的编号，就停止那一项。',
      ].join('\n'),
    };
  }

  _ackOne(item, text, now) {
    this._markAcked(item, text, now);
    return {
      acked: true,
      items: [item],
      reply: `好的，不再提醒「${item.title}」。其他提醒不受影响，发送 /tasks 可查看。`,
    };
  }

  _markAcked(item, ackMessage, now = new Date()) {
    item.status = 'acked';
    item.ackedAt = now.toISOString();
    item.ackMessage = String(ackMessage || '').slice(0, 120);
    this.store.bumpStat('deadlineAcked');
    this.store.save();
  }

  ackById(id, ackMessage = '控制台手动停止') {
    const item = this.store.state.trackedItems.find((it) => it.id === id);
    if (!item) return null;
    if (item.status !== 'acked') {
      this._markAcked(item, ackMessage);
    }
    return item;
  }

  removeById(id) {
    const idx = this.store.state.trackedItems.findIndex((it) => it.id === id);
    if (idx === -1) return false;
    this.store.state.trackedItems.splice(idx, 1);
    this.store.save();
    return true;
  }

  listActive() {
    return this.store.state.trackedItems.filter((it) => it.status === 'active');
  }
}

module.exports = {
  DeadlineTracker,
  isExam,
  formatExamLine,
  extractGroupNotice,
  isLikelyNoise,
  normalizeDeadlineIso,
  formatShanghaiTime,
};
