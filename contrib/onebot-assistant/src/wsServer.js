'use strict';

const crypto = require('node:crypto');

const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';

function encodeFrame(opcode, payloadBuffer) {
  const len = payloadBuffer.length;
  let header;
  if (len < 126) {
    header = Buffer.alloc(2);
    header[0] = 0x80 | opcode;
    header[1] = len;
  } else if (len < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | opcode;
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x80 | opcode;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }
  return Buffer.concat([header, payloadBuffer]);
}

function tryDecodeFrame(buffer) {
  if (buffer.length < 2) return null;
  const first = buffer[0];
  const second = buffer[1];
  const opcode = first & 0x0f;
  const masked = (second & 0x80) !== 0;
  let payloadLen = second & 0x7f;
  let offset = 2;

  if (payloadLen === 126) {
    if (buffer.length < offset + 2) return null;
    payloadLen = buffer.readUInt16BE(offset);
    offset += 2;
  } else if (payloadLen === 127) {
    if (buffer.length < offset + 8) return null;
    const bigLen = buffer.readBigUInt64BE(offset);
    if (bigLen > BigInt(1024 * 1024)) {
      throw new Error('Frame too large');
    }
    payloadLen = Number(bigLen);
    offset += 8;
  }

  let maskKey = null;
  if (masked) {
    if (buffer.length < offset + 4) return null;
    maskKey = buffer.subarray(offset, offset + 4);
    offset += 4;
  }

  if (buffer.length < offset + payloadLen) return null;
  const payload = Buffer.from(buffer.subarray(offset, offset + payloadLen));
  if (masked && maskKey) {
    for (let i = 0; i < payload.length; i += 1) {
      payload[i] ^= maskKey[i % 4];
    }
  }
  return {
    frame: { opcode, payload },
    remaining: buffer.subarray(offset + payloadLen),
  };
}

class OneBotWSServer {
  constructor({ path, getToken, onMessage }) {
    this.path = path;
    this.getToken = getToken;
    this.onMessage = onMessage;
    this.clients = new Set();
    this.pendingCalls = new Map();
  }

  handleUpgrade(req, socket) {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    if (url.pathname !== this.path) {
      socket.write('HTTP/1.1 404 Not Found\r\n\r\n');
      socket.destroy();
      return;
    }

    const expectedToken = this.getToken();
    if (expectedToken) {
      const auth = String(req.headers.authorization || '');
      const queryToken = url.searchParams.get('access_token') || '';
      const valid = auth === `Bearer ${expectedToken}` || queryToken === expectedToken;
      if (!valid) {
        socket.write('HTTP/1.1 401 Unauthorized\r\n\r\n');
        socket.destroy();
        return;
      }
    }

    const key = req.headers['sec-websocket-key'];
    if (!key) {
      socket.write('HTTP/1.1 400 Bad Request\r\n\r\n');
      socket.destroy();
      return;
    }

    const accept = crypto
      .createHash('sha1')
      .update(key + WS_GUID)
      .digest('base64');

    socket.write(
      [
        'HTTP/1.1 101 Switching Protocols',
        'Upgrade: websocket',
        'Connection: Upgrade',
        `Sec-WebSocket-Accept: ${accept}`,
        '\r\n',
      ].join('\r\n'),
    );

    const client = {
      socket,
      selfId: String(req.headers['x-self-id'] || ''),
      connectedAt: new Date().toISOString(),
      sendJson(obj) {
        if (socket.destroyed) return false;
        const buf = Buffer.from(JSON.stringify(obj), 'utf8');
        socket.write(encodeFrame(0x1, buf));
        return true;
      },
    };

    this.clients.add(client);
    let recv = Buffer.alloc(0);

    socket.on('data', (chunk) => {
      recv = Buffer.concat([recv, chunk]);
      try {
        while (recv.length > 0) {
          const decoded = tryDecodeFrame(recv);
          if (!decoded) break;
          recv = decoded.remaining;
          const { opcode, payload } = decoded.frame;
          if (opcode === 0x8) {
            socket.write(encodeFrame(0x8, Buffer.alloc(0)));
            socket.end();
            break;
          }
          if (opcode === 0x9) {
            socket.write(encodeFrame(0xA, payload));
            continue;
          }
          if (opcode === 0x1) {
            const text = payload.toString('utf8');
            let data;
            try {
              data = JSON.parse(text);
            } catch {
              continue;
            }
            if (data?.self_id) client.selfId = String(data.self_id);
            if (data?.echo && this.pendingCalls.has(String(data.echo))) {
              const pending = this.pendingCalls.get(String(data.echo));
              this.pendingCalls.delete(String(data.echo));
              clearTimeout(pending.timer);
              pending.resolve(data);
              continue;
            }
            Promise.resolve(this.onMessage(data, client)).catch(() => {});
          }
        }
      } catch {
        socket.destroy();
      }
    });

    const cleanup = () => {
      this.clients.delete(client);
    };
    socket.on('close', cleanup);
    socket.on('error', cleanup);
  }

  sendAction(action, params) {
    let delivered = false;
    const payload = {
      action,
      params,
      echo: `oa-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    };
    for (const client of this.clients) {
      if (client.sendJson(payload)) delivered = true;
    }
    return delivered;
  }

  callAction(action, params = {}, timeoutMs = 8000) {
    const client = [...this.clients][0];
    if (!client) {
      return Promise.reject(new Error('当前没有已连接的 OneBot 客户端'));
    }
    const echo = `rpc-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pendingCalls.delete(echo);
        reject(new Error(`OneBot 调用 ${action} 超时`));
      }, timeoutMs);
      if (timer.unref) timer.unref();
      this.pendingCalls.set(echo, { resolve, reject, timer });
      const ok = client.sendJson({ action, params, echo });
      if (!ok) {
        clearTimeout(timer);
        this.pendingCalls.delete(echo);
        reject(new Error('发送 OneBot 请求失败'));
      }
    });
  }

  status() {
    return {
      connectedClients: this.clients.size,
      clients: [...this.clients].map((c) => ({ selfId: c.selfId || '未知', connectedAt: c.connectedAt })),
    };
  }
}

module.exports = { OneBotWSServer, encodeFrame, tryDecodeFrame };
