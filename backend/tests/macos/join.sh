#!/bin/bash
# The join script on a real Mac, against a throwaway headscale on the same machine.
# It installs Tailscale and trusts test certificates: only for a CI runner.
exec 2>&1
[ -n "$CI" ] || { echo "Run it on a CI runner: it changes the machine."; exit 1; }
cd "$(dirname "$0")/../.." || exit 1
W=$(mktemp -d); chmod 755 "$W"; mkdir "$W/www" "$W/hs"; BAD=""
URL=https://hs.lab; CHAIN=/Library/Keychains/System.keychain
J="curl -fsSL http://127.0.0.1:8099"
json() { python -c "import json, sys; d = json.load(sys.stdin); print($1)"; }
hs() { sudo "$W/headscale" -c "$W/hs/config.yaml" "$@" 2>/dev/null; }
key() { hs preauthkeys create -u 1 -e "${1:-1h}" -o json | json 'd["key"]'; }
mk() { python tests/macos/scripts.py "$@"; }
bad() { echo "WRONG: $*"; BAD="$BAD
$*"; }
online() { hs nodes list -o json | json '" ".join(sorted(n["given_name"] for n in d or [] if n.get("online")))'; }
# run <label> <exit code> <text it must print> <who is online after> <command>
run() {
  printf '\n======== %s\n' "$1"; local t=$SECONDS out rc now i
  out=$(bash -c "$5" < /dev/null 2>&1); rc=$?
  echo "$out"; echo "-- exit $rc in $((SECONDS - t)) s"
  # how often the client needed the second try
  grep -c "authkey already used" "$(brew --prefix)/var/log/tailscaled.log" 2>/dev/null | sed 's/^/-- refusals in the client log: /'
  [ $rc = "$2" ] || bad "$1: exit $rc, expected $2"
  case "$out" in *"$3"*) ;; *) bad "$1: no \"$3\"" ;; esac
  for i in 1 2 3 4 5; do now=$(online); [ "$now" = "$4" ] && break; sleep 2; done
  echo "-- online: $now"; [ "$now" = "$4" ] || bad "$1: online \"$now\", expected \"$4\""
}
drop() { hs nodes list -o json | json '" ".join(str(n["id"]) for n in d or [])' | tr ' ' '\n' | while read -r i; do [ -z "$i" ] || hs nodes delete -i "$i" --force < /dev/null; done; sleep 3; }

sw_vers; uname -m; brew --version | head -1
A=$(uname -m); [ "$A" = x86_64 ] && A=amd64
VER=$(sed -n 's/.*headscale\/headscale:\([0-9.]*\)@.*/\1/p' ../compose.yml)
curl -fsSL -o "$W/headscale" "https://github.com/juanfont/headscale/releases/download/v$VER/headscale_${VER}_darwin_$A"
curl -fsSL "https://github.com/juanfont/headscale/releases/download/v$VER/checksums.txt" | grep -q "^$(shasum -a 256 "$W/headscale" | cut -d' ' -f1)  headscale_${VER}_darwin_$A$" \
  || { echo "headscale $VER: checksum mismatch"; exit 1; }
chmod +x "$W/headscale"
# the control server is behind HTTPS with a certificate the Mac trusts, as in life
mk public "$W" hs.lab; echo "127.0.0.1 hs.lab" | sudo tee -a /etc/hosts
sudo security add-trusted-cert -d -r trustRoot -k "$CHAIN" "$W/public.pem" || exit 1
cat > "$W/hs/config.yaml" <<C
server_url: $URL
listen_addr: 127.0.0.1:443
tls_cert_path: $W/hs.lab.pem
tls_key_path: $W/hs.lab.key
metrics_listen_addr: 127.0.0.1:9090
grpc_listen_addr: 127.0.0.1:50443
noise: {private_key_path: $W/hs/noise.key}
prefixes: {v4: 100.64.0.0/10, v6: "fd7a:115c:a1e0::/48", allocation: sequential}
derp:
  server:
    enabled: true
    region_id: 999
    region_code: lab
    region_name: lab
    stun_listen_addr: 127.0.0.1:3478
    private_key_path: $W/hs/derp.key
    ipv4: 127.0.0.1
    automatically_add_embedded_derp_region: true
  urls: []
  paths: []
disable_check_updates: true
database: {type: sqlite, sqlite: {path: $W/hs/db.sqlite}}
policy: {mode: database}
dns:
  magic_dns: true
  base_domain: mesh.lab
  override_local_dns: false
  nameservers: {global: []}
  extra_records: [{name: nas.lab, type: A, value: 127.0.0.1}]
unix_socket: $W/hs/hs.sock
C
sudo "$W/headscale" -c "$W/hs/config.yaml" serve > "$W/hs/log" 2>&1 &
python -m http.server 8099 --bind 127.0.0.1 --directory "$W/www" > /dev/null 2>&1 &
for _ in $(seq 60); do hs users list > /dev/null && $J/ > /dev/null 2>&1 && break; sleep 1; done
hs users create default || { tail -20 "$W/hs/log"; exit 1; }

