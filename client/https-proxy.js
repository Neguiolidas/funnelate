#!/usr/bin/env node
// SSH ProxyCommand: stdio <-> plain HTTPS requests to http-bridge.py (TRANSPORT=https), for sandboxes that
// let HTTPS requests out and no WebSocket. The protocol is described at the top of http-bridge.py.
// Usage in ~/.ssh/config:  ProxyCommand node /path/to/https-proxy.js %h 443 /path/to/secret-path-file
// The path is read from a file, never from argv. Needs Node 18+.
// Honors HTTPS_PROXY (http:// proxies, with CONNECT) and NO_PROXY. If the proxy re-signs TLS, point
// NODE_EXTRA_CA_CERTS at its CA; verification is never turned off.
const fs = require('fs'), http = require('http'), https = require('https'), crypto = require('crypto');

const MAX_BODY = 1 << 20;          // same as the bridge
const HIGH = 2 << 20;              // stdin is paused above this much unsent data
const ANSWER_TIMEOUT = 45e3;       // silence on a request; the bridge answers within 20 s
const PROXY_TIMEOUT = 60e3;        // some proxies hold a CONNECT for a while before refusing it
const GIVE_UP = 100e3;             // no answer at all for this long; the bridge forgets a session after 120 s
const GIVE_UP_FIRST = 30e3;        // the same, before the session exists

class Fatal extends Error {}       // trying again would not help
const die = (msg, code) => { process.stderr.write(`https-proxy: ${msg}\n`); process.exit(code); };

const [host, port, pathFile] = process.argv.slice(2);
if (!host || !/^(443|8443|10000)$/.test(port || '') || !pathFile) die('usage: https-proxy.js HOST PORT PATH_FILE', 2);
let secret;
try { secret = fs.readFileSync(pathFile, 'utf8').trim().replace(/^\/+/, ''); } catch (e) { die(`cannot read the path file (${e.code})`, 2); }
if (!/^[A-Za-z0-9_-]{24,64}$/.test(secret)) die('the path file does not hold a funnelate path', 2);

// --- outbound proxy ---
function proxyFromEnv() {
  const v = process.env.https_proxy || process.env.HTTPS_PROXY;
  if (!v) return null;
  for (let n of (process.env.no_proxy || process.env.NO_PROXY || '').toLowerCase().split(/[\s,]+/)) {
    n = n.replace(/:\d+$/, '').replace(/^\*?\./, '');
    if (n && (n === '*' || host.toLowerCase() === n || host.toLowerCase().endsWith('.' + n))) return null;
  }
  let u;
  try { u = new URL(v.includes('://') ? v : 'http://' + v); } catch { die('HTTPS_PROXY is not a valid URL', 2); }
  if (u.protocol !== 'http:') die(`HTTPS_PROXY uses ${u.protocol}//, only http:// proxies are supported`, 2);
  return u;
}
const proxy = proxyFromEnv();

class Agent extends https.Agent {
  createConnection(options, done) {
    if (!proxy) return super.createConnection(options, done);
    const target = `${host}:${port}`, headers = { Host: target };
    if (proxy.username) {
      const auth = `${decodeURIComponent(proxy.username)}:${decodeURIComponent(proxy.password)}`;
      headers['Proxy-Authorization'] = 'Basic ' + Buffer.from(auth).toString('base64');
    }
    const req = http.request({
      host: proxy.hostname.replace(/^\[|\]$/g, ''), port: proxy.port || 80, method: 'CONNECT', path: target, headers, agent: false, timeout: PROXY_TIMEOUT,
    });
    req.on('connect', (res, socket) => {
      if (res.statusCode === 200) { socket.setTimeout(0); return done(null, super.createConnection({ ...options, socket })); }
      socket.destroy();
      const msg = `the proxy refused ${target} (HTTP ${res.statusCode})`;
      done([401, 403, 405, 407].includes(res.statusCode) ? new Fatal(msg) : new Error(msg));
    });
    req.on('timeout', () => req.destroy(new Error('the proxy did not answer')));
    req.on('error', done);
    req.end();
  }
}
// one connection for each direction, reused; the second slot on the way up is for /close
const upward = new Agent({ keepAlive: true, maxSockets: 2 }), downward = new Agent({ keepAlive: true, maxSockets: 1 });

// --- requests ---
const session = crypto.randomBytes(32).toString('base64url');
function post(agent, what, offset, body, timeout = ANSWER_TIMEOUT) {
  return new Promise((resolve, reject) => {
    const headers = { 'X-Funnelate-Session': session, 'Content-Type': 'application/octet-stream', 'Content-Length': body.length, 'User-Agent': 'funnelate' };
    if (offset !== null) headers['X-Funnelate-Offset'] = offset;
    const req = https.request({ host, port, method: 'POST', path: `/${secret}/${what}`, headers, agent, timeout }, (res) => {
      const parts = [];
      res.on('data', (d) => parts.push(d));
      res.on('error', reject);
      res.on('close', () => (res.complete ? resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(parts) }) : reject(new Error('answer cut short'))));
    });
    req.on('timeout', () => req.destroy(new Error('no answer')));
    req.on('error', reject);
    req.end(body);
  });
}

