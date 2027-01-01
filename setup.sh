#!/usr/bin/env bash
# FUNNELATE setup: SSH for an AI agent through Tailscale Funnel. Dedicated sshd on loopback, WebSocket or HTTPS bridge,
# and, only after a local proof, a new random Funnel path. Any failure after the first write undoes what
# this run created. Does not touch the main sshd. Usually called by install.sh.
set -Eeuo pipefail
set -C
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
exists() { [ -e "$1" ] || [ -L "$1" ]; }
[ $# = 1 ] || fail "usage: sudo bash setup.sh <agent-user>   (install.sh writes the config and calls this)"
load_conf "$1"

# ---------- 0. Checks (nothing changes if any fails) ----------
[ -x /usr/sbin/sshd ] && [ -S /var/run/tailscale/tailscaled.sock ] || fail "missing /usr/sbin/sshd or tailscaled"
if [ "$TRANSPORT" = https ]; then
  [ -f "$B" ] && trusted "$B" && sha_is "$B" "$B_SHA" || fail "http-bridge.py must sit next to this script, owned by root, not writable by group/others, with the sha256 of this release"
else
  [ -x /usr/bin/websockify ] || fail "missing /usr/bin/websockify"
fi
check_account
no_publication "$PB"; no_publication "$PS"
python3 "$H" funnel-allowed "$PF" || fail "Funnel is not allowed for this node on $PF (see above); nothing was changed"
if [ "$FUNNEL_SHARED" = yes ]; then
  python3 "$H" port-shareable "$PF" || fail "port $PF cannot be shared (see above); nothing was changed"
else
  python3 "$H" port-free "$PF" || fail "port $PF is already used in serve/Funnel (sudo tailscale serve status --json); nothing was changed. To add the path next to what is there, set FUNNEL_SHARED=yes in $CONF. A local program listening on $PF does not count: Funnel is served by tailscaled, not by that local port"
fi
for n in "$F" "$MANM" "$CFG" "$HK" "$HK.pub" "$KD" "$US" "$UW" "$BF" "$US.d" "$UW.d" /run/funnelate-$U-sshd.pid /etc/systemd/system/*.wants/funnelate-"$U"-sshd.service /etc/systemd/system/*.wants/funnelate-"$U"-bridge.service ${SLICE:+"$SLICE"}; do
  exists "$n" && fail "$n already exists (an earlier install? run uninstall.sh first)"
done
for n in "funnelate-$U-sshd.service" "funnelate-$U-bridge.service"; do systemctl cat "$n" >/dev/null 2>&1 && fail "unit $n already exists"; done
L=$(ss -ltnH) || fail "ss failed"
for p in "$PS" "$PB"; do awk -v a=":$p\$" '$4 ~ a' <<<"$L" | grep -q . && fail "port $p is in use"; done
printf '%s\n' "$AGENT_KEY" | ssh-keygen -lf /dev/stdin >/dev/null 2>&1 || fail "AGENT_KEY is not a valid public key"
echo "Checks ok."

# ---------- 1. Create (with rollback of what this run created) ----------
CREATED=(); UNITS=(); OK=0; PUBLISHED=0
rollback() {
  [ "$OK" = 1 ] && return
  set +e
  echo "Failed: removing only what this run created." >&2
  [[ ${TMP:-} == /etc/ssh/.funnelate-new.* ]] && [ -d "$TMP" ] && [ ! -L "$TMP" ] && rm -rf -- "$TMP"
  if [ "$PUBLISHED" = 1 ]; then   # off the internet first; 3 tries
    local n
    for n in 1 2 3; do python3 "$H" remove "$PF" "$F" && break; sleep 3; done
    if python3 "$H" check "$PF" "$F" "http://127.0.0.1:$PB" || ! python3 "$H" remove "$PF" "$F"; then
      # the path is still published: nothing may answer behind it. Stop the services, keep files and manifest.
      for u in "${UNITS[@]}"; do systemctl disable --now "$u" >/dev/null 2>&1; done
      echo "WARNING: could not remove the Funnel path; it is still published." >&2
      echo "The bridge and the agent sshd are stopped. Run now: sudo bash uninstall.sh $U (it removes the path before anything else)." >&2
      return
    fi
    rm -f -- "$F"; echo "Path removed from Funnel." >&2
  elif [ -f "$F" ]; then rm -f -- "$F"; fi
  for u in "${UNITS[@]}"; do systemctl disable --now "$u" >/dev/null 2>&1; done
  for ((i=${#CREATED[@]}-1; i>=0; i--)); do f=${CREATED[i]}
    if [ -d "$f" ] && [ ! -L "$f" ]; then rmdir "$f"; else rm -f -- "$f"; fi; done
  rm -f "/run/funnelate-$U-sshd.pid"
  systemctl daemon-reload
}
trap rollback EXIT

# manifest first: everything below belongs to this run (the checks proved none of it existed)
for d in /etc/funnelate /root/funnelate; do
  [ -d "$d" ] || { CREATED+=("$d"); install -d -m 700 -o root -g root "$d"; }
done
CREATED+=("$MANM")
{ printf 'created|%s\n' "$CFG" "$HK" "$HK.pub" "$KD/$U" "$KD" "$US" "$UW"; [ "$TRANSPORT" = https ] && printf 'created|%s\n' "$BF"; [ "$LIMITS" = yes ] && printf 'created|%s\n' "$SLICE"; } > "$MANM"; chmod 600 "$MANM"

CREATED+=("$KD"); mkdir -m 755 "$KD"
CREATED+=("$KD/$U"); printf 'restrict,pty %s\n' "$AGENT_KEY" > "$KD/$U"; chmod 644 "$KD/$U"
TMP=$(mktemp -d /etc/ssh/.funnelate-new.XXXXXX)
ssh-keygen -q -t ed25519 -N '' -C "funnelate-$U-sshd" -f "$TMP/k"
CREATED+=("$HK"); ln "$TMP/k" "$HK"; CREATED+=("$HK.pub"); ln "$TMP/k.pub" "$HK.pub"
rm -f "$TMP/k" "$TMP/k.pub"; rmdir "$TMP"; TMP=
CREATED+=("$CFG"); text_cfg > "$CFG"
mkdir -p -m 0755 /run/sshd   # sshd refuses even -t without it, and it may not exist if the main sshd has not run since boot
sshd -t -f "$CFG"
CREATED+=("$US"); text_us > "$US"
if [ "$TRANSPORT" = https ]; then CREATED+=("$BF"); cat "$B" > "$BF"; fi
CREATED+=("$UW"); text_uw > "$UW"
if [ "$LIMITS" = yes ]; then
  [ -d "$SLICE_DIR" ] || { CREATED+=("$SLICE_DIR"); mkdir -m 755 "$SLICE_DIR"; }
  CREATED+=("$SLICE"); text_slice > "$SLICE"
fi
systemctl daemon-reload
no_publication "$PB"; no_publication "$PS"   # again, right before starting
UNITS=("funnelate-$U-bridge" "funnelate-$U-sshd")
systemctl enable --now "funnelate-$U-sshd"
systemctl enable --now "funnelate-$U-bridge"
sleep 2

# ---------- 2. Local proof (any failure undoes everything above) ----------
check_chain
no_publication "$PB"; no_publication "$PS"
echo "Local proof ok. Publishing on Funnel."

# ---------- 3. Funnel: new path, only after the local proof ----------
check_account; check_chain
python3 "$H" new-path "$F"
SHARED=; [ "$FUNNEL_SHARED" = yes ] && SHARED=shared
PUBLISHED=1
python3 "$H" publish "$PF" "$F" "http://127.0.0.1:$PB" $SHARED || fail "publish failed"
python3 "$H" check "$PF" "$F" "http://127.0.0.1:$PB" || fail "publication does not check out"
no_publication "$PB" "$F"; no_publication "$PS"
# real exposure: public DNS + public Funnel address; up to ~80 s.
# the right answer (WebSocket: 101; HTTPS: the greeting of sshd, through the bridge) = exposed; other HTTP code = failure (undo); no public DNS, DoH down or timeout = inconclusive (kept, with a warning)
if [ "$TRANSPORT" = https ]; then T=https-test; WANT="the greeting of sshd"; else T=ws-test; WANT="WebSocket 101"; fi
RC=0; C=$(timeout 120 python3 "$H" "$T" "$PF" "$F" 2>&1) || RC=$?
case "$RC" in
  0) EXPO="exposed ($WANT through the public address)" ;;
  3|124) EXPO="published, but exposure not confirmed from here (${C:-timeout}); test from outside and, if the agent cannot get in, run sudo bash uninstall.sh $U" ;;
  *) fail "the public address answers '$C' instead of $WANT (wrong path or bridge)" ;;
esac
OK=1
echo "===== RESULT ====="
echo "agent sshd pid $MS on 127.0.0.1:$PS; bridge pid $MW on 127.0.0.1:$PB"
echo "host key: $(cut -d' ' -f1,2 "$HK.pub")"
ssh-keygen -lf "$HK.pub"
[ "$LIMITS" = yes ] && echo "resource ceiling for $U: MemoryMax=$MEM_MAX TasksMax=$TASKS_MAX CPUQuota=$CPU_QUOTA"
echo "transport: $TRANSPORT (client/$([ "$TRANSPORT" = https ] && echo https-proxy.js || echo ws-proxy.js))"
echo "Funnel $PF: $EXPO. Nothing else publishes $PB or $PS (checked)."
echo "Secret path in $F (root 0600). Do NOT send it in a message: give it to the agent through its secret store."
echo "The agent's login is NOT proven yet: test it from outside, pinning the host key fingerprint above."
