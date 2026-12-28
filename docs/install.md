# Installing NodeRoost

Every step below was carried out on a clean Ubuntu box: the panel was installed,
three machines joined it (two servers and a device), and access rules,
isolation, subnets, an exit gateway, per-destination routing, backups and alerts
were all exercised. This is what was run, not what should work.

[Русская версия](install.ru.md)

---

## What you need

| | |
|---|---|
| A server | Ubuntu or Debian; 1 vCPU and 1 GB of memory is enough. Root (sudo) required. |
| Open ports | **80** and **443** (TCP) for certificates and traffic, **3478** (UDP) for the embedded DERP's STUN, which helps nodes behind NAT connect directly. |
| Two domains | One for the panel, one for the control server. Both must have an A record pointing at this server. |

**No domain?** Use [sslip.io](https://sslip.io): it resolves a name like
`panel.203-0-113-10.sslip.io` to `203.0.113.10` with no registration at all —
that is what this guide was verified on. For a permanent install prefer your own
domain: nodes remember the control server's name, and changing it later is
expensive.

**Why two domains.** headscale serves both the surface nodes connect to (which
must be public) and its management API (which must not be) on the same port. The
panel reaches the API over an internal Docker network, so only the node-facing
surface is exposed.

---

## One command

```bash
curl -fsSL https://raw.githubusercontent.com/mihsergeev/NodeRoost/main/ops/install.sh \
  | sudo bash -s -- \
      --panel-domain panel.example.com \
      --hs-domain hs.example.com \
      --allow-ips "203.0.113.10"
```

Put your own address in `--allow-ips` (`curl -s https://ifconfig.me`). Without it
the script refuses to run: the panel is the control plane of the whole network, and
an installer that puts it on the internet by itself defeats the point. To let
anyone reach the login page, say so with `--open-to-world` instead of `--allow-ips`.

It installs Docker, fetches NodeRoost into `/opt/noderoost`, generates the
secrets, brings up the panel, headscale and Caddy, obtains the certificates and
prints your credentials:

```
  NodeRoost is installed.

  Panel:           https://panel.example.com
  Control server:  https://hs.example.com
  Login:           admin
  Password:        <generated-password>
```

Let's Encrypt issues the certificate on the first request — if the page does not
open straight away, wait half a minute and reload.

The script is **idempotent**: running it again changes the domains, the address list
and, with `--public-ip`, the DERP address, but leaves the version, passwords, the
database and issued certificates alone. After a change of the control server name the
old one keeps working (`NODEROOST_HS_DOMAIN_ALIASES` in `.env`): nodes that already
joined use it, so leave its DNS record in place until they have moved. The version is
changed by `sudo ops/update.sh`.

### Options

| Option | What it does |
|---|---|
| `--panel-domain DOMAIN` | The panel's name. Required. |
| `--hs-domain DOMAIN` | The control server's name. Required. |
| `--allow-ips "LIST"` | Space-separated addresses and subnets allowed into the panel. Required unless `--open-to-world` is given. Nodes are not affected: the control server stays reachable from anywhere. |
| `--open-to-world` | Let anyone reach the login page instead of `--allow-ips`. Then a password is all that stands between the internet and the control plane. |
| `--ufw` | Configure the firewall: deny everything except SSH, 80, 443 and 3478/udp. The SSH ports come from the sshd config and from where it listens; if none are found, the firewall is left off and the script says what to do by hand. |
| `--dir PATH` | Where to install. `/opt/noderoost` by default. |
| `--version TAG` | Image version. Latest release by default. |
| `--build` | Build the images from source instead of pulling them. |
| `--public-ip ADDRESS` | Public address for the embedded DERP if detection gets it wrong. |

With an address list and the firewall:

```bash
curl -fsSL https://raw.githubusercontent.com/mihsergeev/NodeRoost/main/ops/install.sh \
  | sudo bash -s -- \
      --panel-domain panel.example.com \
      --hs-domain hs.example.com \
      --allow-ips "203.0.113.10 198.51.100.0/24" \
      --ufw
```

---

## Who may reach the panel

The list is set at install time (`--allow-ips`) and can be edited in `.env`
later — for example when your address changes or a second administrator appears.
The panel runs your whole network and has no business being open to the world.

```bash
cd /opt/noderoost
sudo nano .env          # NODEROOST_ALLOW_IPS=203.0.113.10 198.51.100.0/24
# check first: with a typo Caddy does not start, and the control server goes with it
sudo docker compose run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile
sudo docker compose up -d caddy
```

With your own caddy-docker-proxy (`compose.caddy.yml`) there is no `caddy` service:
run `sudo docker compose up -d frontend` instead. It has to be `up -d`:
`docker compose restart` does not read `.env` again.

Addresses are separated by spaces, not commas; single addresses and subnets both work. Easy to
verify: from any other address the panel stops answering (the connection is
dropped) while the control server keeps working — nodes are unaffected.

Leaving the variable empty closes the panel to everyone (`127.0.0.1` is
substituted). That is deliberate: a forgotten setting must not publish an admin
panel to the internet.

**IPv6 clients.** Docker publishes Caddy's ports on IPv6 as well. If the
container network has no IPv6, Docker's userland proxy on the host accepts an
IPv6 connection and passes it to Caddy from the network's gateway address
(`172.x.0.1`). The address list then checks that address instead of the client,
`private_ranges` in it lets every IPv6 client in, and logins and agent requests
of all IPv6 clients share one rate limit. So `ops/install.sh` and
`ops/update.sh` add `compose.ipv6.yml` (IPv6 in the container network) to
`COMPOSE_FILE` when Docker can create such a network: Docker 27 or newer with
`ip6tables` on, which is the default. Switching an existing installation
recreates the container network: the containers are removed and started again,
the data stays. When Docker cannot do it, the network stays on IPv4 and the
script warns about it. Then upgrade Docker, or keep the panel's domain without
an AAAA record. A host firewall that rewrites ip6tables after Docker has started
drops Docker's chains, and the network cannot be created either: restart Docker
(`sudo systemctl restart docker`) and run `sudo ops/update.sh` again.
`NODEROOST_IPV6=0` in `.env` keeps IPv6 off. To check:
`docker network inspect <project>_internal --format '{{.EnableIPv6}}'` prints
`true`.

---

## Firewall (optional, but worth it)

`--ufw` at install time does this for you. By hand:

```bash
sudo ufw allow OpenSSH    # SSH not on 22: sudo ufw allow <port>/tcp
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw route allow 80/tcp
sudo ufw route allow 443/tcp
sudo ufw route allow 3478/udp
sudo ufw enable
```

**About `route allow`.** Ports published by Docker traverse the FORWARD chain,
not INPUT — a plain `ufw allow 443/tcp` does not cover them and the rule simply
never matches. It has to be `ufw route allow`.

You may close 3478/udp, but then nodes behind NAT will fall back to a relay more
often instead of connecting directly, which is slower.

---

## Joining machines

Joining is one command; the panel hands it to you under "Add" in **Servers** or
**Devices**. Windows (PowerShell **as administrator**):

```
irm https://hs.example.com/join/<token> | iex
```

A Windows machine added as a server stays in the network even when nobody is
signed in. If you added it as a device and changed the type later, run
`tailscale set --unattended` on it yourself, or it disappears after a reboot
until someone signs in.

Linux and macOS:

```
curl -fsSL https://hs.example.com/join/<token> | sudo sh
```

The script behind that link installs the pinned Tailscale client, joins the machine
to your control server and puts the panel's root into its trust store. The link
lives for an hour — as long as the one-time key inside it — and for 10 minutes after
the first download, enough to repeat a failed run. The script itself is
shown next to the command for anyone who wants to read it first.

Sent the link to the wrong place? Until a machine has joined with it, the
invitation is listed at the top of **Servers** and **Devices**: press "Revoke".

Where to get it: **Servers → Add server** (or **Devices → Add device**), then a
name and the OS.

It installs the right Tailscale version — from the panel's local mirror first,
falling back to the official site — and joins the machine. It shows up in the
list within seconds; the dialog updates by itself, there is nothing to wait for.

The key is single-use and lives for an hour. The script's first line turns off
shell history so the key never lands there.

**Servers and devices.** This split is the panel's own; headscale has no such
notion. Access can be opened to a server, never to a device — devices cannot see
each other at all. The class is detected automatically (roles, an approved
subnet or gateway mode mean a server) and can be set by hand on the node's card.

**The agent.** Needed if you want the panel to drive what a node advertises:
subnets, exit mode, routing directions. Its install command is on the node's
card under "Agent". Without it the node still works — you just configure routes
on the machine itself. The agent also cuts connections to the server that no rule
allows any more; without it an SSH session opened earlier can outlive the access.
It sees connections to the server's address in the mesh. If the server advertises a
subnet and a client came in by the server's address in that subnet, the connection
lives until it is closed.

---

### How names inside the network reach the nodes

The panel writes the route into headscale itself (`dns.nameservers.split`), and it
depends on the kind of domain the name lives in:

* **Invented** (`nas.mesh`, `loki.lab`) - the whole domain goes to the mesh
  (`mesh: [100.100.100.100]`). It does not exist on the internet, there is nothing
  to take away from the node, and the next name in that domain needs no config edit.
* **Real** (`panel.example.com`) - only the name itself is routed. That domain lives
  its own life: routing all of it would take the node's entire resolution for it,
  and neighbouring public names would stop opening.

A node then asks the mesh about exactly these names and its own resolver about
everything else. A new route needs headscale restarted (~10-15 s), so the panel
edits the config only when the route is genuinely new; a name that went away keeps
its route - it is harmless and gets cleaned up at the next DNS settings change.

**The "DNS servers" field is best left empty.** It is only needed if you want to
force your own resolver onto the nodes: the Tailscale client takes those servers as
the primary ones for EVERY name, and then a server with its own resolver stops
seeing the company's internal names - see the next section.

### DNS: what nodes ask the mesh for

There has been no "Mesh DNS" tick since 0.17.0: every node takes mesh DNS, and on a
node with the agent the panel turns it on by itself within a minute. By default this
is harmless: a node asks the mesh only for the names of the network
(`*.<base domain>` and the "names inside the network" from the DNS section) and its
own resolver for everything else.

It is different when DNS servers are set and **Use these servers only** is on: nodes
then hand over **all** of their DNS, not just the network names. On Linux that is `~.`
on the tailscale0 interface, on Windows an NRPT rule for every name. A server
with its own resolver (corporate split-horizon, cloud, local) then quietly stops
seeing internal names and starts getting the public addresses of the same
services. If the panel's resolvers are unreachable from its network at all, it
loses resolution completely. The server keeps running, so this gets noticed late
and by accident. Turn this mode on only if every node can reach those servers and
they know all the names the nodes need.

A public name overridden in the mesh keeps its private answer. For other names
below that exact name, Tailscale queries the DNS servers configured in the panel,
even when **Use these servers only** is off. With no servers configured, those names
receive NXDOMAIN. Sibling domains keep their usual resolver. Queries inside
private zones stay in the mesh.

After upgrading from 0.25.4 or earlier, click **Apply** in the DNS settings once to
refresh the existing routes. This applies the new configuration by restarting Headscale.

## Next

- **Change the password** and turn on the second factor: ⚙ → Change password, ⚙ → Two-factor.
- **Check access.** Nothing is allowed right after install: until you write a
  rule, nodes cannot see each other.
- **Set up alerts** (⚙ → Alerts): Telegram or a webhook. They fire when a server
  goes down and when a key is about to expire. If the network drops briefly at
  night, set a delay there: an outage shorter than that sends no alert.
- **Treat a backup as a private key.** The archive carries the second-factor
  secret, the admin's password hash, the agent tokens and headscale's own private
  keys — see [SECURITY.md](../SECURITY.md).
- **Backups** run daily on their own (⚙ → Backups). An archive is a consistent
  snapshot of the headscale database and the panel's settings; restoring is
  covered by `ops/restore.sh`. You can restore onto another machine too — the
  script issues the panel a fresh key to the headscale database it just restored.
- **A watchdog** is already in place: `/lib65/noderoost/panel-watchdog.sh` checks
  the panel's pulse every five minutes and, if it goes quiet, raises the alarm
  itself — outside the panel. Nobody else would be left to report its death. It
  honours the delay from ⚙ → Alerts the same way the panel does.

---

## Backups off the server

The panel's archives sit next to the panel itself, in `data/backups`, so they do
not survive losing the server. `ops/backup-offsite.sh` ships them into restic:

```bash
sudo install -d -m700 /lib65/noderoost
sudo tee /lib65/noderoost/offsite.env >/dev/null <<'EOF'
export RESTIC_REPOSITORY="rest:https://user:pass@backup.example.com/noderoost/"
export RESTIC_PASSWORD='repository encryption password'
EOF
sudo chmod 600 /lib65/noderoost/offsite.env
sudo apt install -y restic
cd /opt/noderoost && sudo ops/update.sh
```

The rest happens on its own: `update.sh` and `install.sh` see `offsite.env`, put
the script into `/lib65/noderoost` and add a cron entry for 03:30. A failed upload
sends a message to the same channel as the panel's alerts, and a second one when it
starts working again. Without that the failure would go unnoticed: archives keep
piling up on the server, the panel shows a fresh backup, and everything looks fine.

Keep the encryption password **somewhere other than this server** as well: the
archives cannot be opened without it, and on the server it exists only in
`offsite.env`. Use single quotes — inside double quotes the shell would expand `$`
in the password.

If the server is lost, install the panel on a new one (`ops/install.sh`), put
`offsite.env` back and fetch the archive:

```bash
sudo apt-get install -y restic
sudo sh -c '. /lib65/noderoost/offsite.env; restic restore latest --target /root/nr'
sudo find /root/nr -name '*.tar.gz' | sort | tail -3
cd /opt/noderoost && sudo ops/restore.sh /root/nr/PATH/TO/ARCHIVE.tar.gz
```

Sign in afterwards with the password and 2FA of the old panel. If the new server has another
address or other names, the script prints a ready `ops/install.sh` command at the end: run it,
otherwise nodes that cannot connect directly lose each other.

Prefer an append-only repository (rest-server): then taking over the panel's server
does not let anyone erase the older copies. Retention in that mode is configured on
the storage side — the script never deletes anything.

---

## Installing without the script

Nothing magic happens in it — the same steps by hand:

```bash
sudo install -d -o "$USER" /opt/noderoost
git clone https://github.com/mihsergeev/NodeRoost.git /opt/noderoost
cd /opt/noderoost
install -m 600 .env.example .env
# fill in: domains, NODEROOST_ALLOW_IPS, secrets (openssl rand -hex 32),
# NODEROOST_VERSION, COMPOSE_FILE=compose.yml:compose.tls.yml:compose.ipv6.yml
# (without :compose.ipv6.yml on Docker older than 27, see "IPv6 clients")

mkdir -p data/headscale/config
sed -e "s|^server_url:.*|server_url: https://hs.example.com|" \
    -e "s|^\( *ipv4: *\)[0-9.]*|\1203.0.113.10|" \
    deploy/headscale/config.example.yaml > data/headscale/config/config.yaml

# the backend runs as uid 10001 and writes to ./data: without this it stops with
# "/data is not writable" and the panel answers 502
sudo ops/data-owner.sh
docker compose up -d
# the panel comes up without a headscale key and says so on its health page
docker compose exec headscale headscale apikeys create --expiration 3650d
# put the key into .env → NODEROOST_HEADSCALE_API_KEY
docker compose up -d backend
# once more: headscale has created its database, the panel needs to read it
sudo ops/data-owner.sh
# host helpers (applying DNS changes, logs, watchdog) are installed by update.sh
sudo ops/update.sh
```

**Your own reverse proxy instead of Caddy.** Drop `compose.tls.yml` from
`COMPOSE_FILE` — the frontend publishes `NODEROOST_BIND` again
(`127.0.0.1:8080` by default), proxy to that. For the control server's domain
reproduce the rules from `deploy/Caddyfile`: `/api*` and `/swagger*` → 404,
`/pkgs/*`, `/agent/*`, `/join/*` and `/ca/*` → the frontend, everything else →
`headscale:8080`. `/join/*` and `/ca/*` are easy to miss, and without them nodes
cannot join (the command from the panel returns 404) and the root certificate for
internal names cannot be installed.
Set `NODEROOST_TRUSTED_PROXY_HOPS=2` in `.env`: behind one more proxy the panel
otherwise sees every client with the proxy's address, so one person's wrong
passwords lock the login for everyone and agents share one request limit.
headscale is not published on the host: if your proxy is not in the same Docker
network, publish it with an override (`ports: ["127.0.0.1:8081:8080"]` for the
`headscale` service) and proxy to that port.
If your proxy writes request headers to its logs, drop `X-Noderoost-Agent`
there: it carries the node agent's token.
For caddy-docker-proxy there is a ready override: `compose.caddy.yml`. The proxy network is usually shared with other projects, so only the frontend joins it and it accepts only requests carrying the `X-Noderoost-Edge` header with `NODEROOST_EDGE_SECRET` from `.env` (Caddy sets it through the labels; `ops/install.sh` and `ops/update.sh` create the value). headscale stays on the internal network: the control server's domain goes through the frontend on port 8081.
Your own proxy publishes ports 80 and 443 itself, so the IPv6 note above is about
its networks: create them with `--ipv6` (`docker network create --ipv6
noderoost-edge`), otherwise the proxy sees every IPv6 client as the gateway
address and `NODEROOST_ALLOW_IPS` checks that address.

---

## Updating the agent on nodes

The agent is a small script that lives on the node. A new panel release does not
change it by itself: a person asks for the update, and the node installs **only what
is signed**.

On the node's card (Routes) the panel says the agent is from an earlier release and
offers **Update the agent**. The node then:

1. fetches the release manifest and its signature;
2. verifies the signature with the **public key baked into it at install time** — the
   one the panel had when a human started the installation;
3. checks the sha256 of the script it received against the signed manifest;
4. refuses a release no newer than its own (anti-rollback);
5. fills in its own values — the panel address and the verification key come from
   itself, not from the file it was sent — and reinstalls.

The private signing key **is not on the panel's host**. A panel in the wrong hands can
withhold updates or offer an old signed release (the rollback check refuses it), but
cannot hand out a script of its own.

**Running your own build?** Issue your own key pair:

```bash
python agent-signing/keygen.py            # once; the private key stays out of git
python agent-signing/protect_key.py       # close it with a passphrase
python agent-signing/release.py N         # sign; N is above "release" in backend/app/agent_dist/manifest.json
```

`release.py` signs exactly the script text the panel hands to nodes and puts the
manifest and signature into the panel's image. Forget to sign, and the panel offers no
button and says plainly that the release is unsigned.

## Certificates for names inside the network

A service inside the network wants to open over `https://` without browser
warnings. A public certificate authority cannot help here by construction: it signs
only names visible from the internet and publishes every one of them in CT logs —
that is, it asks you to expose exactly what you did not want exposed.

So the panel issues them itself: it has its own root, and that root needs no
domain, no DNS record, no open port and no internet. The name can be anything
(`nas.mesh`, `router.lan`), issuing is instant and there are no rate limits.

In the **DNS** section every name that points at a node has a "certificate" tick.
Tick it and the service has its papers a minute later:

1. The key is generated **on the node** (`openssl` needed) and never leaves it:
   only the signing request (CSR) travels up.
2. The panel signs it with its root and answers with the chain.
3. The agent writes `/etc/noderoost/certs/<name>.crt` and `.key` and, if you put a
   `/lib65/noderoost-agent/cert-hook.sh` next to it, runs that — to reload nginx,
   caddy or a container. The panel sends no commands to execute: what to restart is
   decided on the node.
4. A month before expiry the whole thing repeats on its own.

### The root: domains, validity, installing it

The panel creates the root with the first such name and **hands it out on its
own**: a server joined with the enrollment script gets it while it joins, and a
node running the agent puts it into the system trust store and keeps the right one
there (the state carries the fingerprint, and the node fetches the file by it).
Clear "install the root on nodes automatically" in the DNS section and the nodes
remove it again — trust switched off has to disappear, not merely stop being
refreshed.

A machine joined by hand is not sent wandering through settings either — the card
carries a command:

```
irm https://hs.example.com/ca/install.ps1 | iex            # admin PowerShell
curl -fsSL https://hs.example.com/ca/install.sh | sudo sh  # Linux and macOS
```

The script removes the panel's previous certificate, installs the current one and
prints its fingerprint — compare it with the one in the card. Run it as a command:
saved to a `.ps1` file, Windows PowerShell 5.1 reads it as ANSI and chokes on the
non-ASCII text (if you do save it, save as UTF-8 **with a BOM**). Android and iOS
cannot be scripted: download the file (`https://hs.example.com/ca/noderoost-ca.crt`
or the button in the panel), move it to the device and switch on full trust in
settings.

**iPhone, iPad and Mac have their own certificate**: the "For iPhone, iPad and Mac"
button or `https://hs.example.com/ca/noderoost-ca-apple.crt`. Apple systems refuse a
root with 1024 or more excluded domains, and the regular one has 1438: it installs,
but no name opens. This is the same root with the same key, and certificates for names
match both. It excludes 1021 domains: brand zones (`.bmw`, `.lego`) and little-known
non-Latin ones are left out. The join and install scripts pick it on a Mac by
themselves; its fingerprint is different.

**The domains are yours to invent, and there is nothing to add.** The root is
constrained by EXCLUSION rather than permission: every top-level domain that really
exists on the internet is forbidden to it (the IANA root zone — 1438 of them at the
time of issue), as is every IP address. Everything else is free, which means made-up
domains: `mesh`, `acme`, `lab`.

Hence the important property: **a new project works immediately**. A `newproj`
appears tomorrow — create `grafana.newproj` and the certificate is issued; no
reissuing the root, no walking around with it. A permit-list would do the opposite:
every new domain would mean a new root and a trip to every machine.

The flip side is that a name in a real domain (`nas.example.com`) will not be
signed, and that is protection rather than a defect: otherwise whoever took the
panel could mint a certificate for a bank or a mail service and your machines would
believe it. You can check it from outside:

```
openssl verify -CAfile noderoost-ca.crt leaf.pem
# for www.google.com → error 48: excluded subtree violation
```

The list of forbidden domains is refreshed with `python ops/build-tlds.py` and goes
into the root when it is issued; in an already issued root the constraints are baked
in.

**The lifetime is set with "Configure"** — 20 years by default, up to 30. That is
the only reason worth issuing a new root: the old one stops working afterwards,
nodes pick the new one up within a minute, and laptops and phones have to be visited
by hand.

That CA's private key lives in the panel's database and travels in its backup:
whoever holds the panel can mint a certificate for any **internal** name. For a network the panel already governs that is acceptable; if it is not,
switch the automatic install off and place the root only where you want it.

## When something is wrong

**The panel does not open and there is no certificate.** Check that both domains
resolve to this server and that 80/443 are reachable from outside — Let's
Encrypt validates over port 80. Logs: `sudo docker compose logs caddy --tail 30`.

**Locked out: the password, the second factor, or both are gone.** The panel has no
"forgot password" link on purpose — it would be a way in. Recovery goes through the
server, because whoever holds the server holds the panel anyway:

```bash
cd /opt/noderoost
sudo sed -i 's/^NODEROOST_ADMIN_PASSWORD_RESET=.*/NODEROOST_ADMIN_PASSWORD_RESET=1/' .env
sudo docker compose up -d backend      # sets the password back to NODEROOST_ADMIN_PASSWORD
                                       # and switches the second factor off
sudo sed -i 's/^NODEROOST_ADMIN_PASSWORD_RESET=.*/NODEROOST_ADMIN_PASSWORD_RESET=0/' .env
sudo docker compose up -d backend      # put the switch back, or the next restart resets again
```

Sign in with the password from `.env`, change it and turn the second factor on again.
Every session issued earlier stops working, and the reset is written to the log.

**No certificate after several reinstalls.** The caddy log says `too many
certificates (5) already issued for this exact set of identifiers`. Let's Encrypt
allows five certificates per week for the same name; the counter resets on its
own and the error states when. If you cannot wait, install under another name.
Keep the `data/caddy` directory across reinstalls — it holds the certificates
already issued, so nothing has to be issued again.

**The panel refuses the connection from one address and works from another.**
The address list did that; see `NODEROOST_ALLOW_IPS` in `.env`.

**Nodes will not join.** `curl https://hs.example.com/health` must return 200
from anywhere. A 404 means you are hitting the panel's domain, not the control
server's.

**headscale is in a restart loop.** `sudo docker compose logs headscale --tail 5`
gives the reason, usually a hand-edited `config.yaml`. A `.bak` sits next to it:

```bash
cd /opt/noderoost
sudo cp data/headscale/config/config.yaml.bak data/headscale/config/config.yaml
sudo docker compose restart headscale
```

`nano` and `vi` cannot save this file in place, not even as root ("Permission
denied"): the directory is shared with the panel, and the kernel protects files of
other users in it. Edit a copy and put it back with `sudo cp`.

**A node is listed but its routes are not applied.** Check the agent on the
node's card — it should say "applied". If it says "not installed", install it
with the command shown there.

**The panel cannot see headscale (`headscale: unconfigured`).**
`NODEROOST_HEADSCALE_API_KEY` is empty in `.env`. Create one with
`sudo docker compose exec headscale headscale apikeys create --expiration 3650d`, put it
into `.env` and apply it with `sudo docker compose up -d backend`.

**A name inside the network resolves, but the site will not open:
`ERR_HTTP2_PROTOCOL_ERROR` (`Empty reply from server` in curl).** That is what a
service that decides for itself who may come in — by the client's address — looks
like from outside: the connection and TLS go through, the request is cut off. If it
lives in Docker on that node, the address from the network never reaches it:
Tailscale by default replaces the sender's address on traffic it forwards onward
(into a container, into the LAN behind the node), so the service sees the docker
bridge and does not recognise its own. On the node:

```bash
sudo iptables -t nat -S ts-postrouting     # a MASQUERADE on mark 0x40000 — that's it
sudo tailscale set --snat-subnet-routes=false   # stop replacing the address
```

The setting lives in Tailscale itself and survives restarts, but `tailscale up
--reset` clears it — that is, joining the node again through the panel. Repeat the
command after that.

---

## Updating and removing

```bash
cd /opt/noderoost && sudo ops/update.sh
```

It fetches the new code, pulls the new version's images up front, takes a backup
with the panel's own code when the version changes (`data/backups`; the archive's
path is printed and appears in the rollback hint), carries the version number into
`.env` and brings the stack up. If the images cannot be pulled or the backup fails,
the update stops before `.env` is touched. To update without the backup:
`sudo env NODEROOST_UPDATE_SKIP_BACKUP=1 ops/update.sh`. A Headscale image pinned
in `.env` (`NODEROOST_HEADSCALE_IMAGE`) is left as it is, with a warning when it
lags behind the release. A plain `git pull` is not enough: image tags come from
`NODEROOST_VERSION` in `.env`, which is yours and git leaves it alone — every
command succeeds and the panel stays on the old build.

When a release moves the database to a new PostgreSQL major version, `update.sh`
moves the data before `.env` is changed: it stops the backend, dumps the old
cluster into `data/pre-update`, restores it into a new cluster next to it, checks
the row count of every table and switches only when they match. The old cluster
(`data/postgres/<old major>`) stays untouched as the way back; the rollback hint
says how to start the previous version on it. Remove it once the panel works. The
move needs free space of about twice the database plus 256 MB.

After the start the script waits up to five minutes for the panel to answer and
checks that every service that ran before is running again. If not, it puts the
previous version back on its own: the code, `.env` and the database image, the
panel database from the dump when a migration has changed its schema, and the
headscale database when its version has changed (headscale stops for a moment
before such an update so that its database can be copied). It then prints the
reason, saves the container logs of the failed version to
`data/pre-update/failed-update.log` and exits with code 1. There is no automatic
rollback when the version does not change (a repeated run included), when the
panel did not answer before the update either, when the code of the previous
version is not in git, when the schema has changed and the dump was skipped, or
when Headscale has changed its version and there is no copy of its database: the
script then prints the manual steps. Whatever was written after the dump and the
copy is lost with the rollback: changes in the panel, nodes that joined in those
minutes. An update cut off by Ctrl+C is rolled back too. A lost SSH connection does
not disturb it: the update runs apart from the terminal and finishes on its own, see
`data/pre-update/update.log`. The same goes for a run without a terminal
(`ssh host 'sudo ops/update.sh'`, cron, Ansible). If the server restarts or the
script is killed in the middle, run it again within a day: it goes on and, if the new
version does not work, returns the one it started from. An update that stops before it
touches `.env` (no images, no space) puts the code and the database image back. A
second run next to an update, an installation or a restore that is still going does
not start. Your own
commits on top of the new version stay in a `before-rollback-…` branch. To keep the new version for
troubleshooting: `sudo env NODEROOST_UPDATE_NO_ROLLBACK=1 ops/update.sh`.

Remove everything including the data:

```bash
cd /opt/noderoost && sudo docker compose down -v
sudo systemctl disable --now noderoost-hs-apply.path noderoost-hs-logs.path
sudo rm -rf /opt/noderoost /lib65/noderoost /lib65/scripts/noderoost
sudo rm -f /etc/systemd/system/noderoost-hs-* && sudo systemctl daemon-reload
sudo rm -f /etc/cron.d/noderoost-watchdog /etc/cron.d/noderoost-offsite
```
