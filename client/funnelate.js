#!/usr/bin/env node
// The agent's side of FUNNELATE, from no keys to a checked login. Needs Node 18+ and an OpenSSH client 8.5+.
//   node funnelate.js                 what is done and what comes next; rewrites the ssh config if this folder moved
//   node funnelate.js reach HOST [PORT]   can this sandbox get to the machine? (PORT 443 unless given)
//   node funnelate.js request         creates the keys if there are none and prints what the owner has to run
//   node funnelate.js open            reads the owner's "funnelate1:..." line from stdin and writes the ssh config
//   node funnelate.js check           logs in and runs the first-login checklist
// Everything lives in ~/.funnelate (or FUNNELATE_DIR), folder 0700 and files 0600. Private keys and the secret
// path are never printed, and neither is the host name.
const fs = require('fs'), os = require('os'), path = require('path'), crypto = require('crypto');
const { spawnSync } = require('child_process');

const die = (msg) => { process.stderr.write(`funnelate: ${msg}\n`); process.exit(1); };
const say = (...lines) => process.stdout.write(lines.join('\n') + '\n');
const DIR = path.resolve(process.env.FUNNELATE_DIR || path.join(os.homedir(), '.funnelate'));
const at = (name) => path.join(DIR, name);
const KEY = at('id_ed25519'), SEAL = at('seal.key'), SECRET = at('path'), CONNECTION = at('connection.json'), CONFIG = at('config');
const has = (f) => fs.existsSync(f);
const run = (cmd, args, opts = {}) => spawnSync(cmd, args, { encoding: 'utf8', ...opts });
const HOST = /^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+$/, PORT = /^(443|8443|10000)$/;
const VERSION = JSON.parse(fs.readFileSync(path.join(__dirname, '.claude-plugin', 'plugin.json'), 'utf8')).version;
const me = `node ${JSON.stringify(__filename)}`;

function write(file, text) {             // whole or not at all
  const tmp = `${file}.new`;
  fs.rmSync(tmp, { force: true });       // left by a run that was killed
  fs.writeFileSync(tmp, text, { mode: 0o600, flag: 'wx' });
  fs.renameSync(tmp, file);
}

function folder() {
  for (let d = DIR; ; d = path.dirname(d)) {
    if (has(path.join(d, '.git'))) die(`${DIR} is inside a git repository (${d}), where keys end up committed. Set FUNNELATE_DIR to a folder outside it`);
    if (d === path.dirname(d)) break;
  }
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  const s = fs.lstatSync(DIR);
  if (!s.isDirectory() || s.uid !== process.getuid()) die(`${DIR} must be a folder of this user`);
  fs.chmodSync(DIR, 0o700);
  if (fs.statSync(DIR).mode & 0o077) die(`${DIR} cannot be made private (a shared or mounted folder?). Set FUNNELATE_DIR to a folder on this machine's own disk`);
}

function needSsh() {
  const v = run('ssh', ['-V']), m = /OpenSSH_(\d+)\.(\d+)/.exec(v.stderr || '');
  if (v.error || run('ssh-keygen', ['-?']).error) die('no OpenSSH client here. Install it with the system package manager (Debian/Ubuntu: openssh-client) and run this again');
  if (m && (+m[1] < 8 || (+m[1] === 8 && +m[2] < 5))) die(`OpenSSH ${m[1]}.${m[2]} is too old; 8.5 or newer is needed to pin the host key`);
}

// --- reach: the client of the HTTPS transport with a made-up path, so proxy, CA and NO_PROXY are exactly those of a real login ---
function reach(host, port = '443') {
  if (!HOST.test(host || '') || !PORT.test(port)) die('usage: funnelate.js reach HOST [443|8443|10000]');
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'funnelate-'));
  let err;
  try {
    fs.writeFileSync(path.join(tmp, 'path'), crypto.randomBytes(30).toString('base64url'), { mode: 0o600 });
    err = run(process.execPath, [path.join(__dirname, 'https-proxy.js'), host, port, path.join(tmp, 'path')], { input: '' }).stderr.trim().split('\n').pop();
  } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
  const answer = /HTTP (\d+), not from the bridge/.exec(err);
  if (/the proxy refused/.test(err)) die(`BLOCKED: this sandbox's network policy does not allow that host on port ${port}. Ask the owner to allow the exact host name. (${err})`);
  if (/certificate not trusted/.test(err)) die(`TLS: ${err}`);
  if (answer && answer[1] === '403') die('UNCLEAR: something answered HTTP 403. Some sandbox proxies refuse hosts this way. Ask the owner to check that the exact host name is allowed');
  if (answer) return say(`REACHED on port ${port}. (HTTP ${answer[1]} is a fine answer here: this was a made-up path.)`, `NEXT: ${me} request`);
  die(`NO ANSWER on port ${port}. ${port === '443' ? '' : 'Some sandboxes cut every port but 443 without saying so: try 443. '}If nothing is published there yet, this proves nothing. (${err})`);
}

