'use strict';
// WhatsApp Web for daily-agent's message hub (#174).
//
// A small daemon on the Mac that keeps one WhatsApp Web session (a linked
// device) open and serves it to daily-agent on 127.0.0.1 only:
//
//   GET  /status                      -> { ready, me }
//   POST /fetch { numbers, since, limit } -> { messages: [...] }
//   POST /send  { to, text }          -> { id, chat, timestamp }
//   POST /chats { since, limit }      -> { chats: [...] }   (#180, #181)
//   POST /chat  { chat, limit }       -> { name, messages: [...] }
//
// Every request needs `Authorization: Bearer <DAILY_AGENT_WHATSAPP_TOKEN>`,
// so another program on the Mac can't send as you. Only chats with the
// numbers daily-agent asks about are read.
//
//   node server.js --login   show the QR code, wait for the scan, then exit
//   node server.js           run the daemon (launchd keeps it up)
//
// The session is kept in ~/.local/state/daily-agent/whatsapp (LocalAuth), so
// the QR code is scanned once.

const http = require('http');
const os = require('os');
const path = require('path');
const { Client, LocalAuth, MessageMedia } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');

const LOGIN = process.argv.includes('--login');
const PORT = Number(process.env.DAILY_AGENT_WHATSAPP_PORT || 8790);
const TOKEN = process.env.DAILY_AGENT_WHATSAPP_TOKEN || '';
const DATA = process.env.DAILY_AGENT_WHATSAPP_DATA ||
  path.join(os.homedir(), '.local', 'state', 'daily-agent', 'whatsapp');
const MAX_BODY = 8 * 1024 * 1024; // a resume PDF, base64 (#186)
const ACK_WAIT_MS = 20000;

if (!LOGIN && !TOKEN) {
  console.error('Set DAILY_AGENT_WHATSAPP_TOKEN (daily-agent messages connect whatsapp does).');
  process.exit(1);
}

const stamp = () => `[${new Date().toISOString()}]`;
const client = new Client({
  authStrategy: new LocalAuth({ dataPath: DATA }),
  puppeteer: { headless: true, args: ['--no-sandbox'] },
});
let ready = false;
let me = '';

client.on('qr', (qr) => {
  if (LOGIN) {
    console.log('Scan this with WhatsApp → Settings → Linked devices → Link a device:');
    qrcode.generate(qr, { small: true });
  } else {
    console.error(stamp(), 'Not logged in: run `daily-agent messages connect whatsapp`.');
  }
});
function markReady(how) {
  if (ready) return;
  ready = true;
  me = (client.info && client.info.wid && client.info.wid.user) || '';
  console.log(stamp(), `WhatsApp ready as ${me} (${how})`);
  if (LOGIN) {
    // Give the session a moment to be written, then stop.
    setTimeout(() => client.destroy().then(() => process.exit(0)), 3000);
  }
}
client.on('ready', () => markReady('ready event'));
// WhatsApp Web updates sometimes stop whatsapp-web.js from firing 'ready'
// even though the session works (seen with 1.34.8, 2026-11). Once
// authenticated, the connection state says when it's usable.
client.on('authenticated', async () => {
  console.log(stamp(), 'authenticated');
  for (let i = 0; i < 60 && !ready; i++) {
    await new Promise((r) => setTimeout(r, 3000));
    try {
      if ((await client.getState()) === 'CONNECTED') markReady('connected state');
    } catch {
      // the page is still loading
    }
  }
});
client.on('disconnected', (reason) => {
  ready = false;
  console.error(stamp(), 'Disconnected:', reason);
  process.exit(2); // launchd starts it again
});

// WhatsApp Web runs in a headless Chrome page. When that page reloads itself
// (a WhatsApp Web update) or Chrome drops it (the Mac slept), whatsapp-web.js
// keeps pointing at the old page and every call fails with "Attempted to use
// detached Frame" -- and no 'disconnected' event fires, so the daemon stayed
// broken until restarted by hand. Seeing one of these errors means the page
// is gone for good: exit and let launchd start a fresh one.
const DEAD_PAGE = /detached Frame|Execution context was destroyed|Target closed|Session closed|Protocol error.*(closed|detached)|page has been closed/i;
const isDeadPage = (e) => DEAD_PAGE.test(String((e && e.message) || e));
let restarting = false;
function restartForDeadPage(why) {
  if (restarting) return;
  restarting = true;
  ready = false;
  console.error(stamp(), 'WhatsApp Web page is gone, restarting:', why);
  // Let the reply in flight go out first.
  setTimeout(() => process.exit(3), 500); // launchd starts it again
}

