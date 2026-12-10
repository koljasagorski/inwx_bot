# Domain bot

Checks a list of domains and automatically registers the ones that become
free. Since 2026-12-10 the CLI script uses the **Scaleway registrar API**
(Domains & DNS) instead of INWX. The repository keeps its old name.

There are two ways to run it:

- **CLI script** (this document, production): `check_domain.py`, run hourly
  by cron on Proxmox CT 209 `inwx-bot` (see "Deployment" below).
- **Cloudflare Worker** ([`cloudflare-worker/`](cloudflare-worker/README.md)):
  an older, still INWX-based prototype with a dashboard. It is deployed in
  dry-run mode without INWX credentials and therefore never buys anything.

## How a run works

1. Read `domains.txt` (one domain per line; blank lines and lines starting
   with `#` are ignored, so `#` comments a domain out).
2. Query Scaleway `GET /domain/v2beta1/search-domains` in batches of 10
   with `strict_search=true`.
3. For every domain that is available, buy it with
   `POST /domain/v2beta1/buy-domains` (one order per domain, owner =
   `SCW_OWNER_CONTACT_ID`, 1 year, auto renew) — unless a guard applies.
4. Write `domain_status.csv`, `state.json` and `log.txt`; exit code 1 if
   any search or order failed (Cronitor alerts on that).

Purchase guards:

| Guard | Behaviour |
|-------|-----------|
| exact match | buy only if the response contains exactly the requested name, `available=true` and a `create` offer; a name missing from the response is an error |
| price cap | domains above `max_price_eur` (default 50) are reported as `over_price_cap`, never bought |
| no double order | ordered domains are stored in `state.json` and never ordered again (Scaleway registers asynchronously) |
| retry pause | a failed order is retried only after `retry_failed_hours` (default 24) |
| lock | `.check_domain.lock` prevents overlapping runs |
| dry run | `dry_run=true` (the default) only reports `would_buy` |

Known limitation: `.it` needs an IT PIN (Codice Fiscale, VAT number or
passport/ID number) on the owner contact; without it the order fails and is
retried after the pause.

## Setup

```
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.sample .env            # fill in the values
cp domains.txt.sample domains.txt
venv/bin/python check_domain.py
```

The API key should belong to a dedicated IAM application whose only policy
is the permission set `DomainsDNSFullAccess` on the project.

## Configuration (`.env`)

| Variable               | Default             | Description                                   |
|------------------------|---------------------|-----------------------------------------------|
| `SCW_SECRET_KEY`       | —                   | Scaleway API secret key (required)            |
| `SCW_PROJECT_ID`       | —                   | Project for orders and billing (required)     |
| `SCW_OWNER_CONTACT_ID` | —                   | Registrar contact used as owner (required)    |
| `dry_run`              | `true`              | Report only, never buy                        |
| `max_price_eur`        | `50`                | Price cap per domain                          |
| `auto_renew`           | `true`              | Auto renew on purchased domains               |
| `retry_failed_hours`   | `24`                | Pause after a failed order                    |
| `domains_file`         | `domains.txt`       | Input list                                    |
| `csv_file`             | `domain_status.csv` | Result CSV                                    |
| `state_file`           | `state.json`        | Ordered / failed domains                      |
| `log_file`             | `log.txt`           | Log file                                      |

## Deployment

Production runs on the home Proxmox `prxmx` (10.0.0.144), CT 209 `inwx-bot`
(Debian 13, 10.0.0.163). The container has no git: files are copied to
`/opt/inwx_bot`, Python venv in `/opt/inwx_bot/venv`, `.env` only on the
server. root crontab:

```
0 * * * * cd /opt/inwx_bot && /usr/local/bin/cronitor exec <monitor> /opt/inwx_bot/venv/bin/python check_domain.py
```

Access: `ssh proxmox-lead` (host) → `pct exec 209 -- …`. Changes on the
server are recorded in [`docs/SERVER.md`](docs/SERVER.md).

## Development

```
pip install -r requirements-dev.txt
pytest
ruff check .
```
