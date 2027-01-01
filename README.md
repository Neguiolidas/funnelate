# FUNNELATE

Secure SSH access for AI agents that can only reach your machine over HTTPS.

Many agents run in sandboxes that allow outbound HTTPS and nothing else: no raw TCP, no VPN client, no inbound path. FUNNELATE gives such an agent a real SSH shell on a Linux machine through [Tailscale Funnel](https://tailscale.com/kb/1223/funnel). The agent opens a WebSocket to a secret HTTPS path or, where the sandbox blocks WebSocket, sends plain HTTPS requests to it. A bridge carries the connection to a **dedicated sshd that listens only on 127.0.0.1**. On the other end is a regular account with no sudo, key-only login and no port forwarding. Your main sshd is never touched, and there are no router ports to open.

```
agent --wss--> https://<node>.<tailnet>.ts.net:8443/<secret path>
      --> tailscaled (Funnel) --> 127.0.0.1:8022 (websockify or http-bridge.py)
      --> 127.0.0.1:2222 (dedicated sshd) --> agent account
```

## Why

- **HTTPS only on the agent side:** if the agent can make an HTTPS request, it can get a shell. Funnel handles TLS and reachability, with no router ports and no public IP.
- **Main sshd untouched:** the agent gets its own sshd and its own config, so you can't lock yourself out.
- **Proof before exposure:** setup proves the local chain exactly (files, units, processes, listeners, effective config) and only then publishes. If anything fails, it undoes what it created.
- **Small blast radius:** no sudo, no extra groups, no forwarding, and an optional CPU/memory/task ceiling.

## Quick start

Requirements: Debian/Ubuntu with systemd, `openssh-server`, Python 3, `websockify` (WebSocket transport only), and Tailscale with HTTPS and Funnel enabled for the node.

```bash
sudo git clone https://github.com/Neguiolidas/funnelate /opt/funnelate
cd /opt/funnelate
sudo bash install.sh
```

The installer asks for the agent user, the agent's public key, the transport, the ports and the resource ceiling, then runs `setup.sh`. At the end it prints the host key fingerprint and where the secret path is stored (`/root/funnelate/<user>.path`). Give the agent both through its secret store, or encrypted by `handoff.sh`, never readable in a chat message.

### Which transport?

| | WebSocket (default) | HTTPS |
|---|---|---|
| The sandbox must allow | WebSocket, on the chosen port | POST requests; usually only port 443 is open |
| Bridge / client | websockify / `client/ws-proxy.js` | `http-bridge.py` / `client/https-proxy.js` |
| Typing latency | one round trip | the same |
| Large transfers | faster | about 1.5 times slower (measured at 100 ms round trip) |
| Short network drops | end the session | the session continues, up to about 100 s |

If port 443 already publishes something else on Funnel, the installer can add the agent's path next to it without touching the rest.

On the agent side, run `node client/funnelate.js`: it creates the keys, prints the one command you run on the machine, and writes the ssh config with the host key pinned. `client/` is also a Claude plugin, whose skill takes an agent through those steps. To install it, add `Neguiolidas/funnelate` as a marketplace in the Plugins page of the Claude app, or in Claude Code:

```
/plugin marketplace add Neguiolidas/funnelate
/plugin install funnelate@funnelate
```

To set it up by hand, see `client/ssh_config.example`.

## Day to day

| | |
|---|---|
| `sudo bash check.sh <user>` | read-only health check; proves the chain again |
| `sudo bash handoff.sh '<seal key>' '<ssh key>'` | gives the agent its connection data, encrypted; replaces its SSH key if it is a new one |
| `sudo bash uninstall.sh <user>` | removes the Funnel path first, then everything setup created |

## Docs

- [How it works](docs/HOW-IT-WORKS.md): the chain, what is proven and why, the rollback rules
- [Operations](docs/OPERATIONS.md): install, client setup, key and path rotation, optional `su` to the owner's account
- [Guia em português](docs/guia-pt-BR.md)

## License

Apache 2.0. See [LICENSE](LICENSE).
