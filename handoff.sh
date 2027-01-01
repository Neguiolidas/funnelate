#!/usr/bin/env bash
# FUNNELATE handoff: gives the agent what it needs to connect, encrypted to a key only the agent has, and,
# when its SSH key is new (the sandbox was replaced), authorizes the new key in place of the old one.
#   sudo bash handoff.sh [-u <agent-user>] '<seal key>' '<agent ssh public key>'
# Both arguments are public; the agent prints this command ready to paste (client/funnelate.js request).
# The one line this prints, "funnelate1:...", opens only with the agent's private seal key.
set -Eeuo pipefail
umask 077
# root runs nothing that the caller's environment chose, even under "sudo -E"
PATH=/usr/sbin:/usr/bin:/sbin:/bin; export PATH
unset CDPATH TMPDIR OPENSSL_CONF OPENSSL_MODULES OPENSSL_ENGINES "${!PYTHON@}"
fail() { echo "STOP: $*" >&2; exit 1; }
trusted() { [ ! -L "$1" ] && [ "$(stat -c %u "$1")" = 0 ] && [ $(( 0$(stat -c %a "$1") & 022 )) = 0 ]; }
[ "$(id -u)" = 0 ] || fail "run with sudo"
U=
if [ "${1:-}" = -u ]; then U=${2:-}; shift 2 || fail "-u needs a user name"; [[ $U =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || fail "invalid user name '$U'"; fi
[ $# = 2 ] || fail "usage: sudo bash handoff.sh [-u <agent-user>] '<seal key>' '<agent ssh public key>'"
SEAL=$1; KEY=$2
if [ -z "$U" ]; then   # one install: no need to say which
  shopt -s nullglob; M=(/etc/funnelate/*.manifest); shopt -u nullglob
  [ ${#M[@]} != 0 ] || fail "nothing is installed on this machine; run install.sh first"
  [ ${#M[@]} = 1 ] || fail "more than one agent is installed; add -u and one of: $(basename -s .manifest -a "${M[@]}" | tr '\n' ' ')"
  U=$(basename -s .manifest "${M[0]}")
fi
CONF=/etc/funnelate/$U.conf; MANM=/etc/funnelate/$U.manifest; F=/root/funnelate/$U.path
HKP=/etc/ssh/funnelate-${U}_host_ed25519_key.pub; KD=/etc/ssh/funnelate-$U-keys; AK=$KD/$U
for f in "$CONF" "$MANM" "$F" "$HKP" "$KD" "$AK"; do [ -e "$f" ] && trusted "$f" || fail "$U is not fully installed here ($f is missing, or someone besides root can change it)"; done
for c in openssl ssh-keygen tailscale python3; do command -v "$c" >/dev/null || fail "missing $c"; done

# ---------- 1. Check everything and encrypt (nothing changes here) ----------
[[ $KEY =~ ^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)\ [A-Za-z0-9+/]+={0,3}(\ [A-Za-z0-9@._:+-]{1,64})?$ ]] && NEW=$(ssh-keygen -lf /dev/stdin <<<"$KEY" 2>/dev/null) || fail "the second argument is not a valid SSH public key line"
TMP=$(mktemp -d); N=; C=
trap 'rm -rf -- "$TMP"; rm -f -- ${N:+"$N"} ${C:+"$C"}' EXIT
[[ $SEAL =~ ^[A-Za-z0-9+/]{100,2000}={0,2}$ ]] && base64 -d <<<"$SEAL" > "$TMP/seal" 2>/dev/null && T=$(openssl pkey -pubin -inform DER -in "$TMP/seal" -noout -text 2>/dev/null) || fail "the first argument is not a valid seal key"
[[ $T =~ \(([0-9]+)\ bit\) ]] && grep -q '^Modulus:' <<<"$T" && (( BASH_REMATCH[1] >= 3072 )) || fail "the seal key must be RSA, 3072 bits or more"
conf() { sed -n "s/^$1=//p" "$CONF"; }
PF=$(conf FUNNEL_PORT); TR=$(conf TRANSPORT); TR=${TR:-websocket}   # configs from 0.1.0 have no TRANSPORT
[[ $PF =~ ^(443|8443|10000)$ && $TR =~ ^(websocket|https)$ ]] || fail "$CONF has no valid FUNNEL_PORT or TRANSPORT"
HOST=$(tailscale status --json | python3 -Ic 'import json,sys; print((json.load(sys.stdin)["Self"]["DNSName"] or "").rstrip("."))') || fail "could not ask tailscale for the name of this machine"
[[ $HOST =~ ^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+$ ]] || fail "this machine has no MagicDNS name"
FP=$(ssh-keygen -lf "$HKP" | cut -d' ' -f2); [[ $FP =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || fail "could not read the host key fingerprint"
P=$(cat "$F"); [[ $P =~ ^/[A-Za-z0-9_-]{24,64}$ ]] || fail "$F does not hold a path"
# the path goes to openssl through stdin, never on a command line
LINE=$(printf '%s %s %s %s %s %s' "$HOST" "$PF" "$TR" "$U" "$FP" "$P" | openssl pkeyutl -encrypt -pubin -keyform DER -inkey "$TMP/seal" -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 | base64 -w0) || fail "could not encrypt"

# ---------- 2. The key, only if it is another one ----------
# The config goes first: if the second step fails, the old key still logs in and running this again finishes the job.
OLD=$(ssh-keygen -lf "$AK") || fail "could not read $AK"
WAS=$(conf AGENT_KEY | ssh-keygen -lf /dev/stdin 2>/dev/null) || WAS=
fp() { cut -d' ' -f2 <<<"$1"; }
if [ "$(fp "$OLD")" != "$(fp "$NEW")" ] || [ "$(fp "$WAS")" != "$(fp "$NEW")" ]; then
  N=$(mktemp "$KD/.new.XXXXXX"); printf 'restrict,pty %s\n' "$KEY" > "$N"; chmod 644 "$N"
  C=$(mktemp "$CONF.new.XXXXXX"); K=$KEY awk '/^AGENT_KEY=/ { print "AGENT_KEY=" ENVIRON["K"]; n++; next } { print } END { exit n != 1 }' "$CONF" > "$C" || fail "$CONF does not have exactly one AGENT_KEY"
  mv -f -- "$C" "$CONF" || fail "could not write $CONF; nothing was changed"
  C=
  mv -f -- "$N" "$AK" || fail "could not write $AK: the old key still logs in. Run this again; it finishes the job"
  N=
  echo "Agent key of $U replaced. The old one no longer logs in; a session it already had open stays open."
  echo "  old: $OLD"
  echo "  new: $NEW"
else
  echo "Agent key of $U unchanged: $NEW"
fi
echo "Send this line to the agent. It is encrypted, so a chat message is fine:"
echo
echo "funnelate1:$LINE"
