'use strict';

const http = require('http');
const fs = require('fs');
const path = require('path');
const pino = require('pino');
const {
  default: makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestWaWebVersion,
  WAMessageStatus,
  Browsers
} = require('@whiskeysockets/baileys');

const PORT = Number(process.env.LUANYI_BAILEYS_PORT || 8766);
const DATA = process.env.APPDATA || process.cwd();
const ROOT = path.join(DATA, 'LuanyiBlast_Rebuild');
const AUTH = path.join(ROOT, 'baileys_auth');
const LOG_FILE = path.join(ROOT, 'baileys_service.log');
const DELIVERY_FILE = path.join(ROOT, 'delivery_status.json');

fs.mkdirSync(AUTH, { recursive: true });

const logger = pino({ level: 'info' }, pino.destination(LOG_FILE));
const sessions = new Map();
const connecting = new Map();
const sending = new Set();
const deliveryStates = new Map();
let deliverySequence = 0;
let versionPromise;

process.on('unhandledRejection', error => {
  logger.error(
    { error: details(error), stack: error?.stack },
    'Unhandled Baileys rejection; inspect session state before retrying'
  );
});

function details(err) {
  return [
    err?.message || String(err),
    err?.output?.statusCode ? `HTTP ${err.output.statusCode}` : '',
    err?.data ? `data=${JSON.stringify(err.data)}` : '',
    err?.output?.payload ? JSON.stringify(err.output.payload) : ''
  ].filter(Boolean).join(' | ');
}

function restrictionReason(err) {
  const status = err?.output?.statusCode || err?.statusCode;
  const text = [
    err?.message,
    err?.data ? JSON.stringify(err.data) : '',
    err?.output?.payload ? JSON.stringify(err.output.payload) : ''
  ].filter(Boolean).join(' ').toLowerCase();

  if (status === 403 || status === 429) {
    return `WhatsApp menolak sesi atau membatasi permintaan (HTTP ${status}).`;
  }
  if (/rate[-_ ]overlimit|too many requests|temporarily banned|account (?:is )?(?:banned|restricted)|spam.?limit/.test(text)) {
    return 'WhatsApp melaporkan pembatasan atau batas laju pada sesi.';
  }
  return null;
}

function publicSession(id) {
  const session = sessions.get(id);
  return {
    id,
    status: session?.status || 'DISCONNECTED',
    phone: session?.phone || '',
    qr: session?.qr || '',
    error: session?.error || ''
  };
}

