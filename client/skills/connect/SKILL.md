---
name: connect
description: Use when you need a shell or files on the owner's own Linux machine, VM or server from a sandbox that only lets HTTPS out, when the owner mentions funnelate or sends a "funnelate1:" line, or when a funnelate login that used to work fails (Permission denied (publickey), missing keys, HTTP 404 "not from the bridge") or this sandbox was replaced.
---

# Connecting through funnelate

funnelate gives you an SSH login on your owner's machine over plain HTTPS. You hold the keys, and the owner runs one command on the machine. Each account there takes **one key at a time**, so it serves one sandbox at a time. One script does the mechanical parts:

```bash
node "${CLAUDE_PLUGIN_ROOT}/funnelate.js"
```

If that variable is empty, the script is two folders above this file. **Start by running it with no arguments, every time.** It says what is already done and prints the next command. Follow it until `check` says `Ready`.

## First time, or after this sandbox was replaced

1. **Ask the owner, in one message, for what this session does not know:** the exact host name (`<node>.<tailnet>.ts.net`), whether funnelate is already installed there, and whether another agent or another session of yours is using it now.
2. **If someone is using it, do not go past `reach`:** your key would take their login away. Give the owner these choices, in this order:
   - the one who is connected runs the command for you, when one command is all you need;
   - you wait until they are done and take the account over, and they need a new `request` to come back;
   - the owner creates a second account with `sudo bash /opt/funnelate/install.sh`, another user name and two free loopback ports, and from then on adds `-u <user>` after `handoff.sh`.
3. **Run `reach <host>`.** `BLOCKED` means the owner has to allow that host in this sandbox's network settings. Wait until they do.
4. **Run `request`.** It prints two blocks for the owner, A (install) and B (authorize your key). Send B whole, in a code block, with A before it only if funnelate is not installed. Say what B does, as the script words it, including that it replaces the key in use. If this sandbox is temporary, say that the keys go with it and that B is then run once more, with nothing to reinstall.
5. **Give the answer to `open`** on stdin. The `funnelate1:` line is enough, and it may be wrapped:
   ```bash
   node "${CLAUDE_PLUGIN_ROOT}/funnelate.js" open <<'EOF'
   funnelate1:...
   EOF
   ```
6. **Run `check`.** Any `BAD` line goes to the owner before you do anything else there.

## Working there

```bash
ssh -F ~/.funnelate/config box 'cd project && git status'
scp -F ~/.funnelate/config file box:
```

Each `ssh` opens a new connection, which takes a few seconds, so put related commands in one call. It is the owner's real machine: what you change there stays. If the plugin was updated and `ssh` no longer finds its files, run the script with no arguments to rewrite the config.

When the owner no longer wants this access, they run `sudo bash /opt/funnelate/uninstall.sh <user>`.

## What stays where

| | |
|---|---|
| Your two public keys, the `funnelate1:` line | fine in the chat |
| `~/.funnelate`: private keys, path, config | only on this sandbox's own disk |
| The host name | not in memory, notes or files others read; ask for it again |

In a note for your next session, say this about the access and no more: "The owner's machine is reached with funnelate, already installed there. Use the `connect` skill from the start: keys do not survive a replaced sandbox."

Do not print, copy or back up `~/.funnelate` to a shared folder, a repository or memory, not even to survive a replaced sandbox: whoever reads it gets the login. New keys cost the owner one command.

## When it fails

| Message | What to do |
|---|---|
| `Permission denied (publickey)` | another sandbox may have taken the account: ask, as in step 2, before `request` |
| `this line does not open with the seal key here` | the line is cut or belongs to earlier keys: `request` again |
| `HTTP 404, not from the bridge` | the path changed: the owner runs the command again |
| `did not show the pinned host key` | stop and ask the owner; never turn host key checking off |
| `the bridge cannot reach the agent sshd` | the owner runs `sudo bash /opt/funnelate/check.sh <user>` |
