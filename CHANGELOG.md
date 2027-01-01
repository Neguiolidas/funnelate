# Changelog

## 0.2.0 (unreleased)

- **HTTPS transport** (`TRANSPORT=https`): SSH over ordinary HTTPS requests, for sandboxes whose proxy blocks WebSocket. New bridge `http-bridge.py` (Python standard library only) and client `client/https-proxy.js` (Node 18+, honors `HTTPS_PROXY`/`NO_PROXY`). WebSocket remains the default, and existing installs and configs keep working.
- **Shared Funnel port** (`FUNNEL_SHARED=yes`): adds the agent's path next to what the port already publishes, and uninstall removes only that path. A port that is private to the tailnet is never shared, because that would put its other paths on the internet.
- With the HTTPS transport, setup's public test goes all the way to the greeting of sshd.
- Fixed: `client/pin-hostkey.sh` was not executable, so `ssh_config.example` failed as written.
- Fixed: setup failed if `/run/sshd` did not exist yet (the main sshd had not run since boot).
- Tests in `tests/`: `python3 -m unittest discover -s tests`.

## 0.1.0

First public release of FUNNELATE. It generalizes a setup that was reviewed and run on a real machine:
- interactive `install.sh`, `setup.sh` with proof before publishing and a single rollback, `check.sh` and `uninstall.sh`;
- exact checks of the chain, including the listener title OpenSSH writes;
- optional CPU, memory and task ceiling for the agent account;
- client helpers: a WebSocket ProxyCommand and a host key pin.
