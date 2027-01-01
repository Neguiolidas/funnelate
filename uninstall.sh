#!/usr/bin/env bash
# FUNNELATE uninstall. Order: Funnel path first (stops if anything still publishes the agent ports)
# -> services -> sessions -> only the files listed in the manifest -> verification.
set -Euo pipefail
umask 022
# ===== COMMON BLOCK (identical in setup.sh, uninstall.sh and check.sh) =====
# root runs nothing that the caller's environment chose, even under "sudo -E"
PATH=/usr/sbin:/usr/bin:/sbin:/bin; export PATH
unset CDPATH TMPDIR OPENSSL_CONF OPENSSL_MODULES OPENSSL_ENGINES "${!PYTHON@}"
fail() { echo "STOP: $*" >&2; exit 1; }
D="$(cd "$(dirname "$0")" && pwd)"
H="$D/tsfunnel.py"
B="$D/http-bridge.py"
H_SHA=82cf0a2f0a1b7777eec74c94a1d8f88323a6c311271f5734cbdd873bdbb7106d
B_SHA=2ac12c7b74c8179a70607189b40a7de6541e9bf286d4e8252ff9818f4048e895
# --- trust: the directory, this script and tsfunnel.py belong to root and nobody else can write them ---
trusted() { [ ! -L "$1" ] && [ "$(stat -c %u "$1")" = 0 ] && [ $(( 0$(stat -c %a "$1") & 022 )) = 0 ]; }
[ "$(id -u)" = 0 ] || fail "run with sudo"
trusted "$D" || fail "directory $D must be owned by root and not writable by group/others"
trusted "$D/$(basename "$0")" || fail "$(basename "$0") must be owned by root and not writable by group/others"
[ -f "$H" ] && trusted "$H" || fail "tsfunnel.py must sit next to this script, owned by root, not writable by group/others"
sha_is() { [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$2" ]; }
sha_is "$H" "$H_SHA" || fail "tsfunnel.py sha256 does not match this release"
# --- configuration: /etc/funnelate/<user>.conf, root 0600, parsed (never sourced) ---
load_conf() {  # $1 = agent user name
  [[ $1 =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || fail "invalid user name '$1'"
  CONF=/etc/funnelate/$1.conf
  [ -f "$CONF" ] && [ ! -L "$CONF" ] && [ "$(stat -c '%u %a' "$CONF")" = "0 600" ] || fail "$CONF must exist, root 0600 (run install.sh)"
  local k v seen=" "
  AGENT_USER=; AGENT_KEY=; SSHD_PORT=; BRIDGE_PORT=; FUNNEL_PORT=; LIMITS=; MEM_MAX=; TASKS_MAX=; CPU_QUOTA=; TRANSPORT=; FUNNEL_SHARED=
  while IFS= read -r l; do
    [[ -z $l || $l == \#* ]] && continue
    [[ $l =~ ^([A-Z_]+)=(.*)$ ]] || fail "bad line in $CONF"
    k=${BASH_REMATCH[1]}; v=${BASH_REMATCH[2]}
    [[ $seen == *" $k "* ]] && fail "$k appears twice in $CONF"
    seen+="$k "
    case "$k" in
      AGENT_USER) [[ $v =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] && AGENT_USER=$v ;;
      AGENT_KEY) [[ $v =~ ^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)\ [A-Za-z0-9+/]+={0,3}(\ [A-Za-z0-9@._:+-]{1,64})?$ ]] && AGENT_KEY=$v ;;
      SSHD_PORT|BRIDGE_PORT) [[ $v =~ ^[1-9][0-9]{3,4}$ ]] && (( v > 1023 && v < 65536 )) && printf -v "$k" '%s' "$v" ;;
      FUNNEL_PORT) [[ $v =~ ^(443|8443|10000)$ ]] && FUNNEL_PORT=$v ;;
      LIMITS|FUNNEL_SHARED) [[ $v =~ ^(yes|no)$ ]] && printf -v "$k" '%s' "$v" ;;
      TRANSPORT) [[ $v =~ ^(websocket|https)$ ]] && TRANSPORT=$v ;;
      MEM_MAX) [[ $v =~ ^[1-9][0-9]{0,5}[MG]$ ]] && MEM_MAX=$v ;;
      TASKS_MAX) [[ $v =~ ^[1-9][0-9]{1,5}$ ]] && TASKS_MAX=$v ;;
      CPU_QUOTA) [[ $v =~ ^[1-9][0-9]{0,4}%$ ]] && CPU_QUOTA=$v ;;
      *) fail "unknown key $k in $CONF" ;;
    esac
    [ -n "${!k}" ] || fail "invalid value for $k in $CONF"
  done < "$CONF"
  [ "$AGENT_USER" = "$1" ] || fail "AGENT_USER in $CONF is not '$1'"
  for k in AGENT_KEY SSHD_PORT BRIDGE_PORT FUNNEL_PORT LIMITS; do [ -n "${!k}" ] || fail "$k missing in $CONF"; done
  [ "$SSHD_PORT" != "$BRIDGE_PORT" ] || fail "SSHD_PORT and BRIDGE_PORT must differ"
  if [ "$LIMITS" = yes ]; then for k in MEM_MAX TASKS_MAX CPU_QUOTA; do [ -n "${!k}" ] || fail "$k missing in $CONF"; done; fi
  TRANSPORT=${TRANSPORT:-websocket}; FUNNEL_SHARED=${FUNNEL_SHARED:-no}   # configs from before 0.2.0 have neither
  U=$AGENT_USER; PS=$SSHD_PORT; PB=$BRIDGE_PORT; PF=$FUNNEL_PORT
  CFG=/etc/ssh/sshd_config_funnelate_$U
  HK=/etc/ssh/funnelate-${U}_host_ed25519_key
  KD=/etc/ssh/funnelate-$U-keys
  US=/etc/systemd/system/funnelate-$U-sshd.service
  UW=/etc/systemd/system/funnelate-$U-bridge.service
  BF=/etc/ssh/funnelate-$U-http-bridge.py   # TRANSPORT=https only: the copy of http-bridge.py the unit runs
  F=/root/funnelate/$U.path            # secret Funnel path (root 0600); never on a command line or in a message
  MANM=/etc/funnelate/$U.manifest      # what setup created; uninstall removes only what is listed here
  SLICE_DIR=; SLICE=   # setup needs the uid; uninstall takes the path from the manifest instead (the user may be gone)
  if id -u "$U" >/dev/null 2>&1; then
    SLICE_DIR=/etc/systemd/system/user-$(id -u "$U").slice.d; SLICE=$SLICE_DIR/50-funnelate.conf
  fi
}
no_sudo() {  # "sudo -l -U" in C locale must say only "not allowed"; a rule, an error or any other output counts as sudo
  local o; o=$(LC_ALL=C LANG=C sudo -n -l -U "$1" 2>&1 | grep -v '^sudo: unable to resolve host ' || true)
  [ "$(printf '%s\n' "$o" | grep -c .)" = 1 ] && printf '%s\n' "$o" | grep -qxE "User $1 is not allowed to run sudo on [^ ]+\."
}
check_account() {  # the agent account: exists, regular uid, only its own group (and optionally "users"), no sudo
  id -u "$U" >/dev/null 2>&1 || fail "user $U does not exist"
  [ "$(id -u "$U")" -ge 1000 ] || fail "user $U has a system uid; use a regular account"
  local g; for g in $(id -nG "$U"); do
    case "$g" in "$U"|users) ;; *) fail "user $U is in group '$g'. Only '$U' (and optionally 'users') are accepted. Remove it (sudo gpasswd -d $U $g) if it is not needed, then run again";; esac
  done
  command -v sudo >/dev/null || fail "sudo is missing: cannot prove that $U has no sudo"
  no_sudo "$U" || fail "$U has some sudo rule (or sudo's answer is not the expected one)"
}
# --- what the Funnel reaches: path -> 127.0.0.1:$PB (bridge) -> 127.0.0.1:$PS (agent sshd). Only that is proven. ---
# The main sshd and any socket-activated sshd are not behind the published path; this tool does not touch them.
text_cfg() { cat <<EOF
Port $PS
ListenAddress 127.0.0.1
HostKey $HK
PidFile /run/funnelate-$U-sshd.pid
AuthorizedKeysFile $KD/%u
AllowUsers $U
PermitRootLogin no
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
HostbasedAuthentication no
MaxAuthTries 3
MaxSessions 4
MaxStartups 4:50:10
LoginGraceTime 30
AllowTcpForwarding no
AllowStreamLocalForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserEnvironment no
UsePAM yes
PrintMotd no
Subsystem sftp internal-sftp
EOF
}
text_us() { cat <<EOF
[Unit]
Description=sshd for agent $U (127.0.0.1:$PS only)
After=network.target
[Service]
ExecStartPre=/usr/bin/mkdir -p -m 0755 /run/sshd
ExecStartPre=/usr/sbin/sshd -t -f $CFG
ExecStart=/usr/sbin/sshd -D -f $CFG
ExecReload=/bin/kill -HUP \$MAINPID
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
}
text_uw() { if [ "$TRANSPORT" = https ]; then text_uw_https; else text_uw_websocket; fi; }
text_uw_https() { cat <<EOF
[Unit]
Description=HTTPS bridge for agent $U (127.0.0.1:$PB -> 127.0.0.1:$PS)
After=network-online.target funnelate-$U-sshd.service
Requires=funnelate-$U-sshd.service
[Service]
ExecStart=/usr/bin/python3 -IS $BF 127.0.0.1:$PB 127.0.0.1:$PS
Restart=always
RestartSec=3
DynamicUser=yes
NoNewPrivileges=yes
ProtectHome=yes
PrivateDevices=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET
IPAddressDeny=any
IPAddressAllow=127.0.0.0/8
MemoryMax=256M
TasksMax=128
[Install]
WantedBy=multi-user.target
EOF
}
text_uw_websocket() { cat <<EOF
[Unit]
Description=WebSocket bridge for agent $U (127.0.0.1:$PB -> 127.0.0.1:$PS)
After=network-online.target funnelate-$U-sshd.service
Requires=funnelate-$U-sshd.service
[Service]
ExecStart=/usr/bin/websockify 127.0.0.1:$PB 127.0.0.1:$PS
Restart=always
RestartSec=3
DynamicUser=yes
NoNewPrivileges=yes
[Install]
WantedBy=multi-user.target
EOF
}
text_slice() { cat <<EOF
# funnelate: resource ceiling for everything $U runs
[Slice]
MemoryMax=$MEM_MAX
TasksMax=$TASKS_MAX
CPUQuota=$CPU_QUOTA
EOF
}
check_chain() {  # positive, exact proof of the chain; any difference stops
  local f u a t spec L LS LW
  for f in "$CFG" "$US" "$UW" "$KD" "$KD/$U" "$HK"; do trusted "$f" || fail "$f must be root-owned, not a symlink, not writable by group/others"; done
  cmp -s "$CFG" <(text_cfg) || fail "$CFG is not what setup wrote"
  cmp -s "$US" <(text_us) || fail "$US is not what setup wrote"
  cmp -s "$UW" <(text_uw) || fail "$UW is not what setup wrote"
  if [ "$TRANSPORT" = https ]; then
    trusted "$BF" && sha_is "$BF" "$B_SHA" || fail "$BF is not the bridge of this release, or root is not the only one who can write it"
  fi
  for u in "funnelate-$U-sshd:$US" "funnelate-$U-bridge:$UW"; do
    [ "$(systemctl show -p FragmentPath --value "${u%%:*}")" = "${u#*:}" ] || fail "${u%%:*} is not loaded from ${u#*:}"
    [ -z "$(systemctl show -p DropInPaths --value "${u%%:*}")" ] || fail "${u%%:*} has a drop-in; the effective unit is not what setup wrote"
    [ "$(systemctl is-active "${u%%:*}" 2>/dev/null || true)" = active ] || fail "${u%%:*} is not active"
  done
  MS=$(systemctl show -p MainPID --value "funnelate-$U-sshd"); MW=$(systemctl show -p MainPID --value "funnelate-$U-bridge")
  [ "${MS:-0}" -gt 0 ] && [ "${MW:-0}" -gt 0 ] || fail "service without a process"
  # OpenSSH rewrites the listener title (setproctitle): "sshd: <original argv> [listener] N of 4-10 startups",
  # padded with NULs. 4-10 comes from MaxStartups 4:50:10 above. Anchored form only.
  a=$(tr '\0' ' ' < /proc/"$MS"/cmdline)
  [[ $a =~ ^sshd:\ /usr/sbin/sshd\ -D\ -f\ $CFG\ \[listener\]\ [0-9]+\ of\ 4-10\ startups\ *$ ]] || fail "the agent sshd process is not the listener of /usr/sbin/sshd -D -f $CFG (title: $a)"
  a=$(tr '\0' ' ' < /proc/"$MW"/cmdline)
  if [ "$TRANSPORT" = https ]; then
    [ "$a" = "/usr/bin/python3 -IS $BF 127.0.0.1:$PB 127.0.0.1:$PS " ] || fail "the bridge process is not exactly $BF 127.0.0.1:$PB 127.0.0.1:$PS"
  else
    [[ $a =~ ^(/usr/bin/python3(\.[0-9]+)?\ )?/usr/bin/websockify\ 127\.0\.0\.1:$PB\ 127\.0\.0\.1:$PS\ $ ]] || fail "the bridge process is not exactly websockify 127.0.0.1:$PB 127.0.0.1:$PS"
  fi
  L=$(ss -ltnpH) || fail "ss failed"
  LS=$(awk -v a=":$PS\$" '$4 ~ a' <<<"$L"); LW=$(awk -v a=":$PB\$" '$4 ~ a' <<<"$L")
  [ "$(wc -l <<<"$LS")" = 1 ] && [ "$(awk '{print $4}' <<<"$LS")" = "127.0.0.1:$PS" ] && grep -q "pid=$MS," <<<"$LS" || fail "port $PS is not held only by the agent sshd on 127.0.0.1"
  [ "$(wc -l <<<"$LW")" = 1 ] && [ "$(awk '{print $4}' <<<"$LW")" = "127.0.0.1:$PB" ] && grep -q "pid=$MW," <<<"$LW" || fail "port $PB is not held only by the bridge on 127.0.0.1"
  for spec in "user=$U,host=x,addr=127.0.0.1" "user=root,host=x,addr=127.0.0.1"; do
    t=$(sshd -T -f "$CFG" -C "$spec") || fail "sshd -T on the agent sshd failed ($spec)"
    for a in "allowusers $U" 'authenticationmethods publickey' 'passwordauthentication no' 'kbdinteractiveauthentication no' \
             "authorizedkeysfile $KD/%u" 'allowtcpforwarding no' 'allowstreamlocalforwarding no' 'allowagentforwarding no' \
             'x11forwarding no' 'permittunnel no' 'permitrootlogin no' "listenaddress 127.0.0.1:$PS"; do
      grep -qx "$a" <<<"$t" || fail "effective agent sshd config lacks '$a' ($spec)"
    done
  done
}
no_publication() {  # $1 port; $2 our path file (optional, excluded). Any loopback form counts.
  local rc=0
  python3 "$H" others-to "$1" ${2:+"$2"} || rc=$?
  case "$rc" in
    0) ;;
    1) fail "something in serve/Funnel points to port $1${2:+ (besides our path)}. See: sudo tailscale serve status --json.
  Remove only that entry (never use reset): web path -> sudo tailscale serve --https=<port> --set-path=<path> off (or funnel instead of serve);
  TCP -> sudo tailscale serve --tcp=<port> off; service -> sudo tailscale serve --service=<svc> --https=<port> off. Then run again" ;;
    *) fail "could not query serve/Funnel (see the tsfunnel.py message above); that is not proof of a publication, but without the query this stops" ;;
  esac
}
# ===== END OF COMMON BLOCK =====
[ $# = 1 ] || fail "usage: sudo bash uninstall.sh <agent-user>"
ERRORS=0; err() { echo "ERROR: $*" >&2; ERRORS=$((ERRORS+1)); }
load_conf "$1"
# check_account and check_chain are not called on purpose: a change in groups, sudo or the
# installed files must never block an uninstall.

# manifest: root 0600, only "created|<one of this install's fixed names>", complete; without it nothing is deleted
[ -f "$MANM" ] && [ ! -L "$MANM" ] && [ "$(stat -c '%u %a' "$MANM")" = "0 600" ] || fail "no valid manifest at $MANM; nothing was changed. If setup stopped at its checks, it installed nothing: run install.sh again, it offers to replace the config"
ALLOWED="$CFG $HK $HK.pub $KD/$U $KD $US $UW $BF"
SLICE=; SLICE_DIR=   # the slice drop-in path comes from the manifest, checked against a fixed pattern (works even if the user is gone)
while IFS= read -r l; do
  if [[ $l =~ ^created\|(/etc/systemd/system/user-[0-9]+\.slice\.d)/50-funnelate\.conf$ ]] && [ -z "$SLICE" ]; then
    SLICE=${l#created|}; SLICE_DIR=${BASH_REMATCH[1]}; continue
  fi
  [[ $l == created\|* ]] && [[ " $ALLOWED " == *" ${l#created|} "* ]] || fail "unexpected line in the manifest; nothing was changed"
done < "$MANM"
[ -z "$(sort "$MANM" | uniq -d)" ] || fail "repeated line in the manifest; nothing was changed"
WANT=7; [ -n "$SLICE" ] && WANT=$((WANT+1)); grep -qxF "created|$BF" "$MANM" && WANT=$((WANT+1))   # 7 always, plus the optional ones
[ "$(grep -c . "$MANM")" = "$WANT" ] || fail "the manifest does not have the lines setup writes; nothing was changed"

# 1. Funnel first. The path file goes only after everything is checked.
[ -L "$F" ] && fail "$F is a symlink; fix by hand; nothing was changed"
if [ -f "$F" ]; then
  python3 "$H" remove "$PF" "$F" || fail "could not remove the path from Funnel; nothing else was changed"
fi
no_publication "$PB"; no_publication "$PS"
rm -f -- "$F"

# 2. services and sessions
for u in "funnelate-$U-bridge" "funnelate-$U-sshd"; do systemctl disable --now "$u" 2>/dev/null; systemctl is-active --quiet "$u" && err "$u still active"; done
pkill -TERM -f "^sshd(-session)?: $U" 2>/dev/null; sleep 2; pkill -KILL -f "^sshd(-session)?: $U" 2>/dev/null
pgrep -f "^sshd(-session)?: $U" >/dev/null && err "agent sessions still alive"

# 3. only what the manifest lists (files first, the key directory last, never rm -r)
for f in $(grep -v "^created|$KD\$" "$MANM" | cut -d'|' -f2); do
  [ -L "$f" ] && { err "$f is a symlink; left it"; continue; }
  rm -f -- "$f" || err "did not remove $f"
done
if grep -qx "created|$KD" "$MANM" && [ -e "$KD" ]; then rmdir "$KD" || err "$KD has other files; left it"; fi
[ -n "$SLICE_DIR" ] && [ -d "$SLICE_DIR" ] && rmdir "$SLICE_DIR" 2>/dev/null
rm -f "/run/funnelate-$U-sshd.pid"
rmdir /root/funnelate 2>/dev/null || true
systemctl daemon-reload || err "daemon-reload failed"

# 4. verification
L=$(ss -ltnH) || err "ss failed"
awk -v a=":($PS|$PB)\$" '$4 ~ a' <<<"${L:-}" | grep -q . && err "$PS or $PB still listening"
for p in "$PB" "$PS"; do
  rc=0; python3 "$H" others-to "$p" || rc=$?
  case "$rc" in 0) ;; 1) err "something publishes $p";; *) err "could not query serve/Funnel for $p";; esac
done
if (( ERRORS == 0 )); then rm -f -- "$MANM"; echo "Uninstalled. The config $CONF is kept (delete it by hand if you want)."; else echo "Uninstalled with $ERRORS error(s). Manifest kept." >&2; exit 1; fi
