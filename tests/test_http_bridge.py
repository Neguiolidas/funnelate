"""Protocol tests for http-bridge.py against a plain TCP server standing in for sshd.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""
import http.client
import importlib.util
import pathlib
import secrets
import socket
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_bridge():
    spec = importlib.util.spec_from_file_location("http_bridge", ROOT / "http-bridge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Backend:
    """Accepts connections like sshd would and exposes each one to the test."""
    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.arrived = threading.Condition()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            c.settimeout(5)
            with self.arrived:
                self.conns.append(c)
                self.arrived.notify_all()

    def conn(self, n=0):
        with self.arrived:
            self.arrived.wait_for(lambda: len(self.conns) > n, 5)
            return self.conns[n]

    def close(self):
        self.sock.close()
        for c in self.conns:
            c.close()


def recv_exact(sock, n):
    out = b""
    while len(out) < n:
        d = sock.recv(n - len(out))
        if not d:
            break
        out += d
    return out


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.b = load_bridge()
        self.b.HOLD = 0.4          # seconds a /down request waits for data
        self.b.WRITE_WAIT = 0.4    # seconds an /up request waits for room towards sshd
        self.b.REAP_EVERY = 0.1
        self.b.log = lambda *a: None
        self.backend = Backend()
        self.server = self.b.Bridge(0, self.backend.port)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.sid = secrets.token_urlsafe(32)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.backend.close()

    def call(self, what, body=b"", offset=None, sid=None, method="POST", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"X-Funnelate-Session": sid or self.sid}
        if offset is not None:
            h["X-Funnelate-Offset"] = str(offset)
        h.update(headers or {})
        c.request(method, "/" + what, body=body, headers=h)
        r = c.getresponse()
        r.data = r.read()
        c.close()
        return r

    def raw(self, data):
        """send bytes as they are and return the whole answer"""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(data)
        out = b""
        try:
            while b"\r\n\r\n" not in out:
                d = s.recv(65536)
                if not d:
                    break
                out += d
        finally:
            s.close()
        return out


class Stream(BridgeCase):
    def test_bytes_go_both_ways(self):
        self.assertEqual(self.call("open").status, 200)
        r = self.call("up", b"hello", 0)
        self.assertEqual((r.status, r.getheader("X-Funnelate-Ack")), (200, "5"))
        self.assertEqual(recv_exact(self.backend.conn(), 5), b"hello")
        self.backend.conn().sendall(b"world")
        r = self.call("down", offset=0)
        self.assertEqual((r.status, r.data, r.getheader("X-Funnelate-Offset")), (200, b"world", "0"))

    def test_every_answer_has_a_length_and_forbids_caching(self):
        self.call("open")
        self.backend.conn().sendall(b"x")
        r = self.call("down", offset=0)
        self.assertEqual(r.getheader("Content-Length"), "1")
        self.assertIsNone(r.getheader("Transfer-Encoding"))
        self.assertEqual(r.getheader("Cache-Control"), "no-store")
        self.assertEqual(r.getheader("X-Funnelate"), "1")

    def test_repeated_open_keeps_one_connection(self):
        self.call("open")
        self.call("open")
        self.backend.conn()
        time.sleep(0.1)
        self.assertEqual(len(self.backend.conns), 1)

    def test_repeated_up_is_applied_once(self):
        self.call("open")
        self.call("up", b"abc", 0)
        r = self.call("up", b"abc", 0)
        self.assertEqual((r.status, r.getheader("X-Funnelate-Ack")), (200, "3"))
        self.call("up", b"cdef", 2)      # overlaps one byte
        self.assertEqual(recv_exact(self.backend.conn(), 6), b"abcdef")

    def test_up_with_a_gap_is_refused_and_writes_nothing(self):
        self.call("open")
        r = self.call("up", b"zzz", 7)
        self.assertEqual((r.status, r.getheader("X-Funnelate-Ack")), (409, "0"))
        self.call("up", b"ok", 0)
        self.assertEqual(recv_exact(self.backend.conn(), 2), b"ok")

    def test_repeated_down_returns_the_same_bytes(self):
        self.call("open")
        self.backend.conn().sendall(b"first")
        self.assertEqual(self.call("down", offset=0).data, b"first")
        self.backend.conn().sendall(b"second")
        self.assertEqual(self.call("down", offset=0).data, b"first")
        self.assertEqual(self.call("down", offset=5).data, b"second")

    def test_down_can_acknowledge_part_of_an_answer(self):
        self.call("open")
        self.backend.conn().sendall(b"abcdef")
        self.call("down", offset=0)
        self.assertEqual(self.call("down", offset=4).data, b"ef")

    def test_down_outside_the_kept_range_is_refused(self):
        self.call("open")
        self.backend.conn().sendall(b"abc")
        self.call("down", offset=0)
        self.call("down", offset=3)
        self.assertEqual(self.call("down", offset=0).status, 409)
        self.assertEqual(self.call("down", offset=99).status, 409)

    def test_down_without_data_answers_empty_after_the_hold(self):
        self.call("open")
        t = time.monotonic()
        r = self.call("down", offset=0)
        self.assertEqual((r.status, r.data, r.getheader("X-Funnelate-Eof")), (200, b"", None))
        self.assertLess(0.3, time.monotonic() - t)
        self.assertLess(time.monotonic() - t, 2)

    def test_down_wakes_up_when_data_arrives(self):
        self.b.HOLD = 5
        self.call("open")
        threading.Timer(0.2, lambda: self.backend.conn().sendall(b"now")).start()
        t = time.monotonic()
        self.assertEqual(self.call("down", offset=0).data, b"now")
        self.assertLess(time.monotonic() - t, 2)

    def test_second_down_does_not_outwait_its_own_hold(self):
        self.b.HOLD = 1
        self.call("open")
        threading.Thread(target=self.call, args=("down",), kwargs={"offset": 0}).start()
        time.sleep(0.6)
        t = time.monotonic()
        self.assertEqual(self.call("down", offset=0).status, 200)
        self.assertLess(time.monotonic() - t, 1.4)

    def test_eof_comes_only_after_the_last_byte(self):
        self.call("open")
        self.backend.conn().sendall(b"bye")
        self.backend.conn().close()
        r = self.call("down", offset=0)
        self.assertEqual(r.data, b"bye")
        r = self.call("down", offset=3)
        self.assertEqual((r.status, r.data, r.getheader("X-Funnelate-Eof")), (200, b"", "1"))
        r = self.call("down", offset=3)      # the eof answer can be repeated too
        self.assertEqual((r.status, r.getheader("X-Funnelate-Eof")), (200, "1"))

    def test_up_acknowledges_only_what_the_other_side_took(self):
        self.call("open")
        self.backend.conn()                  # accepted, never read
        sent, chunk = 0, b"x" * self.b.MAX_BODY
        for _ in range(40):
            r = self.call("up", chunk, sent)
            self.assertEqual(r.status, 200)
            ack = int(r.getheader("X-Funnelate-Ack"))
            if ack < sent + len(chunk):
                break
            sent = ack
        else:
            self.fail("never pushed back")
        self.assertEqual(len(recv_exact(self.backend.conn(), ack)), ack)

    def test_up_after_the_other_side_closed_says_eof(self):
        self.call("open")
        self.backend.conn().close()
        off = 0
        for _ in range(5):
            r = self.call("up", b"x", off)
            if r.getheader("X-Funnelate-Eof"):
                break
            off = int(r.getheader("X-Funnelate-Ack"))
            time.sleep(0.05)
        self.assertEqual((r.status, r.getheader("X-Funnelate-Eof")), (200, "1"))

    def test_close_hangs_up_and_forgets_the_session(self):
        self.call("open")
        c = self.backend.conn()
        self.assertEqual(self.call("close").status, 200)
        self.assertEqual(c.recv(1), b"")
        self.assertEqual(self.call("down", offset=0).status, 410)
        self.assertEqual(self.call("close").status, 200)


    def test_dropping_a_session_is_not_reported_as_eof(self):
        self.b.HOLD = 5
        self.call("open")
        self.backend.conn()
        threading.Timer(0.2, self.server.drop, (self.sid, "test")).start()
        r = self.call("down", offset=0)
        self.assertEqual((r.status, r.getheader("X-Funnelate-Eof")), (410, None))


class Refusals(BridgeCase):
    def test_unknown_session(self):
        self.call("open")
        other = secrets.token_urlsafe(32)
        self.assertEqual(self.call("down", offset=0, sid=other).status, 410)
        self.assertEqual(self.call("up", b"x", 0, sid=other).status, 410)
        self.assertEqual(len(self.backend.conns), 1)

    def test_malformed_session_or_offset(self):
        for sid in ("short", "x" * 44, "é" * 43, "a" * 42 + "/"):
            self.assertEqual(self.call("open", sid=sid.encode("latin-1", "replace")).status, 400, sid)
        self.call("open")
        for off in ("-1", "1e3", "", " ", "9" * 30, "+1", "٣"):
            self.assertEqual(self.call("down", headers={"X-Funnelate-Offset": off.encode()}).status, 400, off)
        self.assertEqual(self.call("down").status, 400)

    def test_other_paths_and_methods(self):
        self.assertEqual(self.call("").status, 404)
        self.assertEqual(self.call("open/x").status, 404)
        self.assertEqual(self.call("open?x=1").status, 404)
        self.assertEqual(self.call("open", method="GET").status, 405)
        self.assertEqual(self.call("open", method="OPTIONS").status, 405)
        self.assertEqual(self.backend.conns, [])

    def test_body_over_the_limit(self):
        self.call("open")
        self.assertEqual(self.call("up", headers={"Content-Length": str(self.b.MAX_BODY + 1)}, offset=0).status, 413)

    def test_session_limit(self):
        self.b.MAX_SESSIONS = 2
        sids = [secrets.token_urlsafe(32) for _ in range(3)]
        self.assertEqual([self.call("open", sid=s).status for s in sids], [200, 200, 503])
        self.assertEqual(self.call("open", sid=sids[0]).status, 200)   # repeating an open one still works
        self.call("close", sid=sids[0])
        self.assertEqual(self.call("open", sid=sids[2]).status, 200)

    def test_connection_limit(self):
        self.b.MAX_CONNECTIONS = 3
        idle = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(3)]
        time.sleep(0.2)
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        self.assertEqual(s.recv(1), b"")     # closed at once, not queued
        s.close()
        idle.pop().close()
        time.sleep(0.2)
        self.assertEqual(self.call("open").status, 200)
        for i in idle:
            i.close()

    def test_sshd_down(self):
        self.backend.sock.shutdown(socket.SHUT_RDWR)
        self.backend.sock.close()
        self.assertEqual(self.call("open").status, 502)
        self.assertEqual(self.call("down", offset=0).status, 410)

    def test_idle_session_is_dropped(self):
        self.b.IDLE = 0.3
        self.call("open")
        c = self.backend.conn()
        self.assertEqual(c.recv(1), b"")
        self.assertEqual(self.call("down", offset=0).status, 410)

    def test_session_in_use_is_not_dropped(self):
        self.b.IDLE = 0.3
        self.b.HOLD = 1
        self.call("open")
        self.assertEqual(self.call("down", offset=0).status, 200)
        self.assertEqual(self.call("down", offset=0).status, 200)

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")


class Framing(BridgeCase):
    def head(self, *lines, what="up"):
        return "\r\n".join([f"POST /{what} HTTP/1.1", "Host: x", f"X-Funnelate-Session: {self.sid}",
                            "X-Funnelate-Offset: 0", *lines, "", ""]).encode()

    def test_chunked_body(self):
        self.call("open")
        out = self.raw(self.head("Transfer-Encoding: chunked") + b"3\r\nabc\r\n2;x=y\r\nde\r\n0\r\n\r\n")
        self.assertIn(b" 200 ", out.split(b"\r\n")[0])
        self.assertEqual(recv_exact(self.backend.conn(), 5), b"abcde")

    def test_bad_framing_is_refused_and_the_connection_closed(self):
        self.call("open")
        for lines, body in ((("Transfer-Encoding: chunked", "Content-Length: 3"), b"0\r\n\r\n"),
                            (("Content-Length: 3", "Content-Length: 4"), b"abcd"),
                            (("Content-Length: +3",), b"abc"),
                            (("Transfer-Encoding: gzip, chunked",), b"0\r\n\r\n"),
                            (("Transfer-Encoding: chunked",), b"zz\r\nabc\r\n0\r\n\r\n"),
                            (("Transfer-Encoding: chunked",), b"3\r\nabcXX0\r\n\r\n")):
            out = self.raw(self.head(*lines) + body)
            self.assertIn(b" 400 ", out.split(b"\r\n")[0], lines)
            self.assertIn(b"connection: close", out.lower(), lines)
        self.assertEqual(self.call("up", b"", 0).getheader("X-Funnelate-Ack"), "0")

    def test_chunked_body_over_the_limit(self):
        self.call("open")
        out = self.raw(self.head("Transfer-Encoding: chunked") + b"%x\r\n" % (self.b.MAX_BODY + 1))
        self.assertIn(b" 413 ", out.split(b"\r\n")[0])

    def test_half_received_body_is_discarded(self):
        self.call("open")
        s = socket.create_connection(("127.0.0.1", self.port))
        s.sendall(self.head("Content-Length: 10") + b"12345")
        s.close()
        time.sleep(0.1)
        self.assertEqual(self.call("up", b"real", 0).getheader("X-Funnelate-Ack"), "4")
        self.assertEqual(recv_exact(self.backend.conn(), 4), b"real")

    def test_expect_continue(self):
        self.call("open")
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(self.head("Content-Length: 2", "Expect: 100-continue"))
        self.assertIn(b" 100 ", s.recv(1000))
        s.sendall(b"hi")
        self.assertIn(b" 200 ", s.recv(1000))
        s.close()

    def test_several_requests_on_one_connection(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"X-Funnelate-Session": self.sid}
        for what, body, off in (("open", b"", None), ("up", b"ab", 0), ("up", b"cd", 2)):
            c.request("POST", "/" + what, body=body, headers={**h, **({} if off is None else {"X-Funnelate-Offset": str(off)})})
            sock = c.sock
            r = c.getresponse(); r.read()
            self.assertEqual(r.status, 200)
            self.assertIs(c.sock, sock)
        c.close()
        self.assertEqual(recv_exact(self.backend.conn(), 4), b"abcd")


if __name__ == "__main__":
    unittest.main()
