"""handoff.sh on the machine's side and client/funnelate.js on the agent's side, joined to a real ssh and sshd
by the real bridge. handoff.sh runs as a copy whose system paths point into a temporary directory, with
tailscale replaced by a stub. Needs root, like handoff.sh."""
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import time
import unittest

import test_https_client as https
from test_https_client import ROOT, ClientCase, ConnectProxy

USER = "root"                                       # the account the test sshd lets in
HOST = "box.tailnet-name.example"                   # the CONNECT proxy takes any name to this machine, as a sandbox's would


def text(f):
    return pathlib.Path(f).read_text()


@unittest.skipUnless(os.getuid() == 0, "needs root")
class Case(ClientCase):
    def setUp(self):
        super().setUp()
        crt, key = self.tmp / "named.crt", self.tmp / "named.key"
        if not crt.exists():
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                            "-subj", "/CN=x", "-addext", f"subjectAltName=DNS:{HOST}", "-keyout", key, "-out", crt], check=True, capture_output=True)
        self.front.ctx.load_cert_chain(crt, key)
        self.proxy = ConnectProxy().start()
        self.addCleanup(self.proxy.stop)
        self.top = t = self.tmp / f"case-{self.id().rsplit('.', 1)[1]}"
        for d in ("etc/funnelate", f"etc/ssh/funnelate-{USER}-keys", "root/funnelate", "bin", "repo"):
            (t / d).mkdir(parents=True)
        s = text(ROOT / "handoff.sh")
        for p in ("/etc/funnelate", "/etc/ssh", "/root/funnelate"):
            s = s.replace(p, f"{t}{p}")
        self.assertEqual(s.count("\nPATH=/"), 1)
        s = s.replace("\nPATH=/", f"\nPATH={t}/bin:/")       # handoff.sh ignores the caller's PATH, so the stubs go in its own
        (t / "repo/handoff.sh").write_text(s)
        self.stub(HOST + ".")
        self.conf = t / f"etc/funnelate/{USER}.conf"
        old = text(self.tmp / "agent.pub").strip()
        self.conf.write_text(f"# c\nAGENT_USER={USER}\nAGENT_KEY={old}\nFUNNEL_PORT={https.PORT}\nTRANSPORT=https\nLIMITS=no\n")
        self.conf.chmod(0o600)
        (t / f"etc/funnelate/{USER}.manifest").write_text("")
        (t / f"root/funnelate/{USER}.path").write_text(https.SECRET + "\n")
        shutil.copy(self.tmp / "host.pub", t / f"etc/ssh/funnelate-{USER}_host_ed25519_key.pub")
        self.authorized = t / f"etc/ssh/funnelate-{USER}-keys/{USER}"
        self.authorized.write_text(f"restrict,pty {old}\n")
        # the test sshd reads the file that handoff.sh changes
        (self.tmp / "authorized").unlink(); (self.tmp / "authorized").symlink_to(self.authorized)
        self.home = t / "agent"

    def stub(self, name):
        f = self.top / "bin/tailscale"
        f.write_text("#!/bin/sh\necho '%s'\n" % json.dumps({"Self": {"DNSName": name}})); f.chmod(0o755)

    def sandbox(self, proxy=None):
        return self.env(proxy or self.proxy, NODE_EXTRA_CA_CERTS=str(self.tmp / "named.crt"))

    def agent(self, *a, stdin="", home=None, proxy=None):
        e = self.sandbox(proxy)
        e["FUNNELATE_DIR"] = str(home or self.home)
        r = subprocess.run(["node", ROOT / "client/funnelate.js", *a], input=stdin, env=e, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr

    def keys(self, home=None):
        rc, out = self.agent("request", home=home)
        self.assertEqual(rc, 0, out)
        return re.search(r"handoff\.sh '([^']+)' '([^']+)'", out).groups()

    def owner(self, *a, **env):
        r = subprocess.run(["bash", self.top / "repo/handoff.sh", *a], capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, **env))
        return r.returncode, r.stdout + r.stderr

    def unchanged(self):
        before = text(self.conf), text(self.authorized)
        def check():
            self.assertEqual(before, (text(self.conf), text(self.authorized)))
            self.assertEqual([p.name for p in self.authorized.parent.iterdir()], [USER])
            self.assertEqual(len(list(self.conf.parent.iterdir())), 2)
        return check