mk join "$W/www/first" $URL mac-1 "$(key)"
sudo mkdir /Applications/Tailscale.app
run "the Tailscale app is installed" 1 "стоит приложение Tailscale" "" "$J/first | sudo sh"
sudo rmdir /Applications/Tailscale.app
run "root with no user behind it" 1 "Homebrew не работает под root" "" "$J/first | sudo sh -c 'unset SUDO_USER; sh'"
run "first join, Homebrew not in PATH" 0 'нода "mac-1" подключена' mac-1 "$J/first | sudo env PATH=/usr/bin:/bin:/usr/sbin:/sbin sh"
tailscale version | head -1
for N in mac-1.mesh.lab nas.lab github.com; do
  dscacheutil -q host -a name $N | grep -q "ip_address: " || bad "name $N does not resolve"
done
run "the same command again" 0 'нода "mac-1" подключена' mac-1 "$J/first | sudo sh"
P=$(ls /Library/LaunchDaemons/*tailscale*.plist)
run "started at boot" 0 "" mac-1 "sudo launchctl bootout system $P; sleep 3; sudo launchctl bootstrap system $P; sleep 8"
run "service stopped" 0 "служба tailscaled остановлена - запускаю" mac-1 "sudo brew services stop tailscale; $J/first | sudo sh"

mk join "$W/www/re" $URL mac-1 "$(key)" --reauth
run "reconnect, the node still exists" 0 'нода "mac-1" подключена' mac-1 "$J/re | sudo sh"
mk join "$W/www/re" $URL mac-1 "$(key)" --reauth; drop
run "reconnect as the panel does it" 0 'нода "mac-1" подключена' mac-1 "$J/re | sudo sh"
# the client sometimes sends the key twice and is refused the second time: a race,
# so several attempts, and the used key has to be refused all the same
for I in 1 2 3 4 5; do
  mk join "$W/www/down" $URL mac-1 "$(key)"
  run "after tailscale down, $I" 0 'нода "mac-1" подключена' mac-1 "sudo tailscale down; $J/down | sudo sh"
  drop
  run "deleted in the panel, used key, $I" 1 "уже подключили машину" "" "$J/first | sudo sh"
  mk join "$W/www/new" $URL mac-1 "$(key)"
  run "deleted in the panel, new command, $I" 0 'нода "mac-1" подключена' mac-1 "$J/new | sudo sh"
done
run "in the network, used key" 0 'нода "mac-1" подключена' mac-1 "sudo tailscale down; $J/first | sudo sh"

sudo tailscale logout; sleep 1
OLD=$(key 1s); sleep 2; mk join "$W/www/expired" $URL mac-2 "$OLD"
run "expired key" 1 "срок команды вышел" "" "$J/expired | sudo sh"
mk join "$W/www/bad" $URL mac-2 "hskey-auth-$(printf '0%.0s' $(seq 12))-$(printf '0%.0s' $(seq 64))"
run "unknown key" 1 "больше не действует" "" "$J/bad | sudo sh"

mk roots "$W"; mk leaf "$W" nas.lab
(cd "$W" && exec python -c '
import http.server, ssl
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(s): s.send_response(200); s.send_header("Content-Length", "0"); s.end_headers()
    def log_message(s, *a): pass
class S(http.server.ThreadingHTTPServer):
    def server_bind(s): s.socket.bind(s.server_address); s.server_name, s.server_port = "nas.lab", 8443
    def handle_error(s, *a): pass
s = S(("127.0.0.1", 8443), H)
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain("nas.lab.pem", "nas.lab.key")
s.socket = c.wrap_socket(s.socket, server_side=True); s.serve_forever()') &
sleep 3
# as Safari sees it: the system's own client and the system's trust store
opens() { nscurl https://nas.lab:8443/ > "$W/nscurl" 2>&1 && ! grep -q "NSURLErrorDomain" "$W/nscurl"; }
roots() { security find-certificate -a -c "NodeRoost internal CA" "$CHAIN" | grep -c '"labl"'; }
opens && bad "the site opened before the certificate was installed"
mk join "$W/www/ca" $URL mac-1 "$(key)" --ca "$W/apple.pem"
run "join with the panel's certificate" 0 "сертификат CA панели добавлен" mac-1 "$J/ca | sudo sh"
opens || { bad "the site does not open after the join"; head -c 600 "$W/nscurl"; }
sudo security add-trusted-cert -d -r trustRoot -p ssl -p basic -k "$CHAIN" "$W/full.pem"
mk ca "$W/www/install.sh" "$W"
run "certificate command over the old root" 0 "APPLE-ROOT" mac-1 "$J/install.sh | sudo sh"
opens || { bad "the site does not open after the certificate command"; head -c 600 "$W/nscurl"; }
[ "$(roots)" = 1 ] || bad "panel roots in the keychain: $(roots), expected 1"

[ -z "$BAD" ] && { printf '\nAll checks passed\n'; exit 0; }
printf '\nWRONG:%s\n' "$BAD"; grep -iE "error|warn" "$W/hs/log" | tail -5
exit 1
