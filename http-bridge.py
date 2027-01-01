#!/usr/bin/env python3
"""FUNNELATE HTTPS bridge: carries TCP connections to the agent sshd inside ordinary HTTP requests.
For agents whose outbound proxy passes HTTPS requests but no WebSocket. Client: client/https-proxy.js.
Usage: http-bridge.py 127.0.0.1:LISTEN 127.0.0.1:TARGET      (loopback only, both of them)

Every request is a POST that ends by itself: nothing is streamed, so a proxy that buffers whole
responses changes nothing. Both directions are numbered by byte, so any request can be lost, cut or
sent twice without losing or repeating a byte.

  header X-Funnelate-Session   43 characters [A-Za-z0-9_-], drawn by the client; knowing it is owning the session
  header X-Funnelate-Offset    position in the stream, in bytes

  POST /open                   connect to TARGET. Repeating it is harmless.
  POST /up     Offset, body    bytes for TARGET, starting at Offset. Answer: X-Funnelate-Ack, everything taken so far
                               (it may be less than what was sent: send the rest again).
  POST /down   Offset          "I have everything before Offset": those bytes are dropped here. Answer: what comes next,
                               waiting up to HOLD seconds for it. Empty = nothing yet.
  POST /close                  hang up.

  X-Funnelate: 1               on every answer, to tell the bridge from a proxy's own error page
  X-Funnelate-Eof: 1           TARGET hung up (on /down: and every byte was delivered)
  400 malformed  404/405 other path or method  409 offset out of range  410 no such session
  413 body over MAX_BODY  502 TARGET refused the connection  503 too many sessions
"""
import http.server, re, select, socket, socketserver, sys, threading, time

MAX_BODY = 1 << 20        # bytes in one request or answer
MAX_SESSIONS = 16
MAX_CONNECTIONS = 64      # HTTP connections, idle ones included
HOLD = 20                 # s a /down request waits for data; below the usual 30-60 s proxy timeouts
WRITE_WAIT = 10           # s an /up request waits for TARGET to take its bytes
IDLE = 120                # s without any request before a session is dropped
REAP_EVERY = 5
SESSION_RE = re.compile(r"[A-Za-z0-9_-]{43}")
NUMBER_RE = re.compile(r"[0-9]{1,15}")
CHUNK_RE = re.compile(rb"([0-9A-Fa-f]{1,8})[ \t]*(?:;[^\r\n]*)?\r?\n")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def wait_for(sock, event, deadline):
    """True when the socket is ready (or hung up), False when the deadline passes"""
    p = select.poll()
    p.register(sock, event)
    return bool(p.poll(max(0, deadline - time.monotonic()) * 1000))


class Refused(Exception):
    """a request that cannot be framed: answered with this status, then the connection is closed"""


