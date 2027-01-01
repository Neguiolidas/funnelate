# How FUNNELATE works

## The chain

1. **Funnel** publishes a single random path (`/h` + 40 characters, generated on the machine) on port 443, 8443 or 10000. It proxies to `http://127.0.0.1:<bridge port>`. `tsfunnel.py` writes the serve config through the local tailscaled API, with ETag/If-Match, and never uses `reset` or touches other entries. The path is read from a root 0600 file and never appears on a command line.
2. **Bridge:** `websockify 127.0.0.1:<bridge port> 127.0.0.1:<sshd port>`, in a systemd unit with `DynamicUser=yes` and `NoNewPrivileges=yes`. With `TRANSPORT=https` it is `http-bridge.py` instead (see below).
3. **Dedicated sshd:** its own config (`/etc/ssh/sshd_config_funnelate_<user>`), its own host key, `ListenAddress 127.0.0.1`, `AllowUsers <user>`, public key only, all forwarding off, `PermitRootLogin no`, `MaxAuthTries 3`. The authorized key lives in a root-owned file outside the agent's home, as `restrict,pty <key>`.
4. **Account:** a regular user (uid ≥ 1000). Its only groups are its own and optionally `users`, and it has no sudo. The optional ceiling is a `user-<uid>.slice` drop-in with `MemoryMax`, `TasksMax` and `CPUQuota`.

## The HTTPS transport

Some sandboxes send everything through a proxy that passes HTTPS requests and refuses WebSocket upgrades. For them the bridge speaks plain HTTP: the client opens a session, sends what ssh writes with `POST <path>/up` and asks for what sshd writes with `POST <path>/down`. The full protocol is at the top of `http-bridge.py`.

- **No streaming.** Every answer has a length and ends. `/down` waits up to 20 s for data and answers empty if there is none. A proxy that holds back or buffers responses therefore changes nothing, and no request is silent long enough to hit the usual 30-60 s timeouts.
- **Numbered bytes.** Each request carries its position in the stream. The bridge keeps an answer until the next request confirms it, and skips bytes it already has. A request can be lost, cut or delivered twice without losing or repeating a byte.
- **Drops.** The client retries for up to 100 s, and the bridge forgets a session after 120 s without requests. If the bridge itself restarts, its sessions end.

### What it exposes, compared with websockify

Both are reachable by whoever knows the secret path, and by any local user on the loopback port. Both lead only to the agent sshd, which still asks for the key. Neither sees anything but SSH ciphertext. The differences:

- **Code:** websockify is a packaged, widely used program. `http-bridge.py` is about 350 new lines that parse requests from the internet, behind tailscaled. It uses only the standard library, runs isolated (`python3 -IS`), and its unit is tighter: no capabilities, IPv4 loopback traffic only, no home directories or devices.
- **Session id:** a session is a 256-bit random id drawn by the client, sent in a header and never logged by the bridge. Whoever terminates TLS on the way (the sandbox's own proxy) can see it and the path, and could break the session, but not read or alter it: SSH inside is still encrypted, and the client pins the host key.
- **Limits:** 16 sessions, 64 connections, 1 MiB per request, and 256 MB and 128 tasks for the unit. websockify has no limits of its own. Someone who knows the path can fill the 16 sessions and keep the agent out. Idle ones are freed after 120 s.
- **Web pages:** a page open in a browser on the machine may be able to open a WebSocket to a loopback port. It cannot use this bridge, because the required header triggers a CORS check that the bridge refuses.
- **Leftovers:** if the client is killed without a chance to say goodbye, its session stays open for up to 120 s. With websockify it ends at once.

## Sharing a Funnel port

By default setup stops if the Funnel port is in use. With `FUNNEL_SHARED=yes` it adds its path to the ones already there, and only if:

- the port is plain HTTPS web for this node, with at least one path;
- Funnel is **already on** for it. Funnel opens a whole port, so turning it on for a port served only inside the tailnet would publish its other paths;
- no foreground `tailscale serve`/`funnel` session is using it, since that would hide our path.

The rest of the config is compared before and after, and the write is refused if it changed in between (ETag). Uninstall and rollback remove only our path. The port goes away only if nothing else is left on it.

The other programs on that port share the host name and port with the agent's path, nothing else. Each path goes to its own backend.

## What setup proves

Setup proves the chain positively and exactly, not by listing forbidden things:

- the config and both units are byte-for-byte what setup writes. The text lives in the scripts and is compared with `cmp`.
- both units load from those files (`FragmentPath`), have no drop-ins and are active.
- the sshd main process has exactly the listener title OpenSSH writes: `sshd: /usr/sbin/sshd -D -f <config> [listener] N of 4-10 startups`. OpenSSH rewrites its argv with `setproctitle`, so this is the form that `/proc/<pid>/cmdline` shows.
- the bridge process is exactly `[/usr/bin/python3] /usr/bin/websockify 127.0.0.1:<bridge> 127.0.0.1:<sshd>`. With the HTTPS transport, it is exactly `/usr/bin/python3 -IS /etc/ssh/funnelate-<user>-http-bridge.py` with the same two addresses, and that file has the sha256 pinned in the release.
- each port has exactly one listener, on 127.0.0.1, owned by that process.
- the effective config (`sshd -T -f`) has the expected users, auth methods and forwarding settings.
- nothing else in serve/Funnel points to either port, in any loopback form (`127.x`, `::1`, `::ffff:127.x`, `0.0.0.0`, legacy IPv4 forms, `localhost`, names resolving to loopback, a bare port).

Only then does it publish. Then it sends a WebSocket upgrade to the **public** Funnel address (resolved through public DNS over HTTPS) and expects HTTP 101. With the HTTPS transport it opens a session there and expects the greeting of sshd, which proves the whole chain.

The main sshd and any socket-activated sshd (for example, the `systemd-ssh-generator` AF_UNIX socket) are not behind the published path. This tool neither touches them nor depends on them.

## Rollback rules

- A manifest of everything created is written first, and `uninstall.sh` deletes only what it lists.
- Any failure after the first write undoes what that run created, taking the publication down first.
- If the publication cannot be removed, both services are stopped, files are kept and you are told to run `uninstall.sh` at once. Nothing may keep answering behind a published path.
- `uninstall.sh` never re-runs the account or chain checks, so a changed group or file cannot block an uninstall.

## Trust

Every script checks that its directory, itself and `tsfunnel.py` are owned by root and not writable by group or others. It also checks the sha256 of `tsfunnel.py` pinned in the release, and that of `http-bridge.py` when it is used. The per-user config is parsed line by line against strict patterns. It is never sourced.
