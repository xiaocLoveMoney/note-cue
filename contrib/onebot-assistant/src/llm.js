'use strict';

class LLMClient {
  constructor(store) {
    this.store = store;
    this.contexts = new Map();
  }

  _contextKey(groupId, userId) {
    return groupId ? `g:${groupId}` : `u:${userId}`;
  }

  resetContext(groupId, userId) {
    const key = this._contextKey(groupId, userId);
    const existed = this.contexts.has(key);
    this.contexts.delete(key);
    return existed;
  }

  getContextLength(groupId, userId) {
    const key = this._contextKey(groupId, userId);
    return (this.contexts.get(key) || []).length;
  }

  async chat({ prompt, groupId, userId, systemPromptOverride }) {
    const cfg = this.store.state.config;
    if (!cfg.llmApiKey || !cfg.llmApiBaseUrl) {
      return {
        ok: false,
        configured: false,
        reply:
          '当前尚未配置 AI 接口密钥（LLM API Key），请先在管理台「AI 与限流设置」或 .env 中填入 OpenAI 兼容接口信息后重试。',
      };
    }

    const key = this._contextKey(groupId, userId);
    const history = this.contexts.get(key) || [];
    const maxTurns = Math.max(1, Number(cfg.contextMaxTurns) || 6);
    const messages = [
      { role: 'system', content: systemPromptOverride || cfg.llmSystemPrompt },
      ...history.slice(-maxTurns * 2),
      { role: 'user', content: prompt },
    ];

    const base = cfg.llmApiBaseUrl.replace(/\/+$/, '');
    const endpoint = base.endsWith('/chat/completions') ? base : `${base}/chat/completions`;

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20_000);
    try {
      const resp = await fetch(endpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${cfg.llmApiKey}`,
        },
        body: JSON.stringify({
          model: cfg.llmModel || 'deepseek-chat',
          messages,
          temperature: 0.6,
          max_tokens: 512,
        }),
        signal: controller.signal,
      });

      if (!resp.ok) {
        const body = await resp.text().catch(() => '');
        throw new Error(`HTTP ${resp.status}: ${body.slice(0, 120)}`);
      }
      const data = await resp.json();
      const content = data?.choices?.[0]?.message?.content?.trim();
      if (!content) {
        throw new Error('接口未返回有效文本内容');
      }

      if (!systemPromptOverride) {
        history.push({ role: 'user', content: prompt });
        history.push({ role: 'assistant', content });
        this.contexts.set(key, history.slice(-maxTurns * 2));
      }

      return { ok: true, configured: true, reply: content, model: cfg.llmModel };
    } catch (err) {
      return {
        ok: false,
        configured: true,
        reply: `AI 接口调用失败：${err.name === 'AbortError' ? '请求超时（20s）' : err.message}`,
      };
    } finally {
      clearTimeout(timer);
    }
  }
}

module.exports = { LLMClient };
