# Operating FUNNELATE

## Install

```bash
sudo git clone https://github.com/Neguiolidas/funnelate /opt/funnelate
cd /opt/funnelate && sudo bash install.sh
```

Prerequisites on the tailnet: HTTPS certificates enabled, the `funnel` node attribute for this machine, and the chosen port among the allowed Funnel ports. Setup checks this and stops if something is missing.

The config ends up in `/etc/funnelate/<user>.conf` (root 0600). To change ports or limits, run `uninstall.sh`, edit the file and run `sudo bash setup.sh <user>`.

## Hand the secrets to the agent

- **Secret path:** `sudo cat /root/funnelate/<user>.path`. Put it in the agent's secret store, not in a message.
- **Host key fingerprint:** printed in the RESULT block and by `check.sh`. It is public, and the agent pins it.
- **Private key:** stays with the agent. You only ever handle the public key.

## Agent side

Copy `client/ssh_config.example`, then fill in the host name, user, key, Funnel port, the file that holds the path, and the fingerprint. `ws-proxy.js` needs Node 22 or newer. `pin-hostkey.sh` rejects any host key except the pinned one.

First login checklist:
- the WebSocket answers 101 and the host key matches;
- `id` shows only the expected groups, and `sudo -n -l` is refused;
- `ssh -W`, `-L`, `-R` and `-D` are refused.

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
