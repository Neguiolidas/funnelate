#!/usr/bin/env node
// SSH ProxyCommand: stdio <-> wss://HOST:PORT/<secret path>. The path is read from a file, never from argv.
// Usage in ~/.ssh/config:  ProxyCommand node /path/to/ws-proxy.js %h 8443 /path/to/secret-path-file
// Needs Node 22+ (global WebSocket).
const fs = require('fs');
if (typeof WebSocket !== 'function') { process.stderr.write('ws-proxy: needs Node 22+ (global WebSocket)\n'); process.exit(1); }
const [host, port, pathFile] = process.argv.slice(2);
if (!host || !/^(443|8443|10000)$/.test(port || '') || !pathFile) { process.stderr.write('usage: ws-proxy.js HOST PORT PATH_FILE\n'); process.exit(2); }
const p = fs.readFileSync(pathFile, 'utf8').trim().replace(/^\/+/, '');
const ws = new WebSocket(`wss://${host}:${port}/${p}`, ['binary']);
ws.binaryType = 'arraybuffer';
const HIGH = 1 << 20, LOW = 1 << 18;   // backpressure thresholds for the WebSocket send buffer
const q = []; let open = false, timer = null;
function drain() {   // resume stdin once the socket buffer has drained
  if (ws.bufferedAmount <= LOW) { clearInterval(timer); timer = null; process.stdin.resume(); }
}
function send(d) {
  ws.send(d);
  if (ws.bufferedAmount > HIGH && !timer) { process.stdin.pause(); timer = setInterval(drain, 20); }
}
ws.onopen = () => { open = true; for (const b of q) send(b); q.length = 0; if (!timer) process.stdin.resume(); };
// WebSocket -> stdout: when stdout is full, Node buffers; ssh reads stdout continuously, so this stays bounded
ws.onmessage = (e) => process.stdout.write(Buffer.from(e.data));
ws.onerror = (e) => { process.stderr.write('ws-proxy: ' + (e.message || e.type) + '\n'); process.exit(1); };
ws.onclose = () => process.exit(0);
process.stdin.on('data', (d) => {
  if (open) return send(d);
  q.push(d);
  if (q.length > 64) process.stdin.pause();   // not open yet: hold input; onopen flushes
});
process.stdin.on('end', () => ws.close());
