# Security Policy

NodeRoost manages a headscale control server (VPN mesh), so security matters.

## Reporting a vulnerability

Please report security issues privately via GitHub Security Advisories
("Report a vulnerability" on the repository's Security tab) rather than opening a
public issue. We aim to acknowledge reports within a few days.

## Hardening notes

**A backup archive is the network.** `data/backups/*.tar.gz` carries the
second-factor secret in the clear, the admin's password hash, the node agents'
tokens, headscale's database and its private keys — noise and DERP — and the panel's
own CA key, which signs every internal name. Anyone holding
the file can generate your 2FA codes, work on the password hash offline and stand up
a control server with your identity. The panel writes archives `0600` inside a `0700`
directory; keep them somewhere you would keep a private key. `ops/backup-offsite.sh`
ships them into a restic repository, which is encrypted — mail attachments, object
storage without encryption and ticket systems are not.

**A session token alone does not widen access.** Anything that opens new access in
the network needs the current password, and the 2FA code when 2FA is on: connecting or
reconnecting a node, a new or changed access rule, a routing direction, a new role on
a node, the admin flag, turning a device into a server, an exit gateway, its clients
and a forced exit, and a new route or exit node. The same goes for what could redirect
or blind the network without touching access: DNS settings, a new or moved name inside
the network, a new name of a node, reissuing the CA root or turning on its installation
on the nodes, any change to the alert settings, muting or hiding a node, and the agent
commands, which carry a node's token. Removing access and neutral edits (description,
group) are not asked about. One confirmation lasts 5 minutes and
covers all of these; it belongs to the session it was given in, lives only in the
memory of that browser tab, and ends with a logout or a change of the password or 2FA.
Downloading a backup, creating an API key and changing the password or 2FA ask every
time, whatever was confirmed before. Scripts can send `password` and `otp` in the
request body instead; without either the API answers `400 stepup_required`.

This protects against a stolen or leaked session token. It does not protect against
code running inside the panel's page (XSS, a malicious browser extension) or a
hijacked browser: those can use a confirmation you have just given, or read the
password as you type it. Nor does it cover everything a session can do: it can still
remove access and names, delete nodes, turn a server into a device and change the address range, the Tailscale
version for new nodes and the backup schedule.

**The agent installs nothing the panel could have written.** The agent applies a
fixed set of commands to what the panel asks for — routes, exit node, certificate
files, open connections to cut — so a compromised panel can rearrange a node's
networking, which is bad enough, but it cannot run code there. To cut a connection
the panel only names a line in the list the agent itself has sent (the address and
port of inbound connections from the network). Updating the agent itself is the one thing
that would, and it is signed: an administrator asks for the update from the panel,
and the node installs the new script only if it verifies against the public key
baked in when a human first installed the agent, matches the sha256 in the signed
manifest, and carries a release number higher than the one it runs. The private key
lives on the maintainer's machine and never touches the panel's host, so a panel in
the wrong hands can withhold updates or offer an old signed one — the anti-rollback
check refuses that — but cannot forge a new one. The same reasoning is why the
post-certificate reload hook is a file the node's own administrator writes.

**The panel's own CA is as trusted as the panel, and its root is constrained for
exactly that reason.** The root's private key sits in the panel's database, and the
panel installs that root into every node's system trust store, so a panel in the wrong
hands could mint a certificate for a name and — combined with the DNS records it hands
out — impersonate that service to your own machines. What bounds the damage is the
root itself: it carries X.509 name constraints, written as exclusions — every
top-level domain that exists on the internet (the IANA root zone) and every IP address
are forbidden to it. So the panel is as trusted inside your invented internal domains
as it already is for routing, and it can sign nothing at all for a real site: a leaf
for `www.google.com` fails validation with "excluded subtree violation" in every
client that enforces constraints. Java does not: it ignores the constraints of a root,
and on Debian and Ubuntu with Java installed the root reaches its trust store as well.
Where that matters, keep the root off such nodes. Apple systems refuse a root with
1024 or more exclusions, so Macs, iPhones and iPads get a copy of the same root with
1021 of them: country and generic zones, large banks and services stay forbidden, while
about 400 brand zones (`.bmw`, `.lego`) and little-known non-Latin ones do not — on those
devices a stolen panel could impersonate a site there. The list is in
`backend/app/data/apple_skipped_tlds.txt`. Roots issued by earlier versions carry a permit-list
instead; reissue such a root (DNS → "Configure") to get the exclusions. The
certificates' own private keys are not affected either way: those are generated on the
nodes and never sent to the panel.

