#!/usr/bin/env bash
# funnelate interactive installer: asks a few questions, writes /etc/funnelate/<user>.conf
# and runs setup.sh. Run from a root-owned copy of the repository, e.g.:
#   sudo git clone <repo> /opt/funnelate && cd /opt/funnelate && sudo bash install.sh
set -Eeuo pipefail
umask 077
# root runs nothing that the caller's environment chose, even under "sudo -E"
PATH=/usr/sbin:/usr/bin:/sbin:/bin; export PATH
unset CDPATH TMPDIR OPENSSL_CONF OPENSSL_MODULES OPENSSL_ENGINES "${!PYTHON@}"
fail() { echo "STOP: $*" >&2; exit 1; }
D="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || fail "run with sudo"
# same trust rule setup.sh applies, checked before anything is created
trusted() { [ ! -L "$1" ] && [ "$(stat -c %u "$1")" = 0 ] && [ $(( 0$(stat -c %a "$1") & 022 )) = 0 ]; }
for f in "$D" "$D/install.sh" "$D/setup.sh" "$D/uninstall.sh" "$D/check.sh" "$D/tsfunnel.py" "$D/http-bridge.py"; do
  trusted "$f" || fail "$f must exist, be owned by root and not writable by group/others (clone the repo as root, e.g. into /opt/funnelate)"
done
ask() {  # $1 prompt, $2 default, $3 regex; result in REPLY
  local v
  while :; do
    read -r -p "$1${2:+ [$2]}: " v || fail "no input"
    v=${v:-$2}
    [[ $v =~ $3 ]] && { REPLY=$v; return; }
    echo "  invalid value" >&2
  done
}
echo "funnelate: SSH for an AI agent through Tailscale Funnel, with a dedicated loopback-only sshd."
echo "Nothing changes until the final confirmation."
echo
for c in sshd tailscale python3 ss; do command -v "$c" >/dev/null || fail "missing $c (Debian/Ubuntu: apt install openssh-server; Tailscale from tailscale.com)"; done
ask "Agent user name (a regular account, no sudo)" "agent" '^[a-z_][a-z0-9_-]{0,31}$'; U=$REPLY
C=/etc/funnelate/$U.conf
if [ -e "$C" ] || [ -L "$C" ]; then   # an install in place, or only the config: setup stopped at its checks, or uninstall kept it
  [ -f "$C" ] && [ ! -L "$C" ] || fail "$C is not a regular file; fix by hand"
  for n in "/etc/funnelate/$U.manifest" "/etc/ssh/sshd_config_funnelate_$U" "/etc/ssh/funnelate-${U}_host_ed25519_key" "/etc/ssh/funnelate-$U-keys" \
           "/etc/ssh/funnelate-$U-http-bridge.py" "/etc/systemd/system/funnelate-$U-sshd.service" "/etc/systemd/system/funnelate-$U-bridge.service" "/root/funnelate/$U.path"; do
    if [ -e "$n" ] || [ -L "$n" ]; then fail "$U is already installed ($n exists); run uninstall.sh $U first"; fi
  done
  echo "$C exists, but nothing is installed for $U: an earlier setup stopped at its checks, or it was uninstalled."
  ask "Answer the questions again and replace it at the end? yes/no" "yes" '^(yes|no)$'
  [ "$REPLY" = yes ] || fail "nothing was changed. To use that config as it is: sudo bash setup.sh $U"
fi
if ! id -u "$U" >/dev/null 2>&1; then
  ask "User $U does not exist. Create it (no extra groups, /bin/bash)? yes/no" "yes" '^(yes|no)$'
  [ "$REPLY" = yes ] || fail "create the user and run again"
  CREATE_USER=1
