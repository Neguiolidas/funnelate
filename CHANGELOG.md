# Changelog

## 0.3.0 (2027-01-01)

- **Claude plugin** in `client/`: the client, a skill that takes an agent from no keys to a checked login, and `funnelate.js`, the script that does the mechanical parts (test the way out, create the keys, print the owner's command, open the encrypted line, write the ssh config, run the first-login checklist). The repository is its own plugin marketplace: `Neguiolidas/funnelate`.
- **`handoff.sh`**: one command for the owner. It encrypts the host, port, account, host key fingerprint and path to the agent's seal key, and authorizes the agent's new SSH key if it changed. Works with installs from 0.1.0 on; nothing has to be reinstalled.
- **On PyPI:** `pip install funnelate` brings the two programs the machine side runs (`funnelate-tsfunnel`, `funnelate-bridge`), installed from the same files this release pins by sha256. A `v*` tag publishes from `.github/workflows/release.yml` by trusted publishing (OIDC, no token).
- **The scripts that run as root choose their own environment:** a fixed `PATH`, and none of the variables that could make openssl, Python or mktemp use something of the caller's. Before, `sudo -E` passed them on.
- Tests: they use port 10000 when 8443 is taken, and the terminal test no longer needs a newline after `tty`, which the uutils of Ubuntu 26.04 leaves out.

## 0.2.1 (2027-01-01)

- Fixed: after setup stopped at its checks, or after an uninstall, `install.sh` sent you to `uninstall.sh`, which refused for lack of a manifest. It now sees that nothing is installed and offers to replace the config.
- Docs: how to check that the agent's sandbox reaches the machine before installing, what to do when setup stops at its checks, and how to replace the key of an agent whose machine was replaced.

## 0.2.0 (2027-01-01)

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