**Whoever can edit `.env` owns the panel.** `NODEROOST_ADMIN_PASSWORD_RESET=1` puts
the admin password back to the one in `.env` and switches the second factor off at
the next start — that is the recovery path for a locked-out administrator, and the
reason `.env` and the host it sits on are the real trust boundary. Keep the file
readable by root only, and treat shell access to that host as equivalent to full
access to the network the panel governs.



- The panel refuses to start with a weak/empty `NODEROOST_JWT_SECRET` or a
  default admin password.
- Login is protected by JWT + optional TOTP 2FA, brute-force rate limiting, and
  an audit log.
- The panel is meant to sit behind an IP allow-list (Caddy) and HTTPS.
- headscale's management API (`/api`, `/swagger`) is blocked on the public
  headscale vhost; only the node-facing endpoints are exposed publicly. It still
  requires its Bearer API key, which is what actually guards it — the edge block
  is defence in depth.

## Network isolation (read this before deploying)

`NODEROOST_CADDY_NETWORK` names the Docker network the reverse proxy uses to
reach NodeRoost. **Give NodeRoost a network of its own and attach the proxy to
it. Do not reuse one shared network for unrelated apps.**

The IP allow-list is enforced by the proxy, and a container next to the proxy is
already past it. Two things stand in the way of such a neighbour. The frontend
drops every request on this network that does not carry `NODEROOST_EDGE_SECRET`,
which only the proxy adds. Headscale and the backend are not on this network at
all; they are reached through the frontend.

A dedicated network is the layer under that: the only things on it are the proxy
and NodeRoost, so a leaked secret or a mistake in the proxy's labels does not
open the panel's login endpoint to unrelated containers. As one more layer,
`metrics_listen_addr` in the headscale config binds to `127.0.0.1` so metrics
never leave the container.

Concretely, with caddy-docker-proxy:

    docker network create noderoost-edge

then list that network in the proxy's `CADDY_INGRESS_NETWORKS` **and** attach the
proxy to it (`deploy/caddy-proxy.example.yml` shows both), and set
`NODEROOST_CADDY_NETWORK=noderoost-edge`. The proxy only discovers containers on
the networks it is told about, so missing either half leaves the vhosts with no
upstream (503). Verify afterwards from a container on the old shared network:
the panel's hostname should no longer resolve at all.

### IPv6 clients and Docker's userland proxy

Docker publishes ports on IPv6 as well. When the container that owns them has
no IPv6 address, Docker's userland proxy on the host accepts the IPv6
connection and opens a new one to the container from the network's gateway
(`172.x.0.1`). The allow-list, the login audit and the per-address rate limits
then see the gateway instead of the client: with `private_ranges` in
`NODEROOST_ALLOW_IPS` the panel is open to every IPv6 client, and all IPv6
clients share one rate limit. We reproduced this on a server with IPv6.

`compose.ipv6.yml` gives the container network IPv6, and Docker then forwards
the port with ip6tables, keeping the source address. `ops/install.sh` and
`ops/update.sh` turn it on when Docker can create such a network (Docker 27+
with ip6tables) and warn otherwise. With caddy-docker-proxy the ports belong to
the proxy, so create its networks with `--ipv6`. Prefer explicit subnets to
`private_ranges` in `NODEROOST_ALLOW_IPS`: it also matches Docker's own
addresses, including any other container on the host.
