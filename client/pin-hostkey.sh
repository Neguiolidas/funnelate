#!/bin/sh
# SSH KnownHostsCommand that accepts only the host key whose fingerprint you pinned.
# Usage in ~/.ssh/config:
#   KnownHostsCommand /path/to/pin-hostkey.sh SHA256:<fingerprint from setup.sh RESULT> %H %t %K %f
#   StrictHostKeyChecking yes
#   UserKnownHostsFile /dev/null
[ "$5" = "$1" ] && printf '%s %s %s\n' "$2" "$3" "$4"
exit 0
