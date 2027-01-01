"""A real ssh client and a real sshd, joined by client/https-proxy.js and http-bridge.py.

What stands between them here is a small imitation of Funnel (TLS, secret path, prefix stripped, whole
answers buffered) that can also lose, cut and repeat requests, and a CONNECT proxy like the ones
sandboxes use. Needs ssh, sshd, ssh-keygen, openssl and node. Runs as any user, on loopback only.
"""
import getpass
import hashlib
import http.client
import http.server
import os
import pathlib
import pty
import random
import re
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_http_bridge import ROOT, load_bridge

SSHD = shutil.which("sshd", path=os.environ.get("PATH", "") + ":/usr/sbin")
NEEDED = [SSHD] + [shutil.which(c) for c in ("ssh", "ssh-keygen", "openssl", "node")]
SECRET = "/h" + "Zz9" * 13 + "q"


def free_port():
    for p in (8443, 10000):              # the clients take only Funnel's ports, and a machine in use may have one taken
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try: s.bind(("127.0.0.1", p)); return p
            except OSError: pass
    raise SystemExit("the tests need 127.0.0.1:8443 or 127.0.0.1:10000 free")


PORT = free_port()


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def start(self):
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()

    def handle_error(self, *a):
        pass


class Front(Server):
    """stands in for Funnel. fault(what, n) decides what happens to request number n:
    None, 'lose' (never reaches the bridge), 'cut' (reaches it, the answer does not come back),
    'half' (the answer is cut in the middle), 'twice' (delivered twice) or an HTTP status"""
    def __init__(self, bridge_port, cert, key):
        self.bridge_port, self.fault, self.seen, self.count = bridge_port, lambda what, n: None, [], 0
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        super().__init__(("127.0.0.1", PORT), FrontHandler)

    def finish_request(self, request, addr):
        with self.ctx.wrap_socket(request, server_side=True) as s:
            self.RequestHandlerClass(s, addr, self)


class FrontHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wbufsize = 1 << 16
    disable_nagle_algorithm = True

    def log_message(self, *a):
        pass

    def reply(self, status, headers, body):
        self.send_response_only(status)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        front = self.server
        front.seen.append(self.path)
        if not self.path.startswith(SECRET + "/"):
            return self.reply(404, [("Content-Length", "0")], b"")
        what = self.path[len(SECRET) + 1:]
        front.count += 1
        fault = front.fault(what, front.count)
        if isinstance(fault, int):
            return self.reply(fault, [("Content-Length", "0")], b"")
        if fault == "lose":
            self.close_connection = True
            return
        for _ in range(2 if fault == "twice" else 1):
            try:
                c = http.client.HTTPConnection("127.0.0.1", front.bridge_port, timeout=60)
                c.request("POST", "/" + what, body, {k: v for k, v in self.headers.items() if k.startswith("X-")})
                r = c.getresponse()
                data = r.read()
                c.close()
            except OSError:
                return self.reply(502, [("Content-Length", "0")], b"")
        if fault == "cut":
            self.close_connection = True
            return
        if fault == "half":
            self.close_connection = True
            return self.reply(r.status, r.getheaders(), data[:len(data) // 2]) if data else None
        self.reply(r.status, r.getheaders(), data)


class ConnectProxy(Server):
    def __init__(self, status=200, auth=None):
        self.status, self.auth, self.targets, self.open = status, auth, [], []
        super().__init__(("127.0.0.1", 0), ConnectHandler)
        self.url = f"http://{'user:p%40ss@' if auth else ''}127.0.0.1:{self.server_address[1]}"

    def cut_all(self):
        for s in self.open:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class ConnectHandler(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline().decode()
        headers = {}
        while (h := self.rfile.readline().decode().strip()):
            k, _, v = h.partition(":")
            headers[k.lower()] = v.strip()
        p = self.server
        p.targets.append(line.split()[1])
        status = 407 if p.auth and headers.get("proxy-authorization") != p.auth else p.status
        if status != 200:
            self.wfile.write(f"HTTP/1.1 {status} No\r\nContent-Length: 0\r\n\r\n".encode())
            return
        host, _, port = line.split()[1].rpartition(":")
        up = socket.create_connection(("127.0.0.1", int(port)))
        self.wfile.write(b"HTTP/1.1 200 OK\r\n\r\n")
        p.open += [self.connection, up]
        while True:
            for s in select.select([self.connection, up], [], [])[0]:
                try:
                    d = s.recv(1 << 16)
                except OSError:
                    d = b""
                if not d:
                    up.close()
                    return
                (up if s is self.connection else self.connection).sendall(d)


@unittest.skipUnless(all(NEEDED), "needs ssh, sshd, ssh-keygen, openssl and node")
class ClientCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = d = pathlib.Path(tempfile.mkdtemp(prefix="funnelate-test."))
        run = lambda *a: subprocess.run(a, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost", "-keyout", d / "tls.key", "-out", d / "tls.crt")
        for k in ("host", "agent", "stranger"):
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", d / k)
        shutil.copy(d / "agent.pub", d / "authorized")
        with socket.create_server(("127.0.0.1", 0)) as s:
            cls.sshd_port = s.getsockname()[1]
        (d / "sshd.conf").write_text(f"""Port {cls.sshd_port}
ListenAddress 127.0.0.1
HostKey {d}/host
PidFile none
AuthorizedKeysFile {d}/authorized
StrictModes no
PermitRootLogin prohibit-password
AuthenticationMethods publickey
AllowTcpForwarding no
MaxStartups 4:50:10
UsePAM no
Subsystem sftp internal-sftp
""")
        if os.getuid() == 0:
            os.makedirs("/run/sshd", exist_ok=True)
        cls.sshd = subprocess.Popen([SSHD, "-D", "-f", d / "sshd.conf"], stderr=subprocess.DEVNULL)
        (d / "path").write_text(SECRET + "\n")
        (d / "wrong-path").write_text("/h" + "A" * 40 + "\n")
        out = subprocess.run(["ssh-keygen", "-lf", d / "host.pub"], capture_output=True, text=True).stdout
        cls.fingerprint = re.search(r"SHA256:\S+", out).group()

    @classmethod
    def tearDownClass(cls):
        cls.sshd.terminate()
        cls.sshd.wait()
        shutil.rmtree(cls.tmp)

    def setUp(self):
        self.bridge_mod = load_bridge()
        self.bridge_mod.log = lambda *a: None
        self.bridge = self.start_bridge()
        self.front = Front(self.bridge.server_address[1], self.tmp / "tls.crt", self.tmp / "tls.key").start()
        self.addCleanup(lambda: (self.front.stop(), self.stop_bridge()))

    def start_bridge(self, port=0):
        b = self.bridge_mod.Bridge(port, self.sshd_port)
        threading.Thread(target=b.serve_forever, args=(0.02,), daemon=True).start()
        return b

    def stop_bridge(self):
        self.bridge.shutdown()
        self.bridge.server_close()

    def env(self, proxy=None, **extra):
        e = {k: v for k, v in os.environ.items() if "proxy" not in k.lower() and not k.startswith(("NODE_", "SSL_"))}
        e["NODE_EXTRA_CA_CERTS"] = str(self.tmp / "tls.crt")
        if proxy:
            e["HTTPS_PROXY"] = proxy.url
        e.update(extra)
        return {k: v for k, v in e.items() if v is not None}

    def argv(self, *cmd, key="agent", path="path", opts=()):
        o = ["-F", "/dev/null", "-i", self.tmp / key, *opts]
        for k in ("IdentitiesOnly=yes", "BatchMode=yes", "StrictHostKeyChecking=yes", "UserKnownHostsFile=/dev/null",
                  "GlobalKnownHostsFile=/dev/null", "UpdateHostKeys=no", "LogLevel=ERROR",
                  f"KnownHostsCommand={ROOT}/client/pin-hostkey.sh {self.fingerprint} %H %t %K %f",
                  f"ProxyCommand=node {ROOT}/client/https-proxy.js %h {PORT} {self.tmp / path}"):
            o += ["-o", k]
        return ["ssh", *o, f"{getpass.getuser()}@localhost", *cmd]

    def ssh(self, *cmd, env=None, stdin=b"", timeout=100, **kw):
        return subprocess.run(self.argv(*cmd, **kw), input=stdin, capture_output=True, env=env or self.env(), timeout=timeout)

    def both_ways(self, size, **kw):
        """sends size random bytes up, gets them back, and compares checksums at both ends"""
        data = random.Random(size).randbytes(size)
        f = self.tmp / f"copy-{random.random()}"
        r = self.ssh(f"cat > {f} && sha256sum < {f} && cat {f}", stdin=data, **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        digest, _, back = r.stdout.partition(b"  -\n")
        self.assertEqual(digest.decode(), hashlib.sha256(data).hexdigest())
        self.assertEqual(hashlib.sha256(back).hexdigest(), hashlib.sha256(data).hexdigest())


class Login(ClientCase):
    def test_command_output_and_exit_status(self):
        r = self.ssh("id -un; echo oops >&2; exit 7")
        self.assertEqual((r.returncode, r.stdout.decode().strip(), r.stderr), (7, getpass.getuser(), b"oops\n"))

    def test_session_is_closed_at_the_end(self):
        self.ssh("true")
        time.sleep(0.3)
        self.assertEqual(self.bridge.sessions, {})
        self.assertTrue(self.front.seen[-1].endswith("/close"))

    def test_killed_ssh_closes_the_session_too(self):
        p = subprocess.Popen(self.argv("sleep 60"), env=self.env(), stdin=subprocess.DEVNULL)
        for _ in range(100):
            if self.front.seen.count(SECRET + "/up") > 5:
                break
            time.sleep(0.05)
        p.kill(); p.wait()
        for _ in range(60):
            if not self.bridge.sessions:
                return
            time.sleep(0.05)
        self.fail("session left behind")

    def test_interactive_terminal(self):
        fd, tty = pty.openpty()
        p = subprocess.Popen(self.argv("sh", opts=("-tt",)), env=self.env(), stdin=tty, stdout=tty, stderr=tty, start_new_session=True)
        os.close(tty)
        out = b""
        def until(pattern):
            nonlocal out
            end = time.monotonic() + 20
            while not re.search(pattern, out):
                self.assertTrue(select.select([fd], [], [], max(0, end - time.monotonic()))[0], out)
                out += os.read(fd, 4096)
        time.sleep(0.2)
        os.write(fd, b"tty; echo rea''dy\n")
        until(rb"/dev/pts/\d+\s*ready\r")          # the tty of uutils (Ubuntu 26.04) prints no newline
        os.write(fd, b"sleep 60\n")
        until(rb"sleep 60\r\n")
        time.sleep(0.3)
        os.write(fd, b"\x03")                      # Ctrl-C interrupts the command, not the session
        os.write(fd, b"echo sti''ll here\n")
        until(rb"still here\r")                    # the echo of what was typed has quotes in it
        os.write(fd, b"exit 5\n")
        self.assertEqual(p.wait(20), 5)
        os.close(fd)

    def test_large_transfer_both_ways(self):
        self.both_ways(32 << 20)

    def test_two_sessions_at_once(self):
        errors = []
        def one(n):
            try:
                self.both_ways(n)
            except AssertionError as e:
                errors.append(e)
        ts = [threading.Thread(target=one, args=((3 << 20) + i,)) for i in range(2)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(errors, [])


class Faults(ClientCase):
    def test_lost_cut_and_repeated_requests(self):
        rnd = random.Random(7)
        hit = []
        def fault(what, n):
            f = rnd.choice(["lose", "cut", "half", "twice", 502, 503] + [None] * 14)
            if f:
                hit.append(f)
            return f
        self.front.fault = fault
        self.both_ways(24 << 20)
        self.assertEqual(set(hit), {"lose", "cut", "half", "twice", 502, 503}, "the run did not exercise every fault")

    def test_outage_in_the_middle(self):
        t0 = time.monotonic()
        self.front.fault = lambda what, n: "lose" if 1.5 < time.monotonic() - t0 < 6 else None
        r = self.ssh("for i in 1 2 3 4 5 6 7 8; do echo $i; sleep 1; done")
        self.assertEqual((r.returncode, r.stdout), (0, b"1\n2\n3\n4\n5\n6\n7\n8\n"))

    def test_bridge_restart_ends_the_session_with_a_reason(self):
        port = self.bridge.server_address[1]
        def restart():
            self.stop_bridge()
            self.bridge = self.start_bridge(port)
        threading.Timer(2, restart).start()
        r = self.ssh("sleep 30")
        self.assertEqual(r.returncode, 255)
        self.assertIn(b"no longer exists", r.stderr)


class Refused(ClientCase):
    def test_wrong_path(self):
        r = self.ssh("true", path="wrong-path")
        self.assertEqual(r.returncode, 255)
        self.assertIn(b"HTTP 404", r.stderr)
        self.assertEqual(self.bridge.sessions, {})
        self.assertNotIn(b"A" * 40, r.stderr)

    def test_wrong_key(self):
        r = self.ssh("true", key="stranger")
        self.assertEqual(r.returncode, 255)
        self.assertIn(b"Permission denied", r.stderr)

    def test_untrusted_certificate(self):
        r = self.ssh("true", env=self.env(NODE_EXTRA_CA_CERTS=None))
        self.assertEqual(r.returncode, 255)
        self.assertIn(b"NODE_EXTRA_CA_CERTS", r.stderr)
        self.assertEqual(self.front.seen, [])

    def test_sshd_down(self):
        self.bridge.target = 1
        r = self.ssh("true")
        self.assertEqual(r.returncode, 255)
        self.assertIn(b"agent sshd", r.stderr)


class Proxy(ClientCase):
    def proxy(self, *a, **kw):
        p = ConnectProxy(*a, **kw).start()
        self.addCleanup(p.stop)
        return p

    def test_everything_goes_through_the_proxy(self):
        p = self.proxy()
        self.both_ways(8 << 20, env=self.env(p))
        self.assertEqual(set(p.targets), {f"localhost:{PORT}"})
        self.assertLessEqual(len(p.targets), 3)            # connections are reused

    def test_proxy_password(self):
        p = self.proxy(auth="Basic dXNlcjpwQHNz")
        self.assertEqual(self.ssh("true", env=self.env(p)).returncode, 0)

    def test_tunnels_cut_in_the_middle(self):
        p = self.proxy()
        for t in (1, 1.5, 2, 2.5):
            threading.Timer(t, p.cut_all).start()
        r = self.ssh("for i in 1 2 3 4; do echo $i; sleep 1; done", env=self.env(p))
        self.assertEqual((r.returncode, r.stdout), (0, b"1\n2\n3\n4\n"))
        self.assertGreater(len(p.targets), 3)

    def test_host_blocked_by_the_proxy(self):
        t = time.monotonic()
        r = self.ssh("true", env=self.env(self.proxy(status=403)))
        self.assertEqual(r.returncode, 255)
        self.assertIn(f"proxy refused localhost:{PORT} (HTTP 403)".encode(), r.stderr)
        self.assertLess(time.monotonic() - t, 5)           # a policy answer is not retried

    def test_no_proxy(self):
        p = self.proxy()
        for v in ("localhost", "example.com, .localhost", "*"):
            self.assertEqual(self.ssh("true", env=self.env(p, NO_PROXY=v)).returncode, 0, v)
        self.assertEqual(p.targets, [])


if __name__ == "__main__":
    unittest.main()
