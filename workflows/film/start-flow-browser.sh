#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
private="$root/secrets"
profile="$private/flow-browser"
transfer="$private/flow-transfer"
password="$private/flow-browser-password"
umask 077
mkdir -p "$profile" "$transfer"
cp "$root/workflows/film/flow-cdp-proxy.py" "$profile/flow-cdp-proxy.py"
if [[ ! -s "$password" ]]; then
    python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_urlsafe(24))' > "$password"
fi

if docker container inspect tellio-flow-chrome >/dev/null 2>&1; then
    docker start tellio-flow-chrome >/dev/null
else
    docker network inspect tellio-flow-private >/dev/null 2>&1 || docker network create tellio-flow-private >/dev/null
    docker run -d --name tellio-flow-chrome --restart unless-stopped \
        --network tellio-flow-private \
        --shm-size=1gb -e "PUID=$(id -u)" -e "PGID=$(id -g)" -e TZ=Etc/UTC \
        -e LC_ALL=en_US.UTF-8 -e CUSTOM_USER=tellio -e FILE__PASSWORD=/run/flow-password \
        -e CHROME_CLI='--user-data-dir=/config/flow-profile --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --lang=en-US https://flow.google.com/' \
        -p 127.0.0.1:8101:3000 -p 127.0.0.1:9225:9223 \
        -v "$profile:/config" -v "$transfer:$transfer" -v "$password:/run/flow-password:ro" \
        lscr.io/linuxserver/chrome:latest
fi

docker exec -d --user "$(id -u):$(id -g)" tellio-flow-chrome python3 /config/flow-cdp-proxy.py
tailscale serve --bg --https=8101 http://127.0.0.1:8101