// Catch a dead page before a request does: check every minute.
const WATCHDOG_MS = 60000;
const WATCHDOG_TIMEOUT_MS = 30000;
if (!LOGIN) {
  setInterval(async () => {
    if (!ready || restarting) return;
    try {
      await Promise.race([
        client.getState(),
        new Promise((_, reject) => setTimeout(() => reject(new Error('getState timed out')), WATCHDOG_TIMEOUT_MS)),
      ]);
    } catch (e) {
      if (isDeadPage(e)) restartForDeadPage(e.message);
      else console.error(stamp(), 'watchdog', e && e.message);
    }
  }, WATCHDOG_MS).unref();
}

const chatId = (number) => `${String(number).replace(/\D/g, '')}@c.us`;

// A linked device often holds only a chat's last message; WhatsApp Web's "get
// older messages from your phone" asks the phone for the rest (#200). The
// phone answers within seconds, and syncHistory says false once a chat's
// history is all here.
const HISTORY_WAIT_MS = 12000;

async function askForHistory(chats) {
  let asked = 0;
  for (const chat of chats) {
    try {
      if (await client.syncHistory(chat.id._serialized)) asked++;
    } catch (e) {
      console.error(stamp(), 'history', chat.id._serialized, e && e.message);
    }
  }
  if (asked) await new Promise((r) => setTimeout(r, HISTORY_WAIT_MS));
}

async function fetchMessages({ numbers = [], since = 0, limit = 50 }) {
  const out = [];
  const chats = [];
  for (const number of numbers) {
    try {
      chats.push([number, await client.getChatById(chatId(number))]);
    } catch {
      // no chat with this number
    }
  }
  // A first fetch (since = 0) wants the whole conversation, not just what
  // this device happens to have.
  if (!since) await askForHistory(chats.map(([, chat]) => chat));
  for (const [number, chat] of chats) {
    const messages = await chat.fetchMessages({ limit: Math.min(Number(limit) || 50, 200) });
    for (const m of messages) {
      if (since && m.timestamp * 1000 < since) continue;
      if (!m.body) continue; // media without a caption, calls, etc.
      out.push({
        id: m.id._serialized,
        chat: String(number).replace(/\D/g, ''),
        fromMe: m.fromMe,
        body: m.body,
        timestamp: m.timestamp,
      });
    }
  }
  return { messages: out };
}

// Recent chats (#180, #181): who, when, and a short preview, so the reader
// can pick one to import people from, or let Claude find job-search ones.
async function listChats({ since = 0, limit = 200 }) {
  const chats = await client.getChats();
  const out = [];
  for (const chat of chats) {
    const ts = (chat.timestamp || 0) * 1000;
    if (since && ts < since) continue;
    const last = chat.lastMessage;
    out.push({
      id: chat.id._serialized,
      number: chat.id.server === 'c.us' ? chat.id.user : '',
      name: chat.name || '',
      isGroup: !!chat.isGroup,
      timestamp: chat.timestamp || 0,
      lastFromMe: !!(last && last.fromMe),
      preview: last && last.body ? String(last.body).slice(0, 120) : '',
    });
    if (out.length >= Math.min(Number(limit) || 200, 500)) break;
  }
  return { chats: out };
}

// One chat's recent messages, with any shared contact cards (vCards).
async function readChat({ chat, limit = 100 }) {
  const c = await client.getChatById(String(chat));
  await askForHistory([c]);
  const messages = await c.fetchMessages({ limit: Math.min(Number(limit) || 100, 300) });
  return {
    name: c.name || '',
    isGroup: !!c.isGroup,
    messages: messages.map((m) => ({
      id: m.id._serialized,
      fromMe: m.fromMe,
      author: m.author || m.from || '',
      body: m.type === 'vcard' || m.type === 'multi_vcard' ? '' : m.body || '',
      vcards: m.type === 'vcard' ? [m.body] : m.type === 'multi_vcard' ? m.vCards || [] : [],
      timestamp: m.timestamp,
    })),
  };
}

