'use strict';

class RateLimiter {
  constructor() {
    this.userHits = new Map();
    this.groupHits = new Map();
    this.userLast = new Map();
  }

  _prune(list, now, windowMs) {
    const cutoff = now - windowMs;
    while (list.length > 0 && list[0] <= cutoff) {
      list.shift();
    }
  }

  check({ userId, groupId, config, now = Date.now() }) {
    const windowMs = 60_000;
    const uKey = `${groupId || 'private'}:${userId}`;
    const userLimit = Math.max(1, Number(config.rateLimitUserPerMinute) || 6);
    const groupLimit = Math.max(1, Number(config.rateLimitGroupPerMinute) || 25);
    const cooldownMs = Math.max(0, Number(config.rateLimitCooldownSeconds) || 0) * 1000;

    const last = this.userLast.get(uKey) || 0;
    if (cooldownMs > 0 && now - last < cooldownMs) {
      const waitSec = Math.ceil((cooldownMs - (now - last)) / 1000);
      return {
        allowed: false,
        reason: `cooldown`,
        message: `触发频率过快，请 ${waitSec} 秒后再试。`,
      };
    }

    let uList = this.userHits.get(uKey);
    if (!uList) {
      uList = [];
      this.userHits.set(uKey, uList);
    }
    this._prune(uList, now, windowMs);
    if (uList.length >= userLimit) {
      return {
        allowed: false,
        reason: 'user_quota',
        message: `已达到单用户每分钟上限（${userLimit} 次），请稍后再试。`,
      };
    }

    if (groupId) {
      const gKey = String(groupId);
      let gList = this.groupHits.get(gKey);
      if (!gList) {
        gList = [];
        this.groupHits.set(gKey, gList);
      }
      this._prune(gList, now, windowMs);
      if (gList.length >= groupLimit) {
        return {
          allowed: false,
          reason: 'group_quota',
          message: `本群已达到每分钟调用上限（${groupLimit} 次），请稍后再试。`,
        };
      }
      gList.push(now);
    }

    uList.push(now);
    this.userLast.set(uKey, now);
    return { allowed: true };
  }
}

module.exports = { RateLimiter };