// --- request: two key pairs, and the one command the owner runs ---
function request() {
  needSsh();
  folder();
  if (!has(KEY)) {
    const r = run('ssh-keygen', ['-q', '-t', 'ed25519', '-N', '', '-C', 'agent', '-f', KEY]);
    if (r.status !== 0) die(`ssh-keygen failed: ${r.stderr.trim()}`);
  }
  if (!has(SEAL)) write(SEAL, crypto.generateKeyPairSync('rsa', { modulusLength: 3072 }).privateKey.export({ type: 'pkcs8', format: 'pem' }));
  const ssh = run('ssh-keygen', ['-y', '-f', KEY]).stdout.trim().split(' ').slice(0, 2).join(' ') + ' agent';
  const seal = crypto.createPublicKey(fs.readFileSync(SEAL)).export({ type: 'spki', format: 'der' }).toString('base64');
  say('Everything below is public and can go in a chat.', '',
    '=== A. Only if funnelate is NOT installed on the machine yet: the owner runs this first', '',
    `sudo git clone -b v${VERSION} https://github.com/Neguiolidas/funnelate /opt/funnelate && cd /opt/funnelate && sudo bash install.sh`, '',
    'and pastes this when the installer asks for the agent\'s public key:', '', ssh, '',
    '=== B. Always: the owner runs this on the machine', '',
    `sudo git -C /opt/funnelate fetch -q origin tag v${VERSION} && sudo git -C /opt/funnelate checkout -q v${VERSION} && sudo bash /opt/funnelate/handoff.sh '${seal}' '${ssh}'`, '',
    'It puts funnelate\'s own scripts at release ' + VERSION + ', makes this the ONLY key that logs in to the agent account, and prints a line',
    'that starts with "funnelate1:" for the owner to send back. Whoever used that account with another key loses it.', '',
    `NEXT, with the owner's answer: ${me} open <<'EOF'`, 'funnelate1:...', 'EOF');
}

// --- open: the sealed line ---
function open() {
  if (!has(SEAL) || !has(KEY)) die(`there are no keys in ${DIR}. If this machine was replaced they are gone: start again with "request"`);
  folder();
  const line = /funnelate1:([A-Za-z0-9+/=\s]+)/.exec(fs.readFileSync(0, 'utf8'));
  if (!line) die('no "funnelate1:..." line on stdin');
  let text;
  const b64 = line[1].replace(/\s+/g, '');                    // a chat may have wrapped it
  for (const s of [b64, b64.slice(0, 512)]) {                 // 3072 bits = 512 characters; words typed after it are not part of it
    try { text = crypto.privateDecrypt({ key: fs.readFileSync(SEAL), padding: crypto.constants.RSA_PKCS1_OAEP_PADDING, oaepHash: 'sha256' }, Buffer.from(s, 'base64')).toString(); break; } catch { /* next */ }
  }
  if (!text) die('this line does not open with the seal key here: it was cut, or it was made for an earlier key. Run "request" and ask the owner for a new one');
  const [host, port, transport, user, fingerprint, secret, ...rest] = text.split(' ');
  if (rest.length || !HOST.test(host) || !PORT.test(port) || !/^(https|websocket)$/.test(transport) || !/^[a-z_][a-z0-9_-]{0,31}$/.test(user)
      || !/^SHA256:[A-Za-z0-9+/]{43}$/.test(fingerprint) || !/^\/[A-Za-z0-9_-]{24,64}$/.test(secret || '')) die('the line opened, but it does not hold what handoff.sh writes');
  write(SECRET, secret + '\n');
  write(CONNECTION, JSON.stringify({ host, port, transport, user, fingerprint }) + '\n');
  config();
  say(`Opened. Account ${user}, ${transport} transport, port ${port}, host key pinned.`, `NEXT: ${me} check`);
}

