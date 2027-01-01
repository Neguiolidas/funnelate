"""install.sh when a config is already there. Runs a copy whose system paths point into a temporary
directory, with setup.sh and the system programs replaced by stubs. Needs root, like install.sh."""
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
USER = "nobody"                                    # exists everywhere, so no account is created
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test"
ANSWERS = [KEY, "https", "2223", "8023", "443", "no", "yes"]


@unittest.skipUnless(os.getuid() == 0 and shutil.which("ssh-keygen"), "needs root and ssh-keygen")
class Install(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo, stubs = self.tmp / "repo", self.tmp / "bin"
        for d in (self.repo, stubs, self.tmp / "etc/funnelate", self.tmp / "etc/ssh", self.tmp / "etc/systemd/system", self.tmp / "root/funnelate"):
            d.mkdir(parents=True)
        text = (ROOT / "install.sh").read_text()
        for p in ("/etc/funnelate", "/etc/ssh", "/etc/systemd", "/root/funnelate"):
            text = text.replace(p, f"{self.tmp}{p}")
        self.assertEqual(text.count("\nPATH=/"), 1)
        text = text.replace("\nPATH=/", f"\nPATH={stubs}:/")           # install.sh ignores the caller's PATH, so the stubs go in its own
        files = {"install.sh": text, "setup.sh": 'echo "SETUP $1"\n', "tsfunnel.py": "raise SystemExit(0)\n",
                 "http-bridge.py": "", "check.sh": "", "uninstall.sh": ""}
        for name, body in files.items():
            (self.repo / name).write_text(body); (self.repo / name).chmod(0o644)
        for name in ("sshd", "tailscale", "ss"):
            (stubs / name).write_text("#!/bin/sh\n"); (stubs / name).chmod(0o755)
        self.env = dict(os.environ)
        self.conf = self.tmp / f"etc/funnelate/{USER}.conf"

    def install(self, *answers):
        r = subprocess.run(["bash", self.repo / "install.sh"], input="\n".join([USER, *answers]) + "\n",
                           env=self.env, text=True, capture_output=True, timeout=30)
        return r.returncode, r.stdout + r.stderr

    def test_first_install(self):
        rc, out = self.install(*ANSWERS)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"SETUP {USER}", out)
        self.assertIn("TRANSPORT=https\n", self.conf.read_text())

    def test_leftover_config_is_replaced(self):
        self.conf.write_text("FUNNEL_PORT=8443\n")
        rc, out = self.install("yes", *ANSWERS)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"SETUP {USER}", out)
        text = self.conf.read_text()
        self.assertIn("FUNNEL_PORT=443\n", text); self.assertNotIn("8443", text)
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o600)

    def test_leftover_config_is_kept_on_no(self):
        for answers in (["no"], ["yes", *ANSWERS[:-1], "no"]):      # refused at once, or at the final confirmation
            self.conf.write_text("old\n")
            rc, out = self.install(*answers)
            self.assertEqual(rc, 1, out)
            self.assertNotIn("SETUP", out)
            self.assertEqual(self.conf.read_text(), "old\n")

    def test_an_install_in_place_is_refused(self):
        for p in (f"etc/funnelate/{USER}.manifest", f"etc/systemd/system/funnelate-{USER}-sshd.service",
                  f"etc/ssh/funnelate-{USER}-http-bridge.py", f"root/funnelate/{USER}.path"):
            self.conf.write_text("old\n")
            (self.tmp / p).write_text("")
            rc, out = self.install("yes", *ANSWERS)
            self.assertEqual(rc, 1, out)
            self.assertIn("already installed", out)
            self.assertEqual(self.conf.read_text(), "old\n")
            (self.tmp / p).unlink()

    def test_symlinked_config_is_refused(self):
        target = self.tmp / "target"; target.write_text("old\n")
        self.conf.symlink_to(target)
        rc, out = self.install("yes", *ANSWERS)
        self.assertEqual(rc, 1, out)
        self.assertEqual(target.read_text(), "old\n")

    def test_runs_nothing_from_the_callers_environment(self):
        evil = self.tmp / "evil"; evil.mkdir(); ran = evil / "RAN"
        for name in ("id", "stat", "dirname", "python3", "ssh-keygen", "sudo", "ss", "systemctl", "sha256sum", "cut", "tailscale"):
            (evil / name).write_text(f'#!/bin/sh\necho {name} >> {ran}\n'); (evil / name).chmod(0o755)
        (evil / "sitecustomize.py").write_text(f"open({str(ran)!r}, 'a').write('python')\n")
        self.env.update(PATH=f"{evil}:{os.environ['PATH']}", PYTHONPATH=str(evil))
        rc, out = self.install(*ANSWERS)
        self.assertEqual(rc, 0, out); self.assertFalse(ran.exists(), ran.exists() and ran.read_text())
        # the other root scripts stop at the missing config, after their first checks
        here = self.tmp / "real"; here.mkdir()
        for name in ("setup.sh", "uninstall.sh", "check.sh", "handoff.sh", "tsfunnel.py", "http-bridge.py"):
            shutil.copy(ROOT / name, here); (here / name).chmod(0o644)
        for name in ("setup.sh", "uninstall.sh", "check.sh"):
            r = subprocess.run(["bash", here / name, "no-such-user-x"], env=self.env, text=True, capture_output=True, timeout=30)
            self.assertIn("no-such-user-x.conf must exist", r.stderr)
            self.assertFalse(ran.exists(), ran.exists() and ran.read_text())

    def test_every_root_script_sets_its_environment_first(self):
        for name in ("install.sh", "setup.sh", "uninstall.sh", "check.sh", "handoff.sh"):
            code = [line for line in (ROOT / name).read_text().splitlines() if line and not line.startswith("#")]
            self.assertRegex(code[0], "^set "); i = code.index("PATH=/usr/sbin:/usr/bin:/sbin:/bin; export PATH")
            self.assertLessEqual(set(line.split()[0] for line in code[:i]), {"set", "umask"}, name)
            self.assertTrue(code[i + 1].startswith("unset CDPATH TMPDIR OPENSSL_CONF"), name)


if __name__ == "__main__":
    unittest.main()
