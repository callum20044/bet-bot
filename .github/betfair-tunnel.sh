#!/usr/bin/env bash
# Open the UK tunnel to Betfair through Callum's Oracle server (London). Betfair blocks GitHub's US
# addresses, so Betfair's three addresses are pointed at local ports that ssh forwards via the UK server.
# Bot code needs no changes: it still calls https://identitysso.betfair.com etc. and the certificates match.
# Needs secrets BETFAIR_SSH_HOST / BETFAIR_SSH_KEY / BETFAIR_SSH_HOSTKEY (set by server/setup.sh).
set -euo pipefail
: "${BF_HOST:?missing BETFAIR_SSH_HOST secret}"
d=$(mktemp -d); chmod 700 "$d"
printf '%s\n' "$BF_KEY" > "$d/key"; chmod 600 "$d/key"
printf '%s\n' "$BF_HOSTKEY" > "$d/known_hosts"
printf '127.0.0.2 identitysso.betfair.com\n127.0.0.3 api.betfair.com\n127.0.0.4 identitysso-cert.betfair.com\n' | sudo tee -a /etc/hosts >/dev/null
# (11 Dec) on some GitHub machines something else already holds port 443 ("Address already in use"), so the tunnel
# listens on spare ports and the firewall quietly sends Betfair's three addresses (port 443) to them.
sudo iptables -t nat -A OUTPUT -p tcp -d 127.0.0.2 --dport 443 -j REDIRECT --to-ports 18443
sudo iptables -t nat -A OUTPUT -p tcp -d 127.0.0.3 --dport 443 -j REDIRECT --to-ports 18444
sudo iptables -t nat -A OUTPUT -p tcp -d 127.0.0.4 --dport 443 -j REDIRECT --to-ports 18445
ok=""
for i in 1 2 3 4; do
  if sudo ssh -f -N -i "$d/key" -o UserKnownHostsFile="$d/known_hosts" -o StrictHostKeyChecking=yes \
    -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ConnectTimeout=20 \
    -L 127.0.0.1:18443:identitysso.betfair.com:443 -L 127.0.0.1:18444:api.betfair.com:443 \
    -L 127.0.0.1:18445:identitysso-cert.betfair.com:443 "rt@$BF_HOST"; then ok=1; break; fi
  echo "tunnel attempt $i failed - retrying"; sleep $((5 * i + RANDOM % 5))
done
[ -n "$ok" ] || { echo "could not open the UK tunnel after 4 tries"; exit 1; }
sleep 2
echo "UK tunnel to Betfair is open"
