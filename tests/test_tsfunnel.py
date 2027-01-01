"""tsfunnel.py against an imitation of tailscaled's local API (Unix socket, ETag/If-Match). Needs root,
because tsfunnel.py only reads path files that belong to root."""
import contextlib
import copy
import hashlib
import http.server
import importlib.util
import io
import json
import os
import pathlib
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_http_bridge import ROOT, Backend, load_bridge

NODE = "box.example.ts.net"
CAPS = {"https": None, "funnel": None, "https://tailscale.com/cap/funnel-ports?ports=443,8443,10000": None}
TARGET = "http://127.0.0.1:8022"


def load():
    spec = importlib.util.spec_from_file_location("tsfunnel", ROOT / "tsfunnel.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Daemon(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    cfg = None
    def etag(self):
        return hashlib.sha256(json.dumps(self.cfg).encode()).hexdigest()


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def address_string(self): return "unix"
    def out(self, code, body=b""):
        self.send_response(code); self.send_header("Etag", self.server.etag())
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.endswith("/serve-config"): return self.out(200, json.dumps(self.server.cfg).encode())
        self.out(200, json.dumps({"Self": {"DNSName": NODE + ".", "CapMap": CAPS}}).encode())
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers["If-Match"] != self.server.etag(): return self.out(412)
        self.server.cfg = json.loads(body); self.out(200)


def relay_config(port="443", funnel=True):
    """what another program of the same machine has already published"""
    hp = f"{NODE}:{port}"
    c = {"TCP": {port: {"HTTPS": True}}, "Web": {hp: {"Handlers": {"/relay": {"Proxy": "http://127.0.0.1:9000"}}}}}
    if funnel: c["AllowFunnel"] = {hp: True}
    return c


@unittest.skipUnless(os.getuid() == 0, "needs root")
class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.t = load()
        self.t.SOCK = str(self.tmp / "sock")
        self.d = Daemon(self.t.SOCK, Api)
        threading.Thread(target=self.d.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(lambda: (self.d.shutdown(), self.d.server_close()))
        self.file = str(self.tmp / "path")
        self.assertEqual(self.run_("new-path", self.file), 0)
        self.path = pathlib.Path(self.file).read_text().strip()

    def run_(self, *a):
        self.err, self.out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(self.err), contextlib.redirect_stdout(self.out):
            try: return self.t.main(["tsfunnel.py", *a])
            except SystemExit as e: return e.code


class Shared(Case):
    def test_exclusive_publish_still_refuses_a_used_port(self):
        self.d.cfg = before = relay_config()
        self.assertEqual(self.run_("publish", "443", self.file, TARGET), 1)
        self.assertEqual(self.d.cfg, before)

    def test_shared_publish_and_remove_leave_the_others_as_they_were(self):
        before = relay_config()
        before["TCP"]["2200"] = {"TCPForward": "127.0.0.1:22"}
        before["Web"][f"{NODE}:10000"] = {"Handlers": {"/": {"Text": "x"}}}
        before["TCP"]["10000"] = {"HTTPS": True}
        self.d.cfg = copy.deepcopy(before)
        self.assertEqual(self.run_("port-shareable", "443"), 0)
        self.assertEqual(self.run_("publish", "443", self.file, TARGET, "shared"), 0, self.err.getvalue())
        self.assertEqual(self.run_("check", "443", self.file, TARGET), 0)
        want = copy.deepcopy(before)
        want["Web"][f"{NODE}:443"]["Handlers"][self.path] = {"Proxy": TARGET}
        self.assertEqual(self.d.cfg, want)
        self.assertEqual(self.run_("remove", "443", self.file), 0)
        self.assertEqual(self.d.cfg, before)

    def test_shared_publish_on_a_free_port(self):
        self.assertEqual(self.run_("publish", "443", self.file, TARGET, "shared"), 0)
        self.assertEqual(self.run_("remove", "443", self.file), 0)
        self.assertEqual({k: v for k, v in self.d.cfg.items() if v}, {})

    def test_last_one_out_takes_the_port_down(self):
        self.d.cfg = relay_config()
        self.run_("publish", "443", self.file, TARGET, "shared")
        del self.d.cfg["Web"][f"{NODE}:443"]["Handlers"]["/relay"]
        self.assertEqual(self.run_("remove", "443", self.file), 0)
        self.assertEqual({k: v for k, v in self.d.cfg.items() if v}, {})

    def refused(self, cfg, why):
        self.d.cfg = copy.deepcopy(cfg)
        self.assertEqual(self.run_("port-shareable", "443"), 1)
        self.assertIn(why, self.err.getvalue())
        self.assertEqual(self.run_("publish", "443", self.file, TARGET, "shared"), 1)
        self.assertEqual(self.d.cfg, cfg)

    def test_never_opens_a_private_port_to_the_internet(self):
        self.refused(relay_config(funnel=False), "only inside the tailnet")

    def test_does_not_share_what_is_not_plain_https(self):
        self.refused({"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}}, "not a plain HTTPS")
        c = relay_config(); c["TCP"]["443"] = {"HTTP": True}
        self.refused(c, "not a plain HTTPS")
        self.refused({"TCP": {"443": {"HTTPS": True}}}, "no web path")

    def test_does_not_share_with_a_foreground_session(self):
        c = relay_config(); c["Foreground"] = {"abc": relay_config()}
        self.refused(c, "foreground")

    def test_concurrent_change_is_not_overwritten(self):
        self.d.cfg = relay_config()
        real = self.t.pode_funnel
        def meanwhile(p):                            # somebody else writes between our read and our write
            self.d.cfg["Web"][f"{NODE}:443"]["Handlers"]["/new"] = {"Text": "x"}
            return real(p)
        self.t.pode_funnel = meanwhile
        self.assertNotEqual(self.run_("publish", "443", self.file, TARGET, "shared"), 0)
        self.assertEqual(set(self.d.cfg["Web"][f"{NODE}:443"]["Handlers"]), {"/relay", "/new"})


class HttpsTest(Case):
    """https-test, with the public address replaced by a local TLS front"""
    def setUp(self):
        super().setUp()
        crt, key = self.tmp / "c", self.tmp / "k"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                        "-subj", "/CN=x", "-addext", f"subjectAltName=DNS:{NODE}", "-keyout", key, "-out", crt], check=True, stderr=subprocess.DEVNULL)
        from test_https_client import Front
        import test_https_client
        self.backend = Backend()
        mod = load_bridge(); mod.log = lambda *a: None; mod.HOLD = 1
        self.bridge = mod.Bridge(0, self.backend.port)
        threading.Thread(target=self.bridge.serve_forever, args=(0.02,), daemon=True).start()
        for p in (mock.patch.object(test_https_client, "SECRET", self.path), mock.patch.dict(os.environ, SSL_CERT_FILE=str(crt)),
                  mock.patch.object(self.t, "dns_publico", lambda h: ["127.0.0.1"]), mock.patch.object(self.t, "TEST_TIME", 1)):
            p.start(); self.addCleanup(p.stop)
        self.front = Front(self.bridge.server_address[1], crt, key).start()
        self.addCleanup(lambda: (self.front.stop(), self.bridge.shutdown(), self.bridge.server_close(), self.backend.close()))

    def test_reaches_sshd(self):
        threading.Thread(target=lambda: self.backend.conn().sendall(b"SSH-2.0-OpenSSH_9.6\r\n"), daemon=True).start()
        self.assertEqual(self.run_("https-test", "8443", self.file), 0, self.out.getvalue())
        self.assertEqual(self.out.getvalue(), "ssh\n")
        self.assertEqual(self.bridge.sessions, {})

    def test_wrong_path(self):
        self.front.fault = lambda what, n: 404
        self.assertEqual(self.run_("https-test", "8443", self.file), 1)
        self.assertEqual(self.out.getvalue(), "404\n")

    def test_something_else_behind_the_bridge(self):
        threading.Thread(target=lambda: self.backend.conn().sendall(b"220 mail\r\n"), daemon=True).start()
        self.assertEqual(self.run_("https-test", "8443", self.file), 1)
        self.assertEqual(self.out.getvalue(), "no ssh banner\n")

    def test_no_connection_is_inconclusive(self):
        self.front.stop()
        self.assertEqual(self.run_("https-test", "8443", self.file), 3)
        self.assertIn("inconclusive", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