const BRIDGE_SAYS = {
  410: 'the session no longer exists (the bridge restarted, or had no contact for 2 minutes)',
  502: 'the bridge cannot reach the agent sshd',
  503: 'the bridge has no room for another session',
};
function check(r) {
  if (r.headers['x-funnelate'] !== '1') {        // something before the bridge answered
    const msg = `HTTP ${r.status}, not from the bridge`;
    if (r.status >= 500 || r.status === 408 || r.status === 429) throw new Error(msg);
    throw new Fatal(`${msg}: wrong secret path, or this machine was not set up with TRANSPORT=https`);
  }
  if (r.status !== 200) throw new Fatal(BRIDGE_SAYS[r.status] || `the bridge answered HTTP ${r.status}`);
  return r;
}

let lastAnswer = Date.now(), connected = false, over = false;
// Sends until there is an answer. Repeating is safe: the bridge recognizes what it already has by its offset.
async function call(agent, what, offset = null, body = Buffer.alloc(0)) {
  for (let delay = 100; ; delay = Math.min(delay * 2, 5000)) {
    try {
      const r = check(await post(agent, what, offset, body));
      lastAnswer = Date.now();
      return r;
    } catch (e) {
      if (e instanceof Fatal) throw e;
      if (/CERT|SELF_SIGNED|UNABLE_TO_/.test(e.code || '')) throw new Fatal(`TLS certificate not trusted (${e.code}). If an outbound proxy re-signs TLS, set NODE_EXTRA_CA_CERTS to its CA file`);
      if (Date.now() - lastAnswer > (connected ? GIVE_UP : GIVE_UP_FIRST)) throw new Fatal(`gave up: ${e.message}`);
      await new Promise((r) => setTimeout(r, delay));
    }
  }
}

// --- the two directions ---
const queue = [];
let queued = 0, ended = false, wake = () => {};
process.stdin.pause();
process.stdin.on('data', (d) => { queue.push(d); queued += d.length; if (queued > HIGH) process.stdin.pause(); wake(); });
process.stdin.on('end', () => { ended = true; wake(); });
process.stdin.on('error', () => { ended = true; wake(); });

async function upload() {            // true: ssh closed its side; false: the agent sshd takes no more
  for (let at = 0, body = Buffer.alloc(0); ;) {
    if (!body.length) {
      if (!queue.length) {
        if (ended) return true;
        await new Promise((r) => { wake = r; });
        continue;
      }
      const parts = [];
      let n = 0;
      while (queue.length && n + queue[0].length <= MAX_BODY) { n += queue[0].length; parts.push(queue.shift()); }
      body = Buffer.concat(parts);
      queued -= n;
      if (queued <= HIGH / 2 && !ended) process.stdin.resume();
    }
    const r = await call(upward, 'up', at, body);
    if (r.headers['x-funnelate-eof']) return false;
    const ack = Number(r.headers['x-funnelate-ack']);
    if (!(ack >= at && ack <= at + body.length)) throw new Fatal('the bridge lost count of the bytes sent');
    body = body.subarray(ack - at);
    at = ack;
  }
}

async function download() {          // returns when the agent sshd hung up and everything was written out
  for (let at = 0; ;) {
    const r = await call(downward, 'down', at);
    if (r.headers['x-funnelate-offset'] !== String(at)) throw new Fatal('the bridge lost count of the bytes received');
    if (r.body.length) {
      await new Promise((ok) => process.stdout.write(r.body, ok));
      at += r.body.length;           // acknowledged by the next request, once ssh has it
    } else if (r.headers['x-funnelate-eof']) return;
  }
}

async function finish(code, msg) {
  if (over) return;
  over = true;
  if (msg) process.stderr.write(`https-proxy: ${msg}\n`);
  setTimeout(() => process.exit(code), 3000);      // ssh waits for this process: do not hold it for long
  if (connected) await post(upward, 'close', null, Buffer.alloc(0)).catch(() => {});
  process.exit(code);
}
process.stdout.on('error', () => finish(0));
for (const s of ['SIGHUP', 'SIGINT', 'SIGTERM']) process.on(s, () => finish(0));

(async () => {
  await call(upward, 'open');
  connected = true;
  process.stdin.resume();
  const down = download();
  await Promise.race([down, upload().then((byUs) => byUs || down)]);
  await finish(0);
})().catch((e) => finish(1, e.message));