function validAccountId(value) {
  const id = Number(value);
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

function accountAuthDir(id) {
  return path.join(AUTH, `account_${id}`);
}

try {
  const savedStates = JSON.parse(fs.readFileSync(DELIVERY_FILE, 'utf8'));
  if (Array.isArray(savedStates)) {
    for (const state of savedStates) {
      if (
        Number.isSafeInteger(state.account_id) &&
        typeof state.message_id === 'string' &&
        ['PENDING', 'SUCCESS', 'FAILED'].includes(state.status) &&
        Number.isSafeInteger(state.sequence)
      ) {
        deliveryStates.set(
          `${state.account_id}:${state.message_id}`,
          state
        );
        deliverySequence = Math.max(deliverySequence, state.sequence);
      }
    }
  }
} catch (error) {
  if (error.code !== 'ENOENT') {
    logger.error(
      { error: details(error) },
      'Gagal membaca cache status tanda centang'
    );
  }
}

function saveDeliveryStates() {
  const now = Date.now();
  for (const [key, state] of deliveryStates) {
    if (now - Date.parse(state.updated_at) > 30 * 24 * 60 * 60 * 1000) {
      deliveryStates.delete(key);
    }
  }
  while (deliveryStates.size > 50000) {
    deliveryStates.delete(deliveryStates.keys().next().value);
  }

  const tempFile = `${DELIVERY_FILE}.tmp`;
  fs.writeFileSync(
    tempFile,
    JSON.stringify([...deliveryStates.values()]),
    'utf8'
  );
  fs.renameSync(tempFile, DELIVERY_FILE);
}

function normalizedDeliveryStatus(status) {
  if (status === WAMessageStatus.ERROR) return 'FAILED';
  if (status === WAMessageStatus.PENDING) return 'PENDING';
  if (
    status === WAMessageStatus.SERVER_ACK ||
    status === WAMessageStatus.DELIVERY_ACK ||
    status === WAMessageStatus.READ ||
    status === WAMessageStatus.PLAYED
  ) {
    return 'SUCCESS';
  }
  return null;
}

function deliveryStatusDetail(status) {
  if (status === WAMessageStatus.ERROR) {
    return 'WhatsApp melaporkan pesan gagal.';
  }
  if (status === WAMessageStatus.SERVER_ACK) {
    return 'WhatsApp menerima pesan dari perangkat pengirim.';
  }
  if (status === WAMessageStatus.DELIVERY_ACK) {
    return 'Pesan terkirim ke perangkat penerima.';
  }
  if (status === WAMessageStatus.READ) {
    return 'Pesan sudah dibaca oleh penerima.';
  }
  if (status === WAMessageStatus.PLAYED) {
    return 'Pesan suara/video sudah diputar oleh penerima.';
  }
  return '';
}

function recordDeliveryStatus(accountId, key, status, detail = '') {
  if (!key?.id || key.fromMe === false) return;
  const normalized = normalizedDeliveryStatus(status);
  if (!normalized) return;

  const mapKey = `${accountId}:${key.id}`;
  const previous = deliveryStates.get(mapKey);
  if (previous?.status === 'SUCCESS' && normalized !== 'SUCCESS') return;
  if (previous?.status === 'FAILED' && normalized === 'PENDING') return;
  if (previous?.status === normalized && previous?.detail === detail) return;

  deliveryStates.set(mapKey, {
    sequence: ++deliverySequence,
    account_id: accountId,
    message_id: key.id,
    phone: String(key.remoteJid || '').split('@')[0].split(':')[0],
    status: normalized,
    detail,
    updated_at: new Date().toISOString()
  });

  try {
    saveDeliveryStates();
  } catch (error) {
    logger.error(
      { account: accountId, messageId: key.id, error: details(error) },
      'Gagal menyimpan cache status tanda centang'
    );
  }
}

function getAccountIds() {
  const ids = new Set(sessions.keys());
  for (const entry of fs.readdirSync(AUTH, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const match = /^account_(\d+)$/.exec(entry.name);
    if (!match) continue;
    const id = validAccountId(match[1]);
    if (id) ids.add(id);
  }
  return [...ids].sort((a, b) => a - b);
}

async function getVersion() {
  if (!versionPromise) {
    versionPromise = fetchLatestWaWebVersion().then(result => {
      if (!Array.isArray(result?.version)) {
        throw new Error('Versi WhatsApp Web tidak valid.');
      }
      logger.info({ version: result.version }, 'Versi WA Web diperoleh');
      return result.version;
    }).catch(err => {
      versionPromise = undefined;
      throw err;
    });
  }
  return versionPromise;
}

async function connect(id) {
  id = validAccountId(id);
  if (!id) throw new Error('ID perangkat tidak valid.');

  const current = sessions.get(id);
  if (current && ['CONNECTED', 'QR', 'CONNECTING'].includes(current.status)) {
    return publicSession(id);
  }
  if (connecting.has(id)) {
    await connecting.get(id);
    return publicSession(id);
  }

  const task = (async () => {
    const old = sessions.get(id);
    if (old?.retryTimer) clearTimeout(old.retryTimer);

    const session = {
      status: 'CONNECTING',
      phone: '',
      qr: '',
      error: '',
      isRegistered: false,
      socket: null,
      retryTimer: null,
      intentionalDisconnect: false
    };
    sessions.set(id, session);

    const authDir = accountAuthDir(id);
    fs.mkdirSync(authDir, { recursive: true });

    try {
      const version = await getVersion();
      const { state, saveCreds } = await useMultiFileAuthState(authDir);
      if (sessions.get(id) !== session) return publicSession(id);
      session.isRegistered = Boolean(state.creds.registered);

      const socket = makeWASocket({
        version,
        auth: state,
        printQRInTerminal: false,
        logger,
        browser: Browsers.windows('Chrome'),
        markOnlineOnConnect: false
      });
      session.socket = socket;
      socket.ev.on('creds.update', update => {
        session.isRegistered = Boolean(state.creds.registered);
        saveCreds(update);
      });
      socket.ev.on('messages.update', updates => {
        for (const item of updates || []) {
          if (item.key?.fromMe && item.update?.status !== undefined) {
            recordDeliveryStatus(
              id,
              item.key,
              item.update.status,
              deliveryStatusDetail(item.update.status)
            );
          }
        }
      });
      socket.ev.on('message-receipt.update', updates => {
        for (const item of updates || []) {
          if (!item.key?.fromMe) continue;
          const receipt = item.receipt || {};
          const status = receipt.playedTimestamp
            ? WAMessageStatus.PLAYED
            : receipt.readTimestamp
              ? WAMessageStatus.READ
              : receipt.receiptTimestamp
                ? WAMessageStatus.DELIVERY_ACK
                : undefined;
          if (status !== undefined) {
            recordDeliveryStatus(
              id,
              item.key,
              status,
              deliveryStatusDetail(status)
            );
          }
        }
      });
      socket.ev.on('connection.update', update => {
        if (sessions.get(id) !== session) return;
        if (update.qr) {
          session.qr = update.qr;
          session.status = 'QR';
          logger.info({ account: id }, 'QR tersedia');
        }
        if (update.connection === 'connecting') session.status = 'CONNECTING';
        if (update.connection === 'open') {
          session.status = 'CONNECTED';
          session.qr = '';
          session.phone = socket.user?.id?.split(':')[0]?.split('@')[0] || '';
          session.error = '';
          logger.info({ account: id }, 'Akun tersambung');
        }
        if (update.connection === 'close') {
          const err = update.lastDisconnect?.error;
          const code = err?.output?.statusCode;
          const restriction = restrictionReason(err);
          if (restriction) {
            session.status = 'RESTRICTED';
            session.intentionalDisconnect = true;
            session.error = `${restriction} Koneksi dihentikan; periksa status akun WhatsApp sebelum mencoba lagi.`;
          } else if (session.status !== 'RESTRICTED') {
            session.status = 'DISCONNECTED';
            session.error = `Koneksi terputus (${code || 'unknown'}): ${details(err)}`;
          }
          session.qr = '';
          logger.error({ account: id, error: session.error }, 'Koneksi terputus');

          if (code === DisconnectReason.loggedOut && !restriction) {
            fs.promises.rm(authDir, { recursive: true, force: true })
              .then(() => logger.info(
                { account: id }, 'Kredensial logout dihapus'
              ))
              .catch(cleanupError => logger.error(
                { account: id, error: details(cleanupError) },
                'Gagal menghapus kredensial logout'
              ));
          }

          if (
            !session.intentionalDisconnect &&
            session.status !== 'RESTRICTED' &&
            code !== DisconnectReason.loggedOut &&
            !session.retryTimer
          ) {
            session.retryTimer = setTimeout(() => {
              session.retryTimer = null;
              if (sessions.get(id) === session && session.status === 'DISCONNECTED') {
                sessions.delete(id);
                connect(id).catch(error => {
                  logger.error({ account: id, error: details(error) }, 'Reconnect gagal');
                });
              }
            }, 5000);
          }
        }
      });
      return publicSession(id);
    } catch (err) {
      session.status = 'DISCONNECTED';
      session.error = details(err);
      logger.error({ account: id, error: session.error }, 'Gagal memulai sesi');
      throw err;
    }
  })();

  connecting.set(id, task);
  try {
    return await task;
  } finally {
    if (connecting.get(id) === task) connecting.delete(id);
  }
}

async function addAccount() {
  const ids = getAccountIds();
  const id = ids.reduce((highest, current) => Math.max(highest, current), 0) + 1;
  if (!Number.isSafeInteger(id)) {
    throw new Error('Tidak dapat membuat ID perangkat baru.');
  }
  await connect(id);
  return { id };
}

async function requestPairingCode(accountId, value) {
  const id = validAccountId(accountId);
  const phone = String(value || '').replace(/\D/g, '');
  if (!id) throw new Error('ID perangkat tidak valid.');
  if (!/^[1-9]\d{8,14}$/.test(phone)) {
    throw new Error('Masukkan nomor WhatsApp internasional, misalnya 628123456789.');
  }

  let session = sessions.get(id);
  if (!session?.socket) {
    await connect(id);
    session = sessions.get(id);
  }
  if (!session?.socket) {
    throw new Error('Sesi WhatsApp belum siap. Coba lagi sebentar.');
  }
  if (session.isRegistered) {
    const error = new Error(
      'Perangkat ini sudah terdaftar. Putuskan perangkat terlebih dahulu untuk pairing ulang.'
    );
    error.statusCode = 409;
    throw error;
  }

  await session.socket.waitForSocketOpen();
  const code = await session.socket.requestPairingCode(phone);
  logger.info({ account: id }, 'Kode pairing berhasil diminta');
  return { id, code };
}

async function disconnectAccount(value) {
  const id = validAccountId(value);
  if (!id) throw new Error('ID perangkat tidak valid.');
  if (sending.has(id)) {
    throw new Error('Perangkat sedang mengirim; coba lagi setelah antrean selesai.');
  }

  const session = sessions.get(id);
  if (connecting.has(id)) {
    throw new Error('Perangkat sedang memulai koneksi; coba lagi sebentar.');
  }
  if (session) {
    session.intentionalDisconnect = true;
    if (session.retryTimer) {
      clearTimeout(session.retryTimer);
      session.retryTimer = null;
    }

    try {
      if (session.socket && session.status === 'CONNECTED') {
        await session.socket.logout();
      } else if (session.socket) {
        session.socket.end(new Error('Perangkat diputuskan oleh pengguna'));
      }
    } catch (err) {
      session.intentionalDisconnect = false;
      throw err;
    }
    sessions.delete(id);
  }

  await fs.promises.rm(accountAuthDir(id), { recursive: true, force: true });
  logger.info({ account: id }, 'Perangkat diputuskan dan kredensial pairing dihapus');
  return { ok: true, id };
}

function sendJson(res, status, value) {
  if (res.writableEnded) return;
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store'
  });
  res.end(JSON.stringify(value));
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let data = '';
    req.on('data', chunk => {
      data += chunk;
      if (data.length > 1024 * 1024) {
        reject(new Error('Request terlalu besar.'));
        req.destroy();
      }
    });
    req.on('end', () => {
      try {
        resolve(JSON.parse(data || '{}'));
      } catch {
        reject(new Error('JSON request tidak valid.'));
      }
    });
    req.on('error', reject);
  });
}