class Session:
    def __init__(self):
        self.sock = None
        self.dead = False                  # dropped; the socket is shut down and about to be closed
        self.active, self.last = 0, time.monotonic()
        self.up_lock, self.taken, self.broken = threading.Lock(), 0, False
        self.down_lock, self.base, self.kept, self.eof = threading.Lock(), 0, b"", False

    def connect(self, port):
        with self.down_lock:
            if self.sock is None and not self.dead:
                s = socket.create_connection(("127.0.0.1", port), timeout=5)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.setblocking(False)
                self.sock = s

    def hang_up(self):
        self.dead = True
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)      # wakes whoever is waiting on it
            except OSError:
                pass
        with self.down_lock, self.up_lock:                # nobody is using the descriptor any more
            if self.sock:
                self.sock.close()

    def up(self, offset, data):
        """returns (status, bytes taken so far, TARGET hung up)"""
        deadline = time.monotonic() + WRITE_WAIT
        if not self.up_lock.acquire(timeout=WRITE_WAIT):  # an earlier copy of this request is still at it
            return 200, self.taken, False
        try:
            if self.dead or self.sock is None:
                return 410, 0, False
            if offset > self.taken:
                return 409, self.taken, False
            left = memoryview(data)[self.taken - offset:]
            while left and not self.broken:
                try:
                    n = self.sock.send(left)
                    self.taken += n
                    left = left[n:]
                except BlockingIOError:
                    if not wait_for(self.sock, select.POLLOUT, deadline):
                        break
                except OSError:
                    self.broken = True
            return 410 if self.dead else 200, self.taken, self.broken
        finally:
            self.up_lock.release()

    def down(self, offset):
        """returns (status, bytes from offset on, TARGET hung up and nothing is left)"""
        deadline = time.monotonic() + HOLD
        if not self.down_lock.acquire(timeout=HOLD):
            return 200, b"", False
        try:
            if self.dead or self.sock is None:
                return 410, b"", False
            if not self.base <= offset <= self.base + len(self.kept):
                return 409, b"", False
            self.kept = self.kept[offset - self.base:]
            self.base = offset
            # TARGET is read only when everything before was acknowledged: one answer is all that is ever kept,
            # and a client that stops asking makes TARGET wait, as with any slow TCP peer
            if not self.kept and not self.eof and wait_for(self.sock, select.POLLIN, deadline):
                self.kept = self._read()
            if self.dead:                                 # the hang-up is ours, not TARGET's
                return 410, b"", False
            return 200, self.kept, self.eof and not self.kept
        finally:
            self.down_lock.release()

    def _read(self):
        parts, room = [], MAX_BODY
        while room:
            try:
                d = self.sock.recv(room)
            except BlockingIOError:
                break
            except OSError:
                d = b""
            if not d:
                self.eof = True
                break
            parts.append(d)
            room -= len(d)
        return b"".join(parts)


