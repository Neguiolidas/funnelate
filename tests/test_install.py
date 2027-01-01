"""install.sh when a config is already there. Runs a copy whose system paths point into a temporary
directory, with setup.sh and the system programs replaced by stubs. Needs root, like install.sh."""
import os, pathlib, shutil, subprocess, tempfile, unittest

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
        files = {"install.sh": text, "setup.sh": 'echo "SETUP $1"\n', "tsfunnel.py": "raise SystemExit(0)\n",
                 "http-bridge.py": "", "check.sh": "", "uninstall.sh": ""}
        for name, body in files.items():
            (self.repo / name).write_text(body); (self.repo / name).chmod(0o644)
        for name in ("sshd", "tailscale", "ss"):
            (stubs / name).write_text("#!/bin/sh\n"); (stubs / name).chmod(0o755)
        self.env = dict(os.environ, PATH=f"{stubs}:{os.environ['PATH']}")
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


if __name__ == "__main__":
    unittest.main()