fi
echo "Paste the agent's PUBLIC key (one line, e.g. ssh-ed25519 AAAA... name):"
read -r KEY || fail "no input"
[[ $KEY =~ ^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)\ [A-Za-z0-9+/]+={0,3}(\ [A-Za-z0-9@._:+-]{1,64})?$ ]] && printf '%s\n' "$KEY" | ssh-keygen -lf /dev/stdin >/dev/null 2>&1 || fail "not a valid public key line"
echo "How will the agent connect?"
echo "  websocket  the default; needs a sandbox that lets WebSocket out"
echo "  https      plain HTTPS requests only; slower, for sandboxes whose proxy blocks WebSocket (most allow only port 443)"
ask "Transport: websocket/https" "websocket" '^(websocket|https)$'; TR=$REPLY
[ "$TR" = https ] || command -v websockify >/dev/null || fail "missing websockify (Debian/Ubuntu: apt install websockify)"
port() {  # 1024-65535, same range setup.sh accepts
  while :; do ask "$1" "$2" '^[1-9][0-9]{3,4}$'; (( REPLY > 1023 && REPLY < 65536 )) && return; echo "  use 1024-65535" >&2; done
}
port "Loopback port for the agent sshd" "2222"; PS=$REPLY
port "Loopback port for the bridge" "8022"; PB=$REPLY
[ "$PS" != "$PB" ] || fail "the two ports must differ"
ask "Funnel port (443, 8443 or 10000)" "$([ "$TR" = https ] && echo 443 || echo 8443)" '^(443|8443|10000)$'; PF=$REPLY
SH=no; RC=0; python3 "$D/tsfunnel.py" port-free "$PF" || RC=$?
if [ "$RC" = 1 ]; then
  python3 "$D/tsfunnel.py" port-shareable "$PF" || fail "port $PF is taken and cannot be shared; choose another one"
  echo "Port $PF already publishes other paths on Funnel (sudo tailscale serve status shows them)."
  ask "Add the agent's path next to them, leaving them as they are? yes/no" "no" '^(yes|no)$'; [ "$REPLY" = yes ] || fail "choose another Funnel port"
  SH=yes
elif [ "$RC" != 0 ]; then fail "could not query serve/Funnel"; fi
ask "Set a resource ceiling for the agent user? yes/no" "yes" '^(yes|no)$'; LIM=$REPLY
MEM=; TASKS=; CPU=
if [ "$LIM" = yes ]; then
  ask "  MemoryMax (e.g. 2G, 512M)" "2G" '^[1-9][0-9]{0,5}[MG]$'; MEM=$REPLY
  ask "  TasksMax" "512" '^[1-9][0-9]{1,5}$'; TASKS=$REPLY
  ask "  CPUQuota (100% = one core)" "200%" '^[1-9][0-9]{0,4}%$'; CPU=$REPLY
fi
echo
echo "Summary:"
echo "  agent user      $U${CREATE_USER:+ (will be created)}"
echo "  public key      $(printf '%s\n' "$KEY" | ssh-keygen -lf /dev/stdin)"
echo "  agent sshd      127.0.0.1:$PS    bridge 127.0.0.1:$PB ($TR)    Funnel port $PF$([ "$SH" = yes ] && echo ", shared")"
echo "  limits          $LIM${MEM:+ (MemoryMax=$MEM TasksMax=$TASKS CPUQuota=$CPU)}"
echo "  main sshd       not touched"
ask "Proceed? yes/no" "no" '^(yes|no)$'; [ "$REPLY" = yes ] || fail "nothing was changed"
if [ -n "${CREATE_USER:-}" ]; then useradd -m -s /bin/bash -U "$U"; passwd -l "$U" >/dev/null; echo "created user $U (password locked; login by key only)"; fi
install -d -m 700 -o root -g root /etc/funnelate
{
  echo "# funnelate config for $U (written by install.sh)"
  echo "AGENT_USER=$U"
  echo "AGENT_KEY=$KEY"
  echo "SSHD_PORT=$PS"
  echo "BRIDGE_PORT=$PB"
  echo "FUNNEL_PORT=$PF"
  echo "FUNNEL_SHARED=$SH"
  echo "TRANSPORT=$TR"
  echo "LIMITS=$LIM"
  if [ "$LIM" = yes ]; then echo "MEM_MAX=$MEM"; echo "TASKS_MAX=$TASKS"; echo "CPU_QUOTA=$CPU"; fi
} > "$C"
chown root:root "$C"; chmod 600 "$C"
exec bash "$D/setup.sh" "$U"