async function sendMessage(req, res) {
  const input = await readBody(req);
  const id = validAccountId(input.account_id);
  const session = sessions.get(id);
  const phone = String(input.phone || '').replace(/\D/g, '');
  const text = String(input.message || '').trim();

  if (!id) {
    return sendJson(res, 400, { ok: false, error: 'ID akun tidak valid.' });
  }
  if (!session?.socket || session.status !== 'CONNECTED') {
    return sendJson(res, 409, {
      ok: false,
      error: session?.status === 'RESTRICTED'
        ? 'Sesi dihentikan karena terdeteksi pembatasan WhatsApp.'
        : 'Akun belum terhubung.',
      stop_account: true
    });
  }
  if (sending.has(id)) {
    return sendJson(res, 409, { ok: false, error: 'Akun sedang mengirim.' });
  }
  if (!/^[1-9]\d{8,14}$/.test(phone) || !text) {
    return sendJson(res, 400, {
      ok: false,
      error: 'Nomor atau pesan tidak valid.',
      detail: 'Gunakan nomor internasional tanpa tanda baca dan isi pesan.'
    });
  }

  sending.add(id);
  try {
    const lookup = await session.socket.onWhatsApp(phone);
    const recipient = Array.isArray(lookup)
      ? lookup.find(item => item?.exists && item?.jid)
      : null;

    if (!recipient) {
      return sendJson(res, 422, {
        ok: false,
        error: 'Nomor tujuan tidak ditemukan di WhatsApp.'
      });
    }

    const result = await session.socket.sendMessage(recipient.jid, { text });
    const messageId = result?.key?.id;
    if (!messageId) {
      throw new Error('Baileys tidak mengembalikan ID pesan.');
    }

    recordDeliveryStatus(
      id,
      result.key,
      WAMessageStatus.PENDING,
      'Menunggu tanda centang WhatsApp.'
    );
    logger.info({ account: id, messageId }, 'Pesan diterima untuk dikirim');
    return sendJson(res, 200, { ok: true, message_id: messageId });
  } catch (err) {
    const error = details(err);
    const restriction = restrictionReason(err);
    if (restriction) {
      session.status = 'RESTRICTED';
      session.intentionalDisconnect = true;
      session.error = `${restriction} Koneksi dihentikan; periksa status akun WhatsApp sebelum mencoba lagi.`;
      logger.error(
        { account: id, error, stack: err?.stack },
        'Sesi dihentikan karena terdeteksi pembatasan WhatsApp'
      );
      if (session.socket) {
        session.socket.end(new Error('Sesi dihentikan setelah pembatasan WhatsApp'));
      }
      return sendJson(res, 403, {
        ok: false,
        error: 'Sesi dihentikan karena terdeteksi pembatasan WhatsApp.',
        detail: error,
        stop_account: true
      });
    }
    logger.error({ account: id, error, stack: err?.stack }, 'Pengiriman gagal');
    return sendJson(res, 502, {
      ok: false,
      error: 'Baileys gagal mengirim pesan.',
      detail: error,
      statusCode: err?.output?.statusCode || null
    });
  } finally {
    sending.delete(id);
  }
}

