"""Console entry points: run the two scripts the machine side uses, byte for byte.

`pip install funnelate` puts tsfunnel.py and http-bridge.py in the same bin folder as
these commands (see script-files in pyproject.toml), so the code that runs is the code
whose sha256 the release pins.
"""
import os
import sys
import sysconfig


def _run(script):
    here = sysconfig.get_path("scripts")
    path = os.path.join(here, script)
    if not os.path.isfile(path):
        sys.exit(f"funnelate: {script} is not next to {sys.executable}; reinstall the package")
    os.execv(sys.executable, [sys.executable, path, *sys.argv[1:]])


def tsfunnel():
    """Publish and inspect the Funnel path through the local tailscaled API."""
    _run("tsfunnel.py")


def bridge():
    """Carry TCP to the agent sshd inside ordinary HTTP requests (HTTPS transport)."""
    _run("http-bridge.py")
