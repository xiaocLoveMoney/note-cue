(() => {
  const $ = (id) => document.getElementById(id);

  function fmtTime(iso) {
    const d = new Date(iso);
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function escapeHtml(text) {
    return String(text || '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;');
  }

  function appendChat(role, metaText, content) {
    const feed = $('chat-feed');
    const empty = feed.querySelector('.empty-chat');
    if (empty) empty.remove();
    const el = document.createElement('div');
    el.className = `msg ${role === 'user' ? 'msg-user' : 'msg-bot'}`;
    el.innerHTML = `<div class="msg-meta">${escapeHtml(metaText)}</div><div>${escapeHtml(content)}</div>`;
    feed.appendChild(el);
    feed.scrollTop = feed.scrollHeight;
  }

  function renderLogs(logs) {
    const container = $('logs-list');
    if (!logs.length) {
      container.innerHTML = '<div class="empty-chat">暂无事件日志，在左侧发送一条测试消息即可看到记录。</div>';
      return;
    }
    container.innerHTML = logs
      .slice(0, 20)
      .map((item) => {
        const badgeClass =
          item.status === 'limited' ? 'pill-danger' : item.status === 'warn' ? 'pill-warn' : 'pill-ok';
        return `<div class="log-item">
          <div class="log-top">
            <span><span class="pill ${badgeClass}">${escapeHtml(item.module)}</span> <span class="mono">${escapeHtml(item.source)}</span></span>
            <span class="log-time">${fmtTime(item.timestamp)} · ${item.elapsedMs || 0}ms</span>
          </div>
          <div class="log-text"><strong>${escapeHtml(item.userId || '-')}</strong>：${escapeHtml(item.input)}</div>
          <div class="log-reply">→ ${escapeHtml(item.reply)}</div>
        </div>`;
      })
      .join('');
  }

  function renderKeywords(list) {
    const container = $('kw-list');
    if (!list.length) {
      container.innerHTML = '<div class="empty-chat">暂无关键词规则</div>';
      return;
    }
    container.innerHTML = list
      .map(
        (k) => `<div class="item-row">
          <div class="item-main">
            <strong>${escapeHtml(k.trigger)}</strong>
            <span class="pill pill-muted">${k.matchType === 'exact' ? '精确' : '包含'} · 命中 ${k.hits || 0}</span>
            <div class="item-sub">${escapeHtml(k.reply)}</div>
          </div>
          <button type="button" class="btn-del" data-del-kw="${escapeHtml(k.id)}">删除</button>
        </div>`,
      )
      .join('');

    container.querySelectorAll('[data-del-kw]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        await fetch(`/api/keywords/${encodeURIComponent(btn.dataset.delKw)}`, { method: 'DELETE' });
        await loadState();
      });
    });
  }

  function renderReminders(list) {
    const container = $('reminder-list');
    const pending = list.filter((r) => r.status === 'pending');
    if (!pending.length) {
      container.innerHTML = '<div class="empty-chat">暂无待触发提醒，试试发送 /remind 10m 站会</div>';
      return;
    }
    container.innerHTML = pending
      .map(
        (r) => `<div class="item-row">
          <div class="item-main">
            <strong>${escapeHtml(r.content)}</strong>
            <div class="item-sub mono">${escapeHtml(r.id)} · ${fmtTime(r.dueAt)} · 群 ${escapeHtml(r.groupId || '私聊')}</div>
          </div>
          <button type="button" class="btn-del" data-del-rm="${escapeHtml(r.id)}">删除</button>
        </div>`,
      )
      .join('');

    container.querySelectorAll('[data-del-rm]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        await fetch(`/api/reminders/${encodeURIComponent(btn.dataset.delRm)}`, { method: 'DELETE' });
        await loadState();
      });
    });
  }

  function applyState(data) {
    $('bot-name').textContent = data.config.botName;
    $('uptime-val').textContent = `${data.uptimeSeconds}s`;

    const wsBadge = $('ws-badge');
    if (data.ws.connectedClients > 0) {
      wsBadge.className = 'pill pill-ok';
      wsBadge.textContent = `反向 WS 已连接 (${data.ws.connectedClients})`;
    } else {
      wsBadge.className = 'pill pill-muted';
      wsBadge.textContent = '反向 WS 待接入';
    }

    const llmBadge = $('llm-badge');
    if (data.config.llmApiKeySet) {
      llmBadge.className = 'pill pill-ok';
      llmBadge.textContent = `AI · ${data.config.llmModel}`;
    } else {
      llmBadge.className = 'pill pill-warn';
      llmBadge.textContent = 'AI 未填密钥';
    }

    $('stat-messages').textContent = data.stats.totalMessages;
    $('stat-commands').textContent = data.stats.commandCalls;
    $('stat-keywords').textContent = data.keywords.filter((k) => k.enabled).length;
    $('stat-kw-hits').textContent = data.stats.keywordHits;
    $('stat-reminders').textContent = data.reminders.filter((r) => r.status === 'pending').length;
    $('stat-rm-done').textContent = data.stats.remindersTriggered;
    $('stat-limited').textContent = data.stats.rateLimited;
    $('limit-rule-note').textContent = `单人 ${data.config.rateLimitUserPerMinute}/min · 本群 ${data.config.rateLimitGroupPerMinute}/min`;

    renderLogs(data.logs);
    renderKeywords(data.keywords);
    renderReminders(data.reminders);

    $('cfg-bot-name').value = data.config.botName;
    $('cfg-llm-model').value = data.config.llmModel;
    $('cfg-llm-base').value = data.config.llmApiBaseUrl;
    $('cfg-ob-url').value = data.config.onebotHttpApiUrl;
    $('cfg-rl-user').value = data.config.rateLimitUserPerMinute;
    $('cfg-rl-group').value = data.config.rateLimitGroupPerMinute;
    $('cfg-rl-cd').value = data.config.rateLimitCooldownSeconds;
    $('cfg-welcome-enabled').checked = data.config.welcomeEnabled;
    $('cfg-welcome-tpl').value = data.config.welcomeTemplate;
  }

  async function loadState() {
    const resp = await fetch('/api/state');
    if (!resp.ok) return;
    const data = await resp.json();
    applyState(data);
  }

  async function sendSandbox({ eventType = 'message', text = '' }) {
    const groupId = $('sandbox-group').value.trim() || '10001';
    const userId = $('sandbox-user').value.trim() || '20001';
    const label = eventType === 'group_increase' ? `模拟成员 ${userId} 入群（群 ${groupId}）` : text;
    appendChat('user', `${eventType === 'group_increase' ? '入群事件' : '测试消息'} · ${userId}`, label);

    const resp = await fetch('/api/sandbox/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ eventType, text, groupId, userId }),
    });
    const res = await resp.json();
    if (res.handled && res.reply) {
      appendChat('bot', `Bot · ${res.module || 'reply'}`, res.reply);
    } else {
      appendChat('bot', 'Bot · 未触发', `未命中指令或关键词（reason: ${res.reason || 'unknown'}）`);
    }
    await loadState();
  }

  document.querySelectorAll('.tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.tab').forEach((t) => t.classList.remove('active'));
      document.querySelectorAll('.tab-body').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      $(`tab-${btn.dataset.tab}`).classList.add('active');
    });
  });

  document.querySelectorAll('.chip').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (btn.dataset.event === 'group_increase') {
        sendSandbox({ eventType: 'group_increase' });
      } else {
        sendSandbox({ text: btn.dataset.cmd });
      }
    });
  });

  $('sandbox-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const input = $('sandbox-input');
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    sendSandbox({ text });
  });

  $('kw-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const trigger = $('kw-trigger').value.trim();
    const reply = $('kw-reply').value.trim();
    const matchType = $('kw-match').value;
    if (!trigger || !reply) return;
    await fetch('/api/keywords', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ trigger, matchType, reply }),
    });
    $('kw-trigger').value = '';
    $('kw-reply').value = '';
    await loadState();
  });

  $('config-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const payload = {
      botName: $('cfg-bot-name').value,
      llmModel: $('cfg-llm-model').value,
      llmApiBaseUrl: $('cfg-llm-base').value,
      llmApiKey: $('cfg-llm-key').value || '__KEEP__',
      onebotHttpApiUrl: $('cfg-ob-url').value,
      onebotAccessToken: $('cfg-ob-token').value || '__KEEP__',
      rateLimitUserPerMinute: Number($('cfg-rl-user').value),
      rateLimitGroupPerMinute: Number($('cfg-rl-group').value),
      rateLimitCooldownSeconds: Number($('cfg-rl-cd').value),
      welcomeEnabled: $('cfg-welcome-enabled').checked,
      welcomeTemplate: $('cfg-welcome-tpl').value,
    };
    const resp = await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (resp.ok) {
      $('cfg-llm-key').value = '';
      $('cfg-ob-token').value = '';
      $('cfg-status').textContent = '已保存';
      setTimeout(() => {
        $('cfg-status').textContent = '';
      }, 2500);
      await loadState();
    }
  });

  $('refresh-btn').addEventListener('click', loadState);
  loadState();
})();
