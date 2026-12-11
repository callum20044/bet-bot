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
# (9 Dec) up to 4 tries: the horse, dog and football jobs all connect at the same moment, and now and then the
# small server turned one away (exit 255), which failed that job and sent Callum an email.
# (11 Dec) some GitHub runners already have a program listening on port 443, so ssh could not use it
# ("bind [127.0.0.2]:443: Address already in use") and every retry failed. On those runners the tunnel listens on
# spare ports (10443-10445) instead and the firewall quietly sends 127.0.0.x:443 traffic there.
lp=443
if sudo ss -ltnH 'sport = :443' | grep -q .; then
  echo "port 443 is already taken on this runner - using spare ports + redirect"; sudo ss -ltnpH 'sport = :443' || true
  lp=10443
  for n in 2 3 4; do
    sudo iptables -t nat -A OUTPUT -p tcp -d 127.0.0.$n --dport 443 -j DNAT --to-destination 127.0.0.$n:$((10441 + n))
  done
fi
ok=""
for i in 1 2 3 4; do
  if sudo ssh -f -N -i "$d/key" -o UserKnownHostsFile="$d/known_hosts" -o StrictHostKeyChecking=yes \
    -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ConnectTimeout=20 \
    -L 127.0.0.2:$lp:identitysso.betfair.com:443 -L 127.0.0.3:$((lp == 443 ? 443 : 10444)):api.betfair.com:443 \
    -L 127.0.0.4:$((lp == 443 ? 443 : 10445)):identitysso-cert.betfair.com:443 "rt@$BF_HOST"; then ok=1; break; fi
  echo "tunnel attempt $i failed - retrying"; sleep $((5 * i + RANDOM % 5))
done
[ -n "$ok" ] || { echo "could not open the UK tunnel after 4 tries"; exit 1; }
sleep 2
echo "UK tunnel to Betfair is open"