// sendMessage resolves once the message is queued locally; wait until
// WhatsApp's servers have it (ack >= 1), or WhatsApp says it failed (-1).
//
// This polls the message instead of listening for 'message_ack': when
// whatsapp-web.js never fires 'ready' (the "connected state" start above),
// it never attaches its event listeners either, so no ack event ever came
// and every send "failed" after 20 s -- though it had gone out. The outbox
// then sent it again, three times in all (2026-12-01).
const ACK_POLL_MS = 1000;

async function currentAck(id) {
  try {
    const m = await client.getMessageById(id);
    return m ? m.ack : null;
  } catch (e) {
    if (isDeadPage(e)) throw e;
    return null;
  }
}

async function waitForAck(msg) {
  const id = msg.id._serialized;
  let ack = msg.ack || 0;
  const deadline = Date.now() + ACK_WAIT_MS;
  while (ack >= 0 && ack < 1 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, ACK_POLL_MS));
    const now = await currentAck(id);
    if (now !== null && now !== undefined) ack = now;
  }
  return ack;
}

async function send({ to, text, document }) {
  if (!to || !text) throw new Error('need to and text');
  // With a document (the resume, #186) the text goes as its caption.
  const msg = document
    ? await client.sendMessage(
        chatId(to),
        new MessageMedia(document.mimetype || 'application/pdf', document.data, document.filename || 'resume.pdf'),
        { caption: String(text), sendMediaAsDocument: true },
      )
    : await client.sendMessage(chatId(to), String(text));
  const ack = await waitForAck(msg);
  // Only a definite failure is an error: the outbox retries errors, and a
  // retry of a message that did go out sends it twice.
  if (ack < 0) throw new Error('WhatsApp rejected the message');
  // Still pending (the clock icon): it sits in WhatsApp Web's own queue and
  // goes out when the connection allows. Sending it again would duplicate it.
  if (ack < 1) console.error(stamp(), '/send', msg.id._serialized, 'not acked yet; left in WhatsApp\'s queue');
  return { id: msg.id._serialized, chat: String(to).replace(/\D/g, ''), timestamp: msg.timestamp, pending: ack < 1 };
}

function reply(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(body));
}

function readJson(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', (c) => {
      size += c.length;
      if (size > MAX_BODY) reject(new Error('too large'));
      else chunks.push(c);
    });
    req.on('end', () => {
      try {
        resolve(chunks.length ? JSON.parse(Buffer.concat(chunks).toString('utf8')) : {});
      } catch (e) {
        reject(e);
      }
    });
  });
}

if (!LOGIN) {
  http
    .createServer(async (req, res) => {
      if (req.headers.authorization !== `Bearer ${TOKEN}`) return reply(res, 401, { error: 'unauthorized' });
      try {
        if (req.method === 'GET' && req.url === '/status') return reply(res, 200, { ready, me });
        if (!ready || restarting) return reply(res, 503, { error: 'WhatsApp is still starting or logged out' });
        if (req.method === 'POST' && req.url === '/fetch') return reply(res, 200, await fetchMessages(await readJson(req)));
        if (req.method === 'POST' && req.url === '/send') return reply(res, 200, await send(await readJson(req)));
        if (req.method === 'POST' && req.url === '/chats') return reply(res, 200, await listChats(await readJson(req)));
        if (req.method === 'POST' && req.url === '/chat') return reply(res, 200, await readChat(await readJson(req)));
        return reply(res, 404, { error: 'not found' });
      } catch (e) {
        console.error(stamp(), req.url, e && e.message);
        if (isDeadPage(e)) {
          restartForDeadPage(e.message);
          return reply(res, 503, { error: 'WhatsApp was reconnecting; try again in half a minute' });
        }
        return reply(res, 500, { error: String((e && e.message) || e) });
      }
    })
    .listen(PORT, '127.0.0.1', () => console.log(stamp(), `listening on 127.0.0.1:${PORT}`));
}

client.initialize();