class Bridge(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, listen, target):
        self.target = target
        self.lock = threading.Lock()       # guards sessions, connections and each session's active/last
        self.sessions = {}
        self.connections = 0
        self.stopped = threading.Event()
        super().__init__(("127.0.0.1", listen), Handler)
        threading.Thread(target=self._reap, daemon=True).start()

    # --- connections ---
    def process_request(self, request, client_address):
        with self.lock:
            full = self.connections >= MAX_CONNECTIONS
            if not full:
                self.connections += 1
        if full:
            self.shutdown_request(request)
        else:
            super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.lock:
                self.connections -= 1

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if not isinstance(e, (ConnectionError, TimeoutError)):
            log(f"request failed: {type(e).__name__}: {e}")

    def server_close(self):
        self.stopped.set()
        super().server_close()
        for sid in list(self.sessions):
            self.drop(sid, "bridge stopped")

    # --- sessions ---
    def enter(self, sid, create=False):
        """the session, marked as in use; None if it does not exist (or there is no room to create it)"""
        with self.lock:
            s = self.sessions.get(sid)
            if s is None and create and len(self.sessions) < MAX_SESSIONS:
                s = self.sessions[sid] = Session()
                log(f"session opened ({len(self.sessions)} of {MAX_SESSIONS})")
            if s:
                s.active += 1
            return s

    def leave(self, s):
        with self.lock:
            s.active -= 1
            s.last = time.monotonic()

    def drop(self, sid, why):
        with self.lock:
            s = self.sessions.pop(sid, None)
        if s:
            s.hang_up()
            log(f"session closed, {why}: {s.taken} bytes up, {s.base + len(s.kept)} down")

    def _reap(self):
        while not self.stopped.wait(REAP_EVERY):
            with self.lock:
                old = [sid for sid, s in self.sessions.items() if not s.active and time.monotonic() - s.last > IDLE]
            for sid in old:
                self.drop(sid, "idle")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120                          # s an idle connection is kept; longer than tailscaled keeps its own (90)
    wbufsize = 1 << 16
    disable_nagle_algorithm = True

    def parse_request(self):
        self.connection.settimeout(30)     # the rest of a request that has started
        return super().parse_request()

    def handle_one_request(self):
        self.connection.settimeout(self.timeout)
        super().handle_one_request()

    def handle_expect_100(self):
        super().handle_expect_100()
        self.wfile.flush()
        return True

    def log_message(self, *args):          # request lines are not logged
        pass

    def send_error(self, code, message=None, explain=None):
        self.close_connection = True
        self.answer(code)

    def answer(self, status, body=b"", **headers):
        self.send_response_only(status)
        self.send_header("X-Funnelate", "1")
        for k, v in headers.items():
            self.send_header("X-Funnelate-" + k, str(v))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        coding = self.headers.get_all("Transfer-Encoding") or []
        length = self.headers.get_all("Content-Length") or []
        if coding:                         # a proxy in between may have re-framed the request
            if length or len(coding) > 1 or coding[0].strip().lower() != "chunked":
                raise Refused(400)
            return self._read_chunks()
        if len(length) > 1 or (length and not NUMBER_RE.fullmatch(length[0].strip())):
            raise Refused(400)
        n = int(length[0]) if length else 0
        if n > MAX_BODY:
            raise Refused(413)
        return self._read_exactly(n)

    def _read_exactly(self, n):
        d = self.rfile.read(n)
        if len(d) != n:
            raise ConnectionError("request cut short")
        return d

    def _read_chunks(self):
        parts, total = [], 0
        while True:
            m = CHUNK_RE.fullmatch(self.rfile.readline(1024))
            if not m:
                raise Refused(400)
            n = int(m.group(1), 16)
            if not n:
                break
            total += n
            if total > MAX_BODY:
                raise Refused(413)
            parts.append(self._read_exactly(n))
            if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                raise Refused(400)
        for _ in range(32):                # trailers, ignored
            if self.rfile.readline(1024) in (b"\r\n", b"\n", b""):
                return b"".join(parts)
        raise Refused(400)

    def refuse_method(self):
        self.send_error(405)               # the body, if any, was not read: the connection cannot go on

    do_GET = do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = refuse_method

    def do_POST(self):
        try:
            body = self.read_body()
        except Refused as e:
            return self.send_error(e.args[0])
        if self.path not in ("/open", "/up", "/down", "/close"):
            return self.answer(404)
        sid = self.headers.get("X-Funnelate-Session", "")
        if not SESSION_RE.fullmatch(sid):
            return self.answer(400)
        if self.path == "/close":
            self.server.drop(sid, "by the client")
            return self.answer(200)
        offset = self.headers.get("X-Funnelate-Offset", "")
        if self.path != "/open" and not NUMBER_RE.fullmatch(offset):
            return self.answer(400)
        s = self.server.enter(sid, create=self.path == "/open")
        if s is None:
            return self.answer(503 if self.path == "/open" else 410)
        try:
            if self.path == "/open":
                self.open(sid, s)
            elif self.path == "/up":
                status, taken, eof = s.up(int(offset), body)
                self.answer(status, Ack=taken, **({"Eof": 1} if eof else {}))
            else:
                status, data, eof = s.down(int(offset))
                self.answer(status, data, Offset=int(offset), **({"Eof": 1} if eof else {}))
        finally:
            self.server.leave(s)

    def open(self, sid, s):
        try:
            s.connect(self.server.target)
        except OSError as e:
            self.server.drop(sid, f"no connection to the agent sshd ({type(e).__name__})")
            return self.answer(502)
        self.answer(410 if s.dead else 200)


def main(argv):
    ports = [re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", a) for a in argv[1:]]
    if len(ports) != 2 or not all(ports):
        sys.exit("usage: http-bridge.py 127.0.0.1:LISTEN 127.0.0.1:TARGET")
    with Bridge(*(int(m.group(1)) for m in ports)) as server:
        log(f"listening on {argv[1]}, sessions go to {argv[2]}")
        server.serve_forever()


if __name__ == "__main__":
    try:
        main(sys.argv)
    except KeyboardInterrupt:
        pass
