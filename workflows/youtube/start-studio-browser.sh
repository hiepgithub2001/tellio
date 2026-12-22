#!/usr/bin/env bash
# A Chrome for YouTube Studio, apart from Flow's: its own Google sign-in (the channel's account), profile
# and DevTools port, so Studio work never touches the Flow account and the reverse.
# Desktop to sign in: Tailscale Serve port 8102 (user tellio, password in secrets/youtube-browser-password).
# DevTools: NAS loopback port 9226 only.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
private="$root/secrets"
profile="$private/youtube-browser"
transfer="$private/youtube-transfer"
password="$private/youtube-browser-password"
umask 077
mkdir -p "$profile" "$transfer"
cp "$root/workflows/film/flow-cdp-proxy.py" "$profile/cdp-proxy.py"
if [[ ! -s "$password" ]]; then
    python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(24))' > "$password"
fi

if docker container inspect tellio-youtube-chrome >/dev/null 2>&1; then
    docker start tellio-youtube-chrome >/dev/null
else
    docker network inspect tellio-youtube-private >/dev/null 2>&1 || docker network create tellio-youtube-private >/dev/null
    docker run -d --name tellio-youtube-chrome --restart unless-stopped \
        --network tellio-youtube-private \
        --shm-size=1gb -e "PUID=$(id -u)" -e "PGID=$(id -g)" -e TZ=Etc/UTC \
        -e LC_ALL=en_US.UTF-8 -e CUSTOM_USER=tellio -e FILE__PASSWORD=/run/browser-password \
        -e CHROME_CLI='--user-data-dir=/config/youtube-profile --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --lang=vi https://studio.youtube.com/' \
        -p 127.0.0.1:8102:3000 -p 127.0.0.1:9226:9223 \
        -v "$profile:/config" -v "$transfer:$transfer" -v "$password:/run/browser-password:ro" \
        lscr.io/linuxserver/chrome:latest
fi

docker exec -d --user "$(id -u):$(id -g)" tellio-youtube-chrome python3 /config/cdp-proxy.py
tailscale serve --bg --https=8102 http://127.0.0.1:8102
echo "Sign in at https://$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'):8102"
echo "user tellio, password: $private/youtube-browser-password"
