'use strict';

const dns = require('node:dns').promises;
const net = require('node:net');

function isPrivateIp(ip) {
  if (net.isIPv4(ip)) {
    const parts = ip.split('.').map(Number);
    if (parts[0] === 10 || parts[0] === 127 || parts[0] === 0) return true;
    if (parts[0] === 169 && parts[1] === 254) return true;
    if (parts[0] === 172 && parts[1] >= 16 && parts[1] <= 31) return true;
    if (parts[0] === 192 && parts[1] === 168) return true;
    if (parts[0] === 100 && parts[1] >= 64 && parts[1] <= 127) return true;
    return false;
  }
  if (net.isIPv6(ip)) {
    const lower = ip.toLowerCase();
    if (lower === '::1' || lower === '::') return true;
    if (lower.startsWith('fe80:') || lower.startsWith('fc') || lower.startsWith('fd')) return true;
    if (lower.startsWith('::ffff:')) {
      return isPrivateIp(lower.slice(7));
    }
  }
  return false;
}

async function assertSafeUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error('链接格式无效，请输入完整的 http:// 或 https:// 地址。');
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('仅支持 http:// 或 https:// 协议的网页摘要。');
  }
  const hostname = parsed.hostname.toLowerCase();
  if (hostname === 'localhost' || hostname.endsWith('.local')) {
    throw new Error('出于安全限制，不允许抓取本地或内网地址。');
  }
  if (net.isIP(hostname)) {
    if (isPrivateIp(hostname)) {
      throw new Error('出于安全限制，不允许抓取内网 IP 地址。');
    }
    return parsed;
  }
  const resolved = await dns.lookup(hostname, { all: true });
  if (!resolved.length) {
    throw new Error('域名无法解析。');
  }
  for (const entry of resolved) {
    if (isPrivateIp(entry.address)) {
      throw new Error('出于安全限制，域名解析到内网地址，已拒绝访问。');
    }
  }
  return parsed;
}

function decodeHtmlEntities(text) {
  return text
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'")
    .replace(/&#(\d+);/g, (_, num) => String.fromCharCode(Number(num)));
}

function extractHtmlContent(html) {
  const titleMatch = html.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
  const title = titleMatch ? decodeHtmlEntities(titleMatch[1].replace(/\s+/g, ' ').trim()) : '';

  const cleaned = html
    .replace(/<script[\s\S]*?<\/script>/gi, ' ')
    .replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<noscript[\s\S]*?<\/noscript>/gi, ' ')
    .replace(/<svg[\s\S]*?<\/svg>/gi, ' ')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<\/(p|div|li|h[1-6]|tr|br|section|article)>/gi, '\n')
    .replace(/<[^>]+>/g, ' ');

  const text = decodeHtmlEntities(cleaned)
    .split('\n')
    .map((line) => line.replace(/\s+/g, ' ').trim())
    .filter((line) => line.length >= 6)
    .join('\n');

  return { title, text: text.slice(0, 12_000) };
}

function extractiveSummary(text, maxSentences = 3) {
  const normalized = text.replace(/\r/g, '\n').replace(/[ \t]+/g, ' ').trim();
  if (!normalized) return '未提取到足够的正文文本。';
  if (normalized.length <= 220) return normalized;

  const chunks = normalized
    .split(/(?<=[。！？；\n])/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 12);

  if (chunks.length === 0) {
    return `${normalized.slice(0, 220)}…`;
  }

  const picked = [];
  const seen = new Set();
  for (const chunk of chunks) {
    const sig = chunk.slice(0, 20);
    if (seen.has(sig)) continue;
    seen.add(sig);
    picked.push(chunk);
    if (picked.length >= maxSentences) break;
  }
  const summary = picked.join('\n').trim();
  return summary.length > 360 ? `${summary.slice(0, 360)}…` : summary;
}

async function summarizeText({ text, title = '', llmClient, groupId, userId }) {
  const snippet = text.trim().slice(0, 4000);
  if (!snippet) {
    return { mode: 'empty', reply: '没有找到可用于摘要的文本内容。' };
  }

  if (llmClient && llmClient.store.state.config.llmApiKey) {
    const result = await llmClient.chat({
      prompt: `${title ? `标题：${title}\n` : ''}请用 3 条简洁要点总结以下内容，总字数不超过 220 字：\n\n${snippet}`,
      groupId,
      userId,
      systemPromptOverride: '你是文档与网页摘要助手，只依据提供的正文提取核心要点，不要编造信息。',
    });
    if (result.ok) {
      return {
        mode: 'llm',
        reply: `${title ? `《${title}》\n` : ''}${result.reply}\n（摘要模式：LLM ${result.model}）`,
      };
    }
  }

  const local = extractiveSummary(snippet, 3);
  return {
    mode: 'extractive',
    reply: `${title ? `《${title}》\n` : ''}${local}\n（摘要模式：本地提取，配置 LLM API Key 后可切换为智能总结）`,
  };
}

async function summarizeUrl({ url, llmClient, groupId, userId }) {
  const parsed = await assertSafeUrl(url);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 12_000);
  try {
    const resp = await fetch(parsed.href, {
      method: 'GET',
      redirect: 'manual',
      headers: {
        'User-Agent': 'onebot-assistant/0.1 (+self-hosted-group-bot)',
        Accept: 'text/html,text/plain;q=0.9,*/*;q=0.1',
      },
      signal: controller.signal,
    });
    if (resp.status >= 300 && resp.status < 400) {
      const loc = resp.headers.get('location');
      throw new Error(`目标页面发生跳转（${resp.status}${loc ? ` -> ${loc}` : ''}），请直接使用最终链接。`);
    }
    if (!resp.ok) {
      throw new Error(`网页抓取失败（HTTP ${resp.status}）。`);
    }
    const contentType = resp.headers.get('content-type') || '';
    const raw = (await resp.text()).slice(0, 200_000);
    const extracted = contentType.includes('text/plain')
      ? { title: parsed.hostname, text: raw.slice(0, 12_000) }
      : extractHtmlContent(raw);
    if (!extracted.text) {
      return { mode: 'empty', reply: `已访问 ${parsed.hostname}，但未提取到可读正文（可能是前端动态渲染页面）。` };
    }
    return await summarizeText({
      text: extracted.text,
      title: extracted.title || parsed.hostname,
      llmClient,
      groupId,
      userId,
    });
  } finally {
    clearTimeout(timer);
  }
}

module.exports = {
  isPrivateIp,
  assertSafeUrl,
  extractHtmlContent,
  extractiveSummary,
  summarizeText,
  summarizeUrl,
};
