# Operating FUNNELATE

## Install

```bash
sudo git clone https://github.com/Neguiolidas/funnelate /opt/funnelate
cd /opt/funnelate && sudo bash install.sh
```

Prerequisites on the tailnet: HTTPS certificates enabled, the `funnel` node attribute for this machine, and the chosen port among the allowed Funnel ports. Setup checks this and stops if something is missing.

The config ends up in `/etc/funnelate/<user>.conf` (root 0600). To change the ports, the transport or the limits, run `uninstall.sh`, edit the file and run `sudo bash setup.sh <user>`.

Two optional keys, which configs from 0.1.0 do not have:

- `TRANSPORT=websocket` (default) or `https`.
- `FUNNEL_SHARED=no` (default) or `yes`, to add the path to a Funnel port that already publishes something else. See [Sharing a Funnel port](HOW-IT-WORKS.md#sharing-a-funnel-port).

## Hand the secrets to the agent

- **Secret path:** `sudo cat /root/funnelate/<user>.path`. Put it in the agent's secret store, not in a message.
- **Host key fingerprint:** printed in the RESULT block and by `check.sh`. It is public, and the agent pins it.
- **Private key:** stays with the agent. You only ever handle the public key.

If the agent has no secret store, it can receive the path encrypted to a key of its own. What travels is then useless to anyone else, even in a chat:

```bash
# agent, once: the private half stays where the agent keeps its SSH key
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out seal.key && openssl pkey -in seal.key -pubout -out seal.pub
# owner, on the machine, with the agent's seal.pub
sudo cat /root/funnelate/<user>.path | openssl pkeyutl -encrypt -pubin -inkey seal.pub -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 | base64 -w0
# agent, with that line in the file "sealed"
(umask 077; base64 -d sealed | openssl pkeyutl -decrypt -inkey seal.key -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 > path)
```

## Agent side

Copy `client/ssh_config.example`, then fill in the host name, user, key, Funnel port, the file that holds the path, and the fingerprint. `ws-proxy.js` needs Node 22 or newer. `https-proxy.js`, for the HTTPS transport, needs Node 18 or newer. It goes through the proxy in `HTTPS_PROXY` unless `NO_PROXY` covers the host, and if that proxy re-signs TLS, `NODE_EXTRA_CA_CERTS` must point to its CA file. `pin-hostkey.sh` rejects any host key except the pinned one.

First login checklist:
- the bridge answers (WebSocket: 101) and the host key matches;
- `id` shows only the expected groups, and `sudo -n -l` is refused;
- `ssh -W`, `-L`, `-R` and `-D` are refused.

When the HTTPS client cannot connect, it says why on stderr:

| Message | Meaning |
|---|---|
| `the proxy refused <host>:<port> (HTTP 403)` | the sandbox's network policy does not allow this host |
| `HTTP 404, not from the bridge` | wrong secret path, or the machine uses the WebSocket transport |
| `TLS certificate not trusted` | the proxy re-signs TLS and Node does not know its CA |
| `the bridge cannot reach the agent sshd` | `funnelate-<user>-sshd` is down |
| `the bridge has no room for another session` | 16 sessions are open; idle ones are freed after 120 s |
| `the session no longer exists` | the bridge restarted, or the network was down for over 2 minutes |

On the machine, `journalctl -u funnelate-<user>-bridge` shows each session opening and closing, with byte counts.

## Rotate

- **Agent key:** replace the line in `/etc/ssh/funnelate-<user>-keys/<user>` (`restrict,pty <new public key>`) and the `AGENT_KEY` in the config. Keep both in sync, because `check.sh` does not compare the key.
- **Funnel path:** `uninstall.sh`, then `setup.sh`. This generates a new path and a new host key.
- **Revoke everything:** `sudo bash uninstall.sh <user>`.

## Optional: working as the owner's account

If the owner wants the agent to work in their own account, do not widen the dedicated sshd. Instead:

1. The agent logs in as its own user.
2. In an **interactive** shell with a pty, it runs `su - <owner account>` and types the password from its secret store at the prompt.
3. `sudo` then works as the owner, with the same password.

Becoming the owner then takes two things: the agent's key and the owner's password. Run `su` inside an interactive shell. Run directly as a remote command, a Ctrl-C would take the whole session down.
