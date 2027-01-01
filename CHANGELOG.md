# Changelog

## 0.1.0

First public release of FUNNELATE. It generalizes a setup that was reviewed and run on a real machine:
- interactive `install.sh`, `setup.sh` with proof before publishing and a single rollback, `check.sh` and `uninstall.sh`;
- exact checks of the chain, including the listener title OpenSSH writes;
- optional CPU, memory and task ceiling for the agent account;
- client helpers: a WebSocket ProxyCommand and a host key pin.