class Handoff(Case):
    def test_from_nothing_to_a_checked_login(self):
        rc, out = self.agent()
        self.assertEqual(rc, 0, out); self.assertIn("No keys", out); self.assertIn("reach", out)
        seal, ssh = self.keys()
        rc, out = self.owner(seal, ssh)
        self.assertEqual(rc, 0, out); self.assertIn("replaced", out)
        self.assertEqual(text(self.authorized), f"restrict,pty {ssh}\n")
        self.assertIn(f"\nAGENT_KEY={ssh}\n", text(self.conf))
        self.assertIn("# c\nAGENT_USER", text(self.conf)); self.assertIn("LIMITS=no\n", text(self.conf))
        self.assertEqual(oct(self.conf.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(self.authorized.stat().st_mode & 0o777), "0o644")
        for hidden in (https.SECRET, HOST):
            self.assertNotIn(hidden, out)
        line = out.strip().split("\n")[-1]
        wrapped = "here it is:\n" + "\n".join(line[i:i + 70] for i in range(0, len(line), 70)) + "\n\nthanks, try now\n"
        rc, out = self.agent("open", stdin=wrapped)
        self.assertEqual(rc, 0, out)
        for hidden in (https.SECRET, HOST):
            self.assertNotIn(hidden, out)
        rc, out = self.agent("check")
        for good in ("logged in as root", "groups: root", "forwarding from here (-W, -L, -D) refused", "forwarding from there (-R) refused"):
            self.assertIn("ok   " + good, out)
        self.assertRegex(out, "ok   sudo refused[^$]*Ready|BAD  sudo is allowed")       # the account here is root: BAD where sudo exists
        r = subprocess.run(["ssh", "-F", self.home / "config", "box", "echo in; cat"], input=b"data", capture_output=True, env=self.sandbox(), timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, b"in\ndata"), r.stderr)
        for f in self.home.iterdir():
            self.assertTrue(f.suffix == ".pub" or f.stat().st_mode & 0o077 == 0, f)
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)

    def test_check_sees_an_account_that_may_forward(self):
        conf = self.tmp / "sshd.conf"; strict = text(conf)
        conf.write_text(strict.replace("AllowTcpForwarding no", "AllowTcpForwarding yes"))
        self.sshd.send_signal(signal.SIGHUP); time.sleep(0.5)
        try:
            rc, out = self.owner(*self.keys()); self.agent("open", stdin=out)
            self.authorized.write_text(text(self.authorized).replace("restrict,pty ", ""))
            rc, out = self.agent("check")
        finally:
            conf.write_text(strict); self.sshd.send_signal(signal.SIGHUP); time.sleep(0.5)
        self.assertEqual(rc, 1)
        self.assertIn("BAD  forwarding from here", out); self.assertIn("BAD  forwarding from there", out)

    def test_check_says_when_there_is_no_sudo(self):
        conf = self.tmp / "sshd.conf"; before = text(conf)
        few = self.top / "few"; few.mkdir()
        for name in ("id", "sh"):
            (few / name).symlink_to(shutil.which(name))
        rc, out = self.owner(*self.keys()); self.agent("open", stdin=out)
        conf.write_text(before + f"SetEnv PATH={few}\n")
        self.sshd.send_signal(signal.SIGHUP); time.sleep(0.5)
        try:
            rc, out = self.agent("check")
        finally:
            conf.write_text(before); self.sshd.send_signal(signal.SIGHUP); time.sleep(0.5)
        self.assertIn("there is no sudo", out); self.assertNotIn("sudo refused", out); self.assertIn("Ready", out)

    def test_replaced_sandbox_gets_in_and_the_old_one_does_not(self):
        for home in (self.top / "first", self.top / "second"):
            rc, out = self.owner(*self.keys(home)); self.assertEqual(rc, 0, out)
            rc, out = self.agent("open", stdin=out, home=home); self.assertEqual(rc, 0, out)
        rc, out = self.agent("check", home=self.top / "second")
        self.assertIn("ok   logged in", out)
        rc, out = self.agent("check", home=self.top / "first")
        self.assertEqual(rc, 1); self.assertIn("Permission denied", out); self.assertIn("handoff.sh", out)

    def test_same_key_changes_nothing(self):
        k = self.keys()
        self.owner(*k)
        check = self.unchanged()
        rc, out = self.owner("-u", USER, *k)
        self.assertEqual(rc, 0, out); self.assertIn("unchanged", out); self.assertIn("funnelate1:", out)
        check()

    def test_runs_nothing_from_the_callers_environment(self):
        evil = self.top / "evil"; evil.mkdir()
        for name in ("openssl", "tailscale", "ssh-keygen", "python3", "stat", "cut", "mktemp", "mv"):
            (evil / name).write_text(f"#!/bin/sh\ntouch {evil}/RAN\n"); (evil / name).chmod(0o755)
        (evil / "openssl.cnf").write_text("openssl_conf = missing_section\n")
        k = self.keys()
        rc, out = self.owner(*k, PATH=f"{evil}:{os.environ['PATH']}", OPENSSL_CONF=f"{evil}/openssl.cnf", TMPDIR=f"{evil}/none")
        self.assertEqual(rc, 0, out); self.assertFalse((evil / "RAN").exists())

    def test_interrupted_between_the_two_files(self):
        k = self.keys()
        mv = self.top / "bin/mv"
        for target, conf_changes in ((self.conf, False), (self.authorized, True)):
            before = text(self.conf), text(self.authorized)
            mv.write_text(f'#!/bin/sh\nfor a; do :; done\n[ "$a" = "{target}" ] && exit 1\nexec /bin/mv "$@"\n'); mv.chmod(0o755)
            rc, out = self.owner(*k)
            self.assertEqual(rc, 1, out); self.assertNotIn("funnelate1:", out)
            self.assertEqual(text(self.conf) != before[0], conf_changes)
            self.assertEqual(text(self.authorized), before[1])           # the old key still logs in
            self.assertEqual([p.name for p in self.authorized.parent.iterdir()], [USER])
        mv.unlink()
        rc, out = self.owner(*k); self.assertEqual(rc, 0, out)           # the same command finishes the job
        self.assertEqual(text(self.authorized), f"restrict,pty {k[1]}\n"); self.assertIn(f"AGENT_KEY={k[1]}\n", text(self.conf))

    def test_config_left_with_another_key_is_fixed(self):
        k = self.keys(); self.owner(*k)
        self.conf.write_text(re.sub("AGENT_KEY=.*", "AGENT_KEY=" + text(self.tmp / "agent.pub").strip(), text(self.conf)))
        rc, out = self.owner(*k); self.assertEqual(rc, 0, out)
        self.assertIn(f"AGENT_KEY={k[1]}\n", text(self.conf))

    def test_bad_arguments_change_nothing(self):
        seal, ssh = self.keys()
        subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", self.top / "k"], check=True, capture_output=True)
        small = subprocess.run(f"openssl pkey -in {self.top}/k -pubout -outform DER | base64 -w0", shell=True, capture_output=True, text=True).stdout
        check = self.unchanged()
        for args in ([], [seal], [ssh, seal], [seal[:-20], ssh], [seal, ssh + "\nssh-ed25519 AAAA x"], [seal, 'command="x" ' + ssh],
                     [small, ssh], [seal, "ssh-ed25519 AAAA agent"], ["-u", "other", seal, ssh], ["-u", "../x", seal, ssh], ["-u"]):
            rc, out = self.owner(*args)
            self.assertNotEqual(rc, 0, args); self.assertIn("STOP:", out); self.assertNotIn("funnelate1:", out)
            check()

    def test_a_host_name_problem_leaves_the_old_key(self):
        k = self.keys()
        check = self.unchanged()
        for name in ("", "a b.c", "x" * 60 + "." + "y" * 250):
            self.stub(name)
            rc, out = self.owner(*k)
            self.assertNotEqual(rc, 0); self.assertNotIn("funnelate1:", out)
            check()

    def test_config_of_0_1_0_means_websocket(self):
        self.conf.write_text(text(self.conf).replace("TRANSPORT=https\n", ""))
        rc, out = self.owner(*self.keys())
        rc, out = self.agent("open", stdin=out)
        self.assertEqual(rc, 0, out); self.assertIn("websocket transport", out)
        self.assertIn("ws-proxy.js", text(self.home / "config"))

    def test_which_agent(self):
        k = self.keys()
        (self.conf.parent / "two.manifest").write_text("")
        rc, out = self.owner(*k)
        self.assertEqual(rc, 1); self.assertIn("-u", out); self.assertIn("two", out)
        rc, out = self.owner("-u", USER, *k); self.assertEqual(rc, 0, out)

    def test_what_someone_else_can_write_is_refused(self):
        k = self.keys()
        for f in (self.conf, self.authorized):
            mode = f.stat().st_mode; f.chmod(0o666)
            rc, out = self.owner(*k); self.assertEqual(rc, 1); self.assertIn("not fully installed", out)
            f.chmod(mode)


