'use strict';

const fs = require('node:fs');
const path = require('node:path');

const DEFAULT_DATA_DIR = path.join(__dirname, '..', 'data');
const DEFAULT_STATE_FILE = path.join(DEFAULT_DATA_DIR, 'state.json');

function createDefaultState() {
  return {
    config: {
      botName: '群智助手',
      selfId: '0',
      onebotAccessToken: process.env.ONEBOT_ACCESS_TOKEN || '',
      onebotHttpApiUrl: process.env.ONEBOT_HTTP_API_URL || '',
      llmApiBaseUrl: process.env.LLM_API_BASE_URL || 'https://api.deepseek.com/v1',
      llmApiKey: process.env.LLM_API_KEY || '',
      llmModel: process.env.LLM_MODEL || 'deepseek-chat',
      llmSystemPrompt:
        '你是一个部署在个人好友小群里的简洁、友善、准确的中文助手，回答控制在 300 字以内。',
      welcomeEnabled: true,
      welcomeTemplate:
        '欢迎 {user_id} 加入本群！发送 /help 查看 AI 问答、网页摘要与定时提醒指令。',
      rateLimitUserPerMinute: 6,
      rateLimitGroupPerMinute: 25,
      rateLimitCooldownSeconds: 2,
      disabledGroups: [],
      contextMaxTurns: 6,
      silentGroupMode: false,
      collectorEnabled: false,
      targetUserId: '',
      targetUserName: '主人',
      remindBeforeDays: 3,
      remindIntervalHours: 24,
      notifyOnExtract: true,
      watchGroups: [],
    },
    keywords: [
      {
        id: 'kw-1',
        trigger: '帮助',
        matchType: 'exact',
        reply: '可用功能：/ai 提问、/sum 网址摘要、/remind 10m 提醒内容、/kw list 关键词、/status 运行状态。',
        enabled: true,
        hits: 0,
        createdAt: new Date().toISOString(),
      },
      {
        id: 'kw-2',
        trigger: '群规',
        matchType: 'contains',
        reply: '本群为小范围交流测试群：友善交流、勿刷屏、勿发广告与违规链接。',
        enabled: true,
        hits: 0,
        createdAt: new Date().toISOString(),
      },
    ],
    reminders: [],
    trackedItems: [],
    logs: [],
    stats: {
      date: todayKey(),
      totalMessages: 0,
      commandCalls: 0,
      aiCalls: 0,
      summaryCalls: 0,
      welcomeSent: 0,
      keywordHits: 0,
      remindersTriggered: 0,
      rateLimited: 0,
      collectedItems: 0,
      deadlineRemindersSent: 0,
      deadlineAcked: 0,
    },
  };
}

function todayKey() {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, '0');
  const d = String(now.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

function loadEnvFile(envPath) {
  if (!fs.existsSync(envPath)) return;
  const raw = fs.readFileSync(envPath, 'utf8');
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith('#')) continue;
    const eq = trimmed.indexOf('=');
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    let value = trimmed.slice(eq + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    if (process.env[key] === undefined) {
      process.env[key] = value;
    }
  }
}

function maskSecret(secret) {
  if (!secret) return '';
  if (secret.length <= 6) return '******';
  return `${secret.slice(0, 3)}****${secret.slice(-3)}`;
}

class StateStore {
  constructor(filePath = DEFAULT_STATE_FILE) {
    this.filePath = filePath;
    this.dir = path.dirname(filePath);
    this.state = this._load();
    this._ensureStatsDate();
  }

  _load() {
    const fallback = createDefaultState();
    try {
      if (!fs.existsSync(this.filePath)) {
        this._write(fallback);
        return fallback;
      }
      const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      return {
        config: { ...fallback.config, ...(parsed.config || {}) },
        keywords: Array.isArray(parsed.keywords) ? parsed.keywords : fallback.keywords,
        reminders: Array.isArray(parsed.reminders) ? parsed.reminders : [],
        trackedItems: Array.isArray(parsed.trackedItems) ? parsed.trackedItems.slice(0, 200) : [],
        logs: Array.isArray(parsed.logs) ? parsed.logs.slice(0, 200) : [],
        stats: { ...fallback.stats, ...(parsed.stats || {}) },
      };
    } catch {
      this._write(fallback);
      return fallback;
    }
  }

  _write(data) {
    fs.mkdirSync(this.dir, { recursive: true });
    const tmp = `${this.filePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(data, null, 2), 'utf8');
    fs.renameSync(tmp, this.filePath);
  }

  _ensureStatsDate() {
    const current = todayKey();
    if (this.state.stats.date !== current) {
      this.state.stats = {
        date: current,
        totalMessages: 0,
        commandCalls: 0,
        aiCalls: 0,
        summaryCalls: 0,
        welcomeSent: 0,
        keywordHits: 0,
        remindersTriggered: 0,
        rateLimited: 0,
        collectedItems: 0,
        deadlineRemindersSent: 0,
        deadlineAcked: 0,
      };
    }
  }

  save() {
    this._write(this.state);
  }

  bumpStat(field, delta = 1) {
    this._ensureStatsDate();
    this.state.stats[field] = (this.state.stats[field] || 0) + delta;
    this.save();
  }

  addLog(entry) {
    const record = {
      id: `log-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      timestamp: new Date().toISOString(),
      ...entry,
    };
    this.state.logs.unshift(record);
    if (this.state.logs.length > 200) {
      this.state.logs.length = 200;
    }
    this.save();
    return record;
  }

  getPublicConfig() {
    const c = this.state.config;
    return {
      botName: c.botName,
      selfId: c.selfId,
      onebotAccessTokenSet: Boolean(c.onebotAccessToken),
      onebotAccessTokenMasked: maskSecret(c.onebotAccessToken),
      onebotHttpApiUrl: c.onebotHttpApiUrl,
      llmApiBaseUrl: c.llmApiBaseUrl,
      llmApiKeySet: Boolean(c.llmApiKey),
      llmApiKeyMasked: maskSecret(c.llmApiKey),
      llmModel: c.llmModel,
      llmSystemPrompt: c.llmSystemPrompt,
      welcomeEnabled: c.welcomeEnabled,
      welcomeTemplate: c.welcomeTemplate,
      rateLimitUserPerMinute: c.rateLimitUserPerMinute,
      rateLimitGroupPerMinute: c.rateLimitGroupPerMinute,
      rateLimitCooldownSeconds: c.rateLimitCooldownSeconds,
      disabledGroups: c.disabledGroups,
      contextMaxTurns: c.contextMaxTurns,
      silentGroupMode: Boolean(c.silentGroupMode),
      collectorEnabled: Boolean(c.collectorEnabled),
      targetUserId: c.targetUserId || '',
      targetUserName: c.targetUserName || '主人',
      remindBeforeDays: Number(c.remindBeforeDays) || 3,
      remindIntervalHours: Number(c.remindIntervalHours) || 24,
      notifyOnExtract: c.notifyOnExtract !== false,
      watchGroups: Array.isArray(c.watchGroups) ? c.watchGroups : [],
    };
  }
}

module.exports = {
  StateStore,
  loadEnvFile,
  maskSecret,
  DEFAULT_STATE_FILE,
};
