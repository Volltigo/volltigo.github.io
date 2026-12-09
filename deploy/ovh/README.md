# Voltigo — OVH production deployment

This is the OVH-only branch. Railway is unchanged and remains the rollback
environment until the new server passes all checks.

## 1. Prerequisites

- Working OVH VPS (Ubuntu 24.04 LTS / Debian 12), public IP, SSH access.
- A domain with an A record pointing at the VPS IP and ports 80/443 open.
- Docker Engine + Docker Compose plugin installed from official Docker instructions:
  https://docs.docker.com/engine/install/ubuntu/
- HomeScreen B2B: generate a FULL XML feed in PLN/Polish, **all** brands and
  categories, including images and descriptions. Copy its private URL into
  the server environment file only.
- An existing Allegro seller OAuth application and its credentials.
- HomeScreen order API credentials and GDPR/DPA paperwork are separate
  requirements before automating shipment of customer orders.

## 2. First installation

On the OVH VPS, after Docker is installed:

```bash
sudo mkdir -p /srv/voltigo/data
sudo chown 10001:10001 /srv/voltigo/data
sudo git clone --branch voltigo-ovh-production \
  https://github.com/Volltigo/volltigo.github.io.git /srv/voltigo/app
sudo chown -R "$USER":"$USER" /srv/voltigo/app
cd /srv/voltigo/app
cp deploy/ovh/.env.example deploy/ovh/.env
chmod 600 deploy/ovh/.env
```

Set `VOLTIGO_DOMAIN`, `VOLTIGO_TLS_EMAIL`, `ADMIN_PASSWORD`,
`FLASK_SECRET_KEY`, `HOMESCREEN_XML_URL`, and the two Allegro variables in
`deploy/ovh/.env`. Generate the session key with:
`python3 -c 'import secrets; print(secrets.token_hex(32))'`.
**Do not paste any token, private XML link, or password into chat or GitHub.**
Open 22 for SSH and 80/443 for web traffic in the VPS firewall.

Start:

```bash
cd /srv/voltigo/app
sudo docker compose --env-file deploy/ovh/.env -f deploy/ovh/compose.yaml up -d --build
sudo docker compose --env-file deploy/ovh/.env -f deploy/ovh/compose.yaml ps
```

Access `https://<VOLTIGO_DOMAIN>/login`; Caddy manages TLS.

## 3. Supplier catalogue and safety gate

The XML importer streams the full feed with bounded memory. Its parsed record
tags are `product`, `item`, `offer`, `towar`, and `article`; mapping must be
validated with the HomeScreen XML sample before this is called production-ready.
It stages records before replacing the previous catalogue. By default in the
OVH configuration, it *rejects* a feed unless it contains at least 50,000
**distinct nonempty SKUs with purchase prices**.

Check `/catalog` for the actual imported count and error messages. If the
supplier feed only contains 21,000 products, that is a supplier feed scope
issue to resolve in B2B, **not** 50,000 products available for publication.
A 50,000+ catalogue is not the same as 50,000 valid Allegro offers.

Do NOT switch on automated Allegro publishing until the following are true:

1. All imported field mappings (SKU/EAN/cost/availability/photos) are verified.
2. VAT, Allegro fees, supplier fulfillment and shipping costs are verified and
   the final pricing formula is approved.
3. Duplicates and preexisting offers are reconciled via the Allegro API.
4. Stock synchronization, order forwarding, returns, and contingency handling
   pass testing with a small controlled batch.

All automatic publishing flags are **OFF** in the sample configuration.

## 4. Checking and cutover

```bash
sudo docker compose --env-file deploy/ovh/.env -f deploy/ovh/compose.yaml logs --tail=100 voltigo
sudo docker compose --env-file deploy/ovh/.env -f deploy/ovh/compose.yaml logs --tail=100 caddy
```

Only after verifying the OVH app login, supplier imports, OAuth authorization,
prices and a small set of real Allegro listings, disable Railway publication
and switch traffic. Never let two publisher instances manage the same offers.

## 5. Backup and operations

Set up a daily encrypted, off-server backup of `/srv/voltigo/data`.
SQLite's WAL mode requires a consistent backup (SQLite backup API or stopped
containers), not a copy of the live `sqlite3` file alone. Also back up the
environment secrets separately in a secure password manager. Test a restore.
Keep the OS and Docker/Caddy images updated; monitor disk, CPU and import errors.

## Current limitations

This repository is prepared for OVH, but it does not provision or pay for an
OVH VPS, cannot infer the private HomeScreen FULL XML link from a CSV link,
and cannot validate HomeScreen's real XML schema until that file is provided.
The user's OVH activation and configuration of secret credentials still have
to occur before first production deployment.