class Agent(Case):
    def test_reach(self):
        p = str(https.PORT)
        rc, out = self.agent("reach", HOST, p); self.assertEqual(rc, 0, out); self.assertIn(f"REACHED on port {p}. (HTTP 404", out)
        rc, out = self.agent("reach", "other.example", p); self.assertEqual(rc, 1); self.assertRegex(out, "TLS|NO ANSWER")
        closed = ConnectProxy(status=403).start(); self.addCleanup(closed.stop)
        rc, out = self.agent("reach", HOST, p, proxy=closed); self.assertEqual(rc, 1); self.assertIn("BLOCKED", out)
        for bad in (["localhost"], [HOST, "22"], ["-x.y"], []):
            rc, out = self.agent("reach", *bad); self.assertEqual(rc, 1, bad)

    def test_line_for_other_keys(self):
        rc, line = self.owner(*self.keys(self.top / "first"))
        self.keys(self.top / "second")
        rc, out = self.agent("open", stdin=line, home=self.top / "second")
        self.assertEqual(rc, 1); self.assertIn("does not open", out)
        rc, out = self.agent("open", stdin="hello", home=self.top / "second"); self.assertEqual(rc, 1)
        rc, out = self.agent("open", stdin=line, home=self.top / "third"); self.assertIn("no keys", out)

    def test_request_keeps_the_keys(self):
        self.assertEqual(self.keys(), self.keys())

    def test_leftovers_of_a_killed_run(self):
        rc, line = self.owner(*self.keys())
        for name in ("path", "connection.json", "config"):
            (self.home / f"{name}.new").write_text("half")
        rc, out = self.agent("open", stdin=line); self.assertEqual(rc, 0, out)
        self.assertEqual([p.name for p in self.home.glob("*.new")], [])

    def test_the_owners_command_runs_the_release_not_main(self):
        v = "v" + json.loads(text(ROOT / "client/.claude-plugin/plugin.json"))["version"]
        rc, out = self.agent("request")
        command = re.search(r"^sudo git -C .*$", out, re.M).group(0)
        self.assertNotRegex(out, r"\bpull\b|\bmain\b"); self.assertIn(f"git clone -b {v} ", out)
        origin, copy = self.top / "origin", self.top / "copy"
        git = lambda *a: subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", *a], check=True, capture_output=True)
        commit = lambda words: ((origin / "handoff.sh").write_text(f"echo {words}\n"), git("-C", origin, "add", "."), git("-C", origin, "commit", "-m", words))
        origin.mkdir(); git("init", "-q", "-b", "main", origin); commit("installed"); git("clone", "-q", origin, copy)
        commit("release"); git("-C", origin, "tag", v); commit("later")
        r = subprocess.run(["bash", "-c", command.replace("sudo ", "").replace("/opt/funnelate", str(copy))], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, "release\n"), r.stderr)
        git("-C", origin, "tag", "-f", v)                                # a release that moved is refused
        r = subprocess.run(["bash", "-c", command.replace("sudo ", "").replace("/opt/funnelate", str(copy))], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0); self.assertNotIn("later", r.stdout)

    def test_not_inside_a_repository(self):
        (self.top / "work/.git").mkdir(parents=True)
        rc, out = self.agent("request", home=self.top / "work/a/keys")
        self.assertEqual(rc, 1); self.assertIn("git repository", out)
        self.assertFalse((self.top / "work/a").exists())

    def test_moved_plugin_rewrites_the_config(self):
        rc, line = self.owner(*self.keys())
        self.agent("open", stdin=line)
        moved = self.top / "new version %h"; shutil.copytree(ROOT / "client", moved)
        r = subprocess.run(["node", moved / "funnelate.js"], env=dict(self.sandbox(), FUNNELATE_DIR=str(self.home)), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(moved).replace("%", "%%"), text(self.home / "config"))
        r = subprocess.run(["ssh", "-F", self.home / "config", "box", "echo in"], capture_output=True, env=self.sandbox(), timeout=60)
        self.assertEqual(r.stdout, b"in\n", r.stderr)


class Plugin(unittest.TestCase):
    def test_version_is_the_one_in_the_changelog(self):
        v = json.loads(text(ROOT / "client/.claude-plugin/plugin.json"))["version"]
        self.assertEqual(v, re.search(r"^## (\S+)", text(ROOT / "CHANGELOG.md"), re.M).group(1))
        entry, = json.loads(text(ROOT / ".claude-plugin/marketplace.json"))["plugins"]
        self.assertEqual((entry["version"], entry["source"]), (v, "./client"))

    def test_claude_ai_accepts_the_folder(self):
        self.assertFalse((ROOT / "client/bin").exists(), "claude.ai refuses a plugin with a top-level bin folder")
        self.assertFalse([p for p in (ROOT / "client").rglob("*") if p.is_symlink()])


del ClientCase, Case                                 # bases only

if __name__ == "__main__":
    unittest.main()
