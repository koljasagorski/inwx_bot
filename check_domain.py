"""Domain bot: checks a list of domains at the Scaleway registrar and buys free ones.

Runs on demand or from cron. Every purchase goes through these guards:
- exact match only: the registrar must answer for exactly the requested name,
  report it available and offer a "create" action
- price cap: domains above ``max_price_eur`` are reported, never bought
- one order per domain; ordered domains are remembered in the state file and
  never ordered twice (Scaleway registers asynchronously)
- a failed order is not retried for ``retry_failed_hours``
- a lock file prevents two runs from overlapping
- ``dry_run=true`` reports what would be bought without buying
"""

import csv
import fcntl
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import find_dotenv, load_dotenv

# .env and all data files are resolved relative to the working directory.
load_dotenv(find_dotenv(usecwd=True))

API_BASE = os.getenv("scw_api_url", "https://api.scaleway.com/domain/v2beta1")
LOG_FILE = os.getenv("log_file", "log.txt")
DOMAINS_FILE = os.getenv("domains_file", "domains.txt")
CSV_FILE = os.getenv("csv_file", "domain_status.csv")
STATE_FILE = os.getenv("state_file", "state.json")
LOCK_FILE = os.getenv("lock_file", ".check_domain.lock")
SEARCH_BATCH_SIZE = 10  # API maximum per search request
REQUEST_TIMEOUT = 30


def env_bool(name, default):
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class ScalewayApiError(Exception):
    def __init__(self, status, msg, context=""):
        self.status = status
        self.msg = msg
        self.context = context
        super().__init__(f"API error {context}. HTTP {status}: {msg}")


def setup_logging():
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s %(levelname)s:%(message)s")
    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(logging.WARNING)
    console.setFormatter(fmt)
    root.addHandler(console)


class ScalewayRegistrar:
    def __init__(self, secret_key, project_id, owner_contact_id, session=None):
        self.project_id = project_id
        self.owner_contact_id = owner_contact_id
        self.session = session or requests.Session()
        self.session.headers.update({"X-Auth-Token": secret_key})

    def _request(self, method, path, context, **kwargs):
        resp = self.session.request(method, f"{API_BASE}{path}", timeout=REQUEST_TIMEOUT, **kwargs)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                msg = body.get("message") or json.dumps(body)
            except ValueError:
                msg = resp.text[:300]
            raise ScalewayApiError(resp.status_code, msg, context)
        return resp.json()

    def search(self, domains):
        """Return {domain: AvailableDomain dict} for up to 10 domains (exact names only)."""
        params = [("domains", d) for d in domains]
        params.append(("strict_search", "true"))
        data = self._request("GET", "/search-domains", "during domain search", params=params)
        return {
            entry.get("domain", "").lower(): entry
            for entry in data.get("available_domains", [])
        }

    def buy(self, domain, auto_renew):
        body = {
            "domains": [domain],
            "duration_in_years": 1,
            "project_id": self.project_id,
            "owner_contact_id": self.owner_contact_id,
            "auto_renew": auto_renew,
        }
        return self._request("POST", "/buy-domains", "during purchase", json=body)


def load_domains(path):
    """Read the domain list. Blank lines and lines starting with '#' are skipped."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Domain list file not found: {path}")
    domains = []
    seen = set()
    with p.open(encoding="utf-8") as f:
        for line in f.read().splitlines():
            name = line.strip().lower()
            if not name or name.startswith("#") or name in seen:
                continue
            seen.add(name)
            domains.append(name)
    return domains


def load_state(path):
    p = Path(path)
    if not p.is_file():
        return {"ordered": {}, "failed": {}}
    with p.open(encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("ordered", {})
    state.setdefault("failed", {})
    return state


def save_state(path, state):
    tmp = Path(f"{path}.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False, sort_keys=True)
    tmp.replace(path)


def offer_price_eur(entry):
    """Price of the 'create' offer in EUR, or None if the domain can't be registered."""
    offer = ((entry.get("tld") or {}).get("offers") or {}).get("create")
    if not offer:
        return None
    price = offer.get("price") or {}
    if price.get("currency_code", "EUR") != "EUR":
        return None
    return int(price.get("units", 0)) + int(price.get("nanos", 0)) / 1e9


def to_ascii(domain):
    """Punycode form of an IDN (the registrar may answer with either form)."""
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return domain


def recently_failed(state, domain, now, retry_hours):
    failed = state["failed"].get(domain)
    if not failed:
        return False
    when = datetime.fromisoformat(failed["at"])
    return now - when < timedelta(hours=retry_hours)


def status_row(domain, available, action, detail="", price=None):
    return {
        "domain": domain,
        "available": available,
        "action": action,
        "detail": detail,
        "price_eur": "" if price is None else f"{price:.2f}",
    }


