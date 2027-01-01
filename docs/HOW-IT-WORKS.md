# How FUNNELATE works

## The chain

1. **Funnel** publishes a single random path (`/h` + 40 characters, generated on the machine) on port 443, 8443 or 10000. It proxies to `http://127.0.0.1:<bridge port>`. `tsfunnel.py` writes the serve config through the local tailscaled API, with ETag/If-Match, and never uses `reset` or touches other entries. The path is read from a root 0600 file and never appears on a command line.
2. **Bridge:** `websockify 127.0.0.1:<bridge port> 127.0.0.1:<sshd port>`, in a systemd unit with `DynamicUser=yes` and `NoNewPrivileges=yes`.
3. **Dedicated sshd:** its own config (`/etc/ssh/sshd_config_funnelate_<user>`), its own host key, `ListenAddress 127.0.0.1`, `AllowUsers <user>`, public key only, all forwarding off, `PermitRootLogin no`, `MaxAuthTries 3`. The authorized key lives in a root-owned file outside the agent's home, as `restrict,pty <key>`.
4. **Account:** a regular user (uid ≥ 1000). Its only groups are its own and optionally `users`, and it has no sudo. The optional ceiling is a `user-<uid>.slice` drop-in with `MemoryMax`, `TasksMax` and `CPUQuota`.

## What setup proves

Setup proves the chain positively and exactly, not by listing forbidden things:

- the config and both units are byte-for-byte what setup writes. The text lives in the scripts and is compared with `cmp`.
- both units load from those files (`FragmentPath`), have no drop-ins and are active.
- the sshd main process has exactly the listener title OpenSSH writes: `sshd: /usr/sbin/sshd -D -f <config> [listener] N of 4-10 startups`. OpenSSH rewrites its argv with `setproctitle`, so this is the form that `/proc/<pid>/cmdline` shows.
- the bridge process is exactly `[/usr/bin/python3] /usr/bin/websockify 127.0.0.1:<bridge> 127.0.0.1:<sshd>`.
- each port has exactly one listener, on 127.0.0.1, owned by that process.
- the effective config (`sshd -T -f`) has the expected users, auth methods and forwarding settings.
- nothing else in serve/Funnel points to either port, in any loopback form (`127.x`, `::1`, `::ffff:127.x`, `0.0.0.0`, legacy IPv4 forms, `localhost`, names resolving to loopback, a bare port).

Only then does it publish. Then it sends a WebSocket upgrade to the **public** Funnel address (resolved through public DNS over HTTPS) and expects HTTP 101.

The main sshd and any socket-activated sshd (for example, the `systemd-ssh-generator` AF_UNIX socket) are not behind the published path. This tool neither touches them nor depends on them.

## Rollback rules

- A manifest of everything created is written first, and `uninstall.sh` deletes only what it lists.
- Any failure after the first write undoes what that run created, taking the publication down first.
- If the publication cannot be removed, both services are stopped, files are kept and you are told to run `uninstall.sh` at once. Nothing may keep answering behind a published path.
- `uninstall.sh` never re-runs the account or chain checks, so a changed group or file cannot block an uninstall.

## Trust

Every script checks that its directory, itself and `tsfunnel.py` are owned by root and not writable by group or others. It also checks the sha256 of `tsfunnel.py` pinned in the release. The per-user config is parsed line by line against strict patterns. It is never sourced.