const server = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, `http://127.0.0.1:${PORT}`);
    if (req.method === 'GET' && url.pathname === '/health') {
      return sendJson(res, 200, { ok: true, service: 'Luanyi Rebuild', port: PORT });
    }
    if (req.method === 'GET' && url.pathname === '/sessions') {
      return sendJson(res, 200, getAccountIds().map(publicSession));
    }
    if (req.method === 'GET' && url.pathname === '/delivery-status') {
      const after = Math.max(
        0,
        Number.parseInt(url.searchParams.get('after') || '0', 10) || 0
      );
      return sendJson(res, 200, {
        sequence: deliverySequence,
        updates: [...deliveryStates.values()]
          .filter(state => state.sequence > after)
          .sort((a, b) => a.sequence - b.sequence)
      });
    }
    if (req.method === 'POST' && url.pathname === '/accounts') {
      try {
        return sendJson(res, 201, await addAccount());
      } catch (err) {
        return sendJson(res, 500, { ok: false, error: details(err) });
      }
    }
    if (req.method === 'POST' && url.pathname === '/connect') {
      try {
        const input = await readBody(req);
        return sendJson(res, 200, await connect(input.account_id));
      } catch (err) {
        return sendJson(res, 500, { ok: false, error: details(err) });
      }
    }
    if (req.method === 'POST' && url.pathname === '/pairing-code') {
      let input = {};
      try {
        input = await readBody(req);
        logger.info(
          { account: validAccountId(input.account_id) },
          'Permintaan endpoint kode pairing diterima'
        );
        const result = await requestPairingCode(
          input.account_id,
          input.phone
        );
        return sendJson(res, 200, { ok: true, ...result });
      } catch (err) {
        logger.error(
          {
            account: validAccountId(input.account_id),
            error: details(err),
            stack: err?.stack
          },
          'Permintaan kode pairing gagal'
        );
        const status = err.statusCode || (
          /nomor WhatsApp internasional|ID perangkat/.test(err.message)
            ? 400
            : 502
        );
        return sendJson(res, status, {
          ok: false,
          error: details(err)
        });
      }
    }
    if (req.method === 'POST' && url.pathname === '/disconnect') {
      try {
        const input = await readBody(req);
        return sendJson(res, 200, await disconnectAccount(input.account_id));
      } catch (err) {
        return sendJson(res, 409, { ok: false, error: details(err) });
      }
    }
    if (req.method === 'POST' && url.pathname === '/send') {
      return await sendMessage(req, res);
    }
    return sendJson(res, 404, { ok: false, error: 'Endpoint tidak ditemukan.' });
  } catch (err) {
    logger.error({ error: details(err), stack: err?.stack }, 'Request gagal');
    return sendJson(res, 500, { ok: false, error: details(err) });
  }
});

server.on('error', err => {
  logger.error({ error: err.message }, 'HTTP server error');
});

server.listen(PORT, '127.0.0.1', () => {
  logger.info({ port: PORT }, 'Service aktif');
  console.log(`Luanyi Baileys aktif di http://127.0.0.1:${PORT}`);
  console.log(`Log: ${LOG_FILE}`);
  for (const id of getAccountIds()) {
    connect(id).catch(error => {
      logger.error(
        { account: id, error: details(error) },
        'Reconnect saat startup gagal'
      );
    });
  }
});