def decide(domain, entry, state, now, cfg):
    """Pure decision for one domain: returns (row, should_buy, price)."""
    if entry is None:
        return status_row(domain, None, "error", "missing in registrar response"), False, None
    if not entry.get("available"):
        return status_row(domain, False, "skipped", "already registered"), False, None
    price = offer_price_eur(entry)
    if price is None:
        return status_row(domain, True, "skipped", "no create offer for this TLD"), False, None
    if domain in state["ordered"]:
        task = state["ordered"][domain].get("task_id", "")
        return status_row(domain, True, "already_ordered", f"task {task}", price), False, price
    if price > cfg["max_price_eur"]:
        detail = f"price {price:.2f} EUR above cap {cfg['max_price_eur']:.2f}"
        return status_row(domain, True, "over_price_cap", detail, price), False, price
    if recently_failed(state, domain, now, cfg["retry_failed_hours"]):
        detail = f"last order failed: {state['failed'][domain].get('error', '')}"
        return status_row(domain, True, "retry_later", detail, price), False, price
    if cfg["dry_run"]:
        return status_row(domain, True, "would_buy", "dry run", price), False, price
    return None, True, price


def buy_one(registrar, domain, price, state, now, auto_renew):
    try:
        order = registrar.buy(domain, auto_renew)
    except (ScalewayApiError, requests.RequestException) as e:
        logging.error("Failed to order domain %s: %s", domain, e)
        state["failed"][domain] = {"at": now.isoformat(), "error": str(e)[:300]}
        return status_row(domain, True, "purchase_failed", str(e), price)
    task_id = order.get("task_id", "")
    state["ordered"][domain] = {"at": now.isoformat(), "task_id": task_id, "price_eur": price}
    state["failed"].pop(domain, None)
    logging.info("Domain %s ordered (%.2f EUR), task %s.", domain, price, task_id)
    return status_row(domain, True, "ordered", f"task {task_id}", price)


def run(registrar, domains, state, cfg, now=None):
    now = now or datetime.now(timezone.utc)
    statuses = []
    for start in range(0, len(domains), SEARCH_BATCH_SIZE):
        batch = domains[start:start + SEARCH_BATCH_SIZE]
        try:
            results = registrar.search(batch)
        except (ScalewayApiError, requests.RequestException) as e:
            logging.error("Search failed for %s: %s", ", ".join(batch), e)
            statuses.extend(status_row(d, None, "error", str(e)) for d in batch)
            continue
        for domain in batch:
            entry = results.get(domain) or results.get(to_ascii(domain))
            row, should_buy, price = decide(domain, entry, state, now, cfg)
            if should_buy:
                row = buy_one(registrar, domain, price, state, now, cfg["auto_renew"])
            if row["action"] == "skipped" and row["detail"] == "already registered":
                logging.info("Domain %s is not available.", domain)
            elif row["action"] != "purchase_failed":
                logging.info("Domain %s: %s %s", domain, row["action"], row["detail"])
            statuses.append(row)
    return statuses


def write_csv(path, statuses):
    try:
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f, fieldnames=["domain", "available", "action", "detail", "price_eur"]
            )
            writer.writeheader()
            writer.writerows(statuses)
    except OSError as e:
        logging.error("Failed to write CSV: %s", e)


def print_summary(statuses):
    header = f"{'Domain':40} {'Avail':5} {'Action':16} {'Price':>8} Detail"
    print(header)
    print("-" * len(header))
    for s in statuses:
        avail = {True: "yes", False: "no"}.get(s["available"], "-")
        print(f"{s['domain']:40} {avail:5} {s['action']:16} {s['price_eur']:>8} {s['detail']}")


def load_config():
    missing = [
        name for name in ("SCW_SECRET_KEY", "SCW_PROJECT_ID", "SCW_OWNER_CONTACT_ID")
        if not os.getenv(name)
    ]
    if missing:
        raise ValueError(f"Missing environment variables: {', '.join(missing)}")
    return {
        "secret_key": os.environ["SCW_SECRET_KEY"],
        "project_id": os.environ["SCW_PROJECT_ID"],
        "owner_contact_id": os.environ["SCW_OWNER_CONTACT_ID"],
        "dry_run": env_bool("dry_run", True),
        "auto_renew": env_bool("auto_renew", True),
        "max_price_eur": float(os.getenv("max_price_eur", "50")),
        "retry_failed_hours": float(os.getenv("retry_failed_hours", "24")),
    }


def main():
    setup_logging()
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logging.warning("Another run is still active, exiting.")
        return 0

    try:
        cfg = load_config()
        domains = load_domains(DOMAINS_FILE)
        state = load_state(STATE_FILE)
    except (ValueError, OSError, json.JSONDecodeError) as e:
        logging.error("An error occurred: %s", e)
        print(f"Abbruch: {e}", file=sys.stderr)
        return 1

    registrar = ScalewayRegistrar(cfg["secret_key"], cfg["project_id"], cfg["owner_contact_id"])
    logging.info(
        "Run started: %d domains, dry_run=%s, max_price_eur=%.2f",
        len(domains), cfg["dry_run"], cfg["max_price_eur"],
    )
    statuses = run(registrar, domains, state, cfg)
    save_state(STATE_FILE, state)
    write_csv(CSV_FILE, statuses)
    print_summary(statuses)

    failed = [s for s in statuses if s["action"] in ("error", "purchase_failed")]
    logging.info("Run finished: %d checked, %d errors.", len(statuses), len(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
