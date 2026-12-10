# Server: CT 209 `inwx-bot`

Handover notes for whoever works on the production bot next.

## Where it runs

| | |
|---|---|
| Host | home Proxmox `prxmx`, 10.0.0.144 (ssh alias `proxmox-lead`) |
| Container | CT 209 `inwx-bot`, Debian 13, 10.0.0.163, 1 core / 512 MB / 6 GB, onboot 1 |
| Path | `/opt/inwx_bot` (no git in the container: copy files) |
| Python | `/opt/inwx_bot/venv` (Python 3.13) |
| Schedule | root crontab, hourly, wrapped in `cronitor exec <monitor>` |
| Secrets | `/opt/inwx_bot/.env` (mode 600, never in the repo) |

Access: `ssh proxmox-lead`, then `pct exec 209 -- bash`. Direct SSH to
10.0.0.163 does not accept the admin keys. SSH to the host drops out for
minutes at a time (ping and :8006 keep working): retry, or bundle commands
into one session.

## Scaleway setup (2026-12-10)

- IAM application `inwx-bot` (id `ae10f619-373a-45bb-87fa-49b112200520`),
  policy `inwx-bot-domains` = permission set `DomainsDNSFullAccess` on the
  default project. One API key, description "inwx-bot CT 209" (secret only in
  `.env` on the server; rotate with `scw iam api-key create application-id=…`).
- Owner contact: private contact `v3j0vC9V…` (individual, DE, EU
  citizenship set). It is not valid for `.it` (no IT PIN).
- `.env` settings: `dry_run=false`, `max_price_eur=50`, `auto_renew=true`,
  `retry_failed_hours=24`.

## Change log

### 2026-12-10: INWX → Scaleway

- Removed from `domains.txt` (backup `domains.txt.bak-20261210`):
  it-sachverständiger.info, campingpirates.com, lieferkiste.de, xennt.com,
  festivalfire.de. 39 lines remain, 25 active, 14 commented out with `#`.
- Replaced the 2024 INWX script with the Scaleway version from this repo.
  Backups in the container: `check_domain.py.inwx-20261210`,
  `.env.inwx-20261210` (INWX credentials), `requirements.txt.inwx-20261210`,
  `domain_status.csv.inwx-20261210`.
- The old venv still contains the INWX packages; harmless, unused.
- Dry run on the server: 25 checked in ~1 s, 0 errors, all taken (the INWX
  script needed ~45 min per run). Then switched to `dry_run=false`.
- The buy path is verified up to request validation (an empty order returns
  HTTP 400 "required at least one domain", not 403); no real order has been
  placed yet.

### 2026-12-10: Cloudflare Worker removed

- Deleted the Worker script `inwx-bot` (INWX, dry run, no credentials, only a
  workers.dev URL, no routes) and removed `cloudflare-worker/` from the repo.
  Its KV namespace `INWX_BOT` (old dry-run state) was left in place.

## Rollback to INWX

```
cd /opt/inwx_bot
cp check_domain.py.inwx-20261210 check_domain.py
cp .env.inwx-20261210 .env
rm -f state.json
```
