'use strict';

function parseReminderSpec(spec, now = new Date()) {
  const trimmed = String(spec || '').trim();
  const relMatch = trimmed.match(/^(\d+)\s*(s|sec|秒|m|min|分|分钟|h|hr|小时|d|day|天)\s+([\s\S]+)$/i);
  if (relMatch) {
    const amount = Number(relMatch[1]);
    const unit = relMatch[2].toLowerCase();
    const content = relMatch[3].trim();
    if (!amount || amount <= 0 || !content) return null;

    let ms = 0;
    if (['s', 'sec', '秒'].includes(unit)) ms = amount * 1000;
    else if (['m', 'min', '分', '分钟'].includes(unit)) ms = amount * 60_000;
    else if (['h', 'hr', '小时'].includes(unit)) ms = amount * 3_600_000;
    else if (['d', 'day', '天'].includes(unit)) ms = amount * 86_400_000;

    return {
      dueAt: new Date(now.getTime() + ms).toISOString(),
      content,
    };
  }

  const absDateMatch = trimmed.match(/^(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})\s+([\s\S]+)$/);
  if (absDateMatch) {
    const target = new Date(`${absDateMatch[1]}T${absDateMatch[2].padStart(5, '0')}:00`);
    const content = absDateMatch[3].trim();
    if (Number.isNaN(target.getTime()) || !content) return null;
    if (target.getTime() <= now.getTime()) {
      return { error: '提醒时间必须晚于当前时间。' };
    }
    return { dueAt: target.toISOString(), content };
  }

  const absTimeMatch = trimmed.match(/^(\d{1,2}):(\d{2})\s+([\s\S]+)$/);
  if (absTimeMatch) {
    const hh = Number(absTimeMatch[1]);
    const mm = Number(absTimeMatch[2]);
    const content = absTimeMatch[3].trim();
    if (hh > 23 || mm > 59 || !content) return null;
    const target = new Date(now);
    target.setHours(hh, mm, 0, 0);
    if (target.getTime() <= now.getTime()) {
      target.setDate(target.getDate() + 1);
    }
    return { dueAt: target.toISOString(), content };
  }

  return null;
}

class ReminderScheduler {
  constructor(store, onTrigger) {
    this.store = store;
    this.onTrigger = onTrigger;
    this.timer = null;
  }

  start(intervalMs = 2000) {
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

  add({ dueAt, content, groupId = null, userId = 'console' }) {
    const item = {
      id: `rm-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 5)}`,
      dueAt,
      content: String(content).trim().slice(0, 200),
      groupId: groupId ? String(groupId) : null,
      userId: String(userId),
      status: 'pending',
      createdAt: new Date().toISOString(),
    };
    this.store.state.reminders.push(item);
    this.store.state.reminders.sort((a, b) => new Date(a.dueAt) - new Date(b.dueAt));
    this.store.save();
    return item;
  }

  remove(id, groupId = null) {
    const idx = this.store.state.reminders.findIndex(
      (item) => item.id === id && (!groupId || item.groupId === String(groupId)),
    );
    if (idx === -1) return false;
    this.store.state.reminders.splice(idx, 1);
    this.store.save();
    return true;
  }

  listPending(groupId = null) {
    return this.store.state.reminders.filter(
      (item) => item.status === 'pending' && (!groupId || item.groupId === String(groupId)),
    );
  }

  async tick(now = Date.now()) {
    const due = this.store.state.reminders.filter(
      (item) => item.status === 'pending' && new Date(item.dueAt).getTime() <= now,
    );
    if (!due.length) return [];

    for (const item of due) {
      item.status = 'triggered';
      item.triggeredAt = new Date(now).toISOString();
    }
    this.store.save();

    for (const item of due) {
      if (typeof this.onTrigger === 'function') {
        await this.onTrigger(item);
      }
    }
    return due;
  }
}

module.exports = { parseReminderSpec, ReminderScheduler };