// --- the ssh config, with the clients of this folder; written again whenever they moved (a plugin update does that) ---
function config() {
  const c = JSON.parse(fs.readFileSync(CONNECTION, 'utf8'));
  const q = (p) => { if (/["$`\\\n]/.test(p)) die(`cannot use a path with quotes, $, \` or \\ in the ssh config: ${p}`); return `"${p.replace(/%/g, '%%')}"`; };
  const client = path.join(__dirname, c.transport === 'https' ? 'https-proxy.js' : 'ws-proxy.js');
  const text = ['# written by funnelate.js; changes here are lost', 'Host box', `  HostName ${c.host}`, `  User ${c.user}`, `  IdentityFile ${q(KEY)}`,
    '  IdentitiesOnly yes',
    `  ProxyCommand ${q(process.execPath)} ${q(client)} %h ${c.port} ${q(SECRET)}`,
    `  KnownHostsCommand /bin/sh ${q(path.join(__dirname, 'pin-hostkey.sh'))} ${c.fingerprint} %H %t %K %f`,
    '  StrictHostKeyChecking yes', '  UserKnownHostsFile /dev/null', '  GlobalKnownHostsFile /dev/null', '  UpdateHostKeys no',
    '  BatchMode yes', '  ServerAliveInterval 20', '  LogLevel ERROR', ''].join('\n');
  if (!has(CONFIG) || fs.readFileSync(CONFIG, 'utf8') !== text) write(CONFIG, text);
  return c;
}

// --- check ---
function check() {
  if (!has(CONNECTION) || !has(SECRET) || !has(KEY)) die('not connected yet: run this script with no arguments to see what is missing');
  needSsh();
  const c = config();
  if (c.transport === 'websocket' && typeof WebSocket !== 'function') die(`this machine uses the WebSocket transport, which needs Node 22 or newer (this is ${process.version})`);
  const ssh = (...a) => run('ssh', ['-F', CONFIG, ...a], { input: '', timeout: 150e3 });
  const first = ssh('box', 'id -un && id -Gn && if ! command -v sudo >/dev/null; then echo none; elif LC_ALL=C sudo -n -l >/dev/null 2>&1; then echo allowed; else echo refused; fi');
  if (first.status !== 0) {
    const why = first.stderr.trim() || 'no answer';
    const hint = /Permission denied/.test(why) ? 'The machine does not know this key. Run "request" and have the owner run handoff.sh.'
      : /Host key verification failed|No .* host key is known/.test(why) ? 'The machine did not show the pinned host key. Do not go around this: ask the owner whether funnelate was reinstalled, and then for a new line.'
      : /wrong secret path/.test(why) ? 'The path changed, or funnelate is not published. Ask the owner for a new line (handoff.sh).'
      : 'See "When the HTTPS client cannot connect" in docs/OPERATIONS.md.';
    die(`LOGIN FAILED: ${why}\n${hint}`);
  }
  const [user, groups, sudo] = first.stdout.trim().split('\n');
  const bad = [];
  const line = (ok, text) => { say(`${ok ? 'ok  ' : 'BAD '} ${text}`); if (!ok) bad.push(text); };
  line(user === c.user, `logged in as ${user}, and the host key is the pinned one`);
  line(groups.split(' ').every((g) => g === user || g === 'users'), `groups: ${groups}`);
  line(sudo === 'refused' || sudo === 'none', { refused: 'sudo refused', none: 'there is no sudo on that machine, so nothing to refuse', allowed: 'sudo is allowed for this account' }[sudo] || 'could not tell whether sudo is allowed');
  // -L and -D open the same kind of channel as -W. "open failed" alone is not enough: it is also what a closed port says
  const w = ssh('-o', 'LogLevel=INFO', '-W', '127.0.0.1:22', 'box'), r = ssh('-o', 'ExitOnForwardFailure=yes', '-R', '0:127.0.0.1:9', 'box', 'true');
  line(w.status !== 0 && /administratively prohibited/.test(w.stderr), 'forwarding from here (-W, -L, -D) refused');
  line(r.status !== 0 && /forwarding failed/.test(r.stderr), 'forwarding from there (-R) refused');
  if (bad.length) die(`${bad.length} of these should not be so. Tell the owner before doing anything else there`);
  say('', `Ready: ssh -F ${JSON.stringify(CONFIG)} box '<command>'`, `       scp -F ${JSON.stringify(CONFIG)} <file> box:`);
}

function status() {
  const keys = has(KEY) && has(SEAL), open = has(CONNECTION) && has(SECRET);
  if (!keys) return say(`No keys in ${DIR}. Either this is the first time, or this machine was replaced and they went with the old one.`, `NEXT: ${me} reach <host name of the machine>`,
    `Then, if nobody else is using the agent account (a new key takes the login away from the one in use): ${me} request`);
  if (!open) return say(`Keys are in ${DIR}, and the owner's line has not been opened yet.`, `NEXT: with the line, ${me} open. To print the owner's command again, ${me} request`);
  const c = config();
  say(`Set up: account ${c.user}, ${c.transport} transport, port ${c.port}.`, `NEXT: ${me} check`, `Then: ssh -F ${JSON.stringify(CONFIG)} box '<command>'`);
}

if (+process.versions.node.split('.')[0] < 18) die(`Node 18 or newer is needed (this is ${process.version})`);
if (!process.getuid) die('only for Linux and macOS');
const [cmd, ...args] = process.argv.slice(2);
const commands = { undefined: status, reach, request, open, check };
if (!Object.hasOwn(commands, String(cmd)) || (cmd !== 'reach' && args.length)) die('usage: funnelate.js [reach HOST [PORT] | request | open | check]');
commands[String(cmd)](...args);
