import csv
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import check_domain  # noqa: E402

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
CFG = {
    "dry_run": False,
    "auto_renew": True,
    "max_price_eur": 50.0,
    "retry_failed_hours": 24.0,
}


def entry(domain, available, units=13, nanos=470000000, create=True):
    offers = {}
    if create:
        offers["create"] = {
            "action": "create",
            "price": {"currency_code": "EUR", "units": units, "nanos": nanos},
        }
    return {"domain": domain, "available": available, "tld": {"offers": offers}}


class FakeRegistrar:
    def __init__(self, results, buy_error=None):
        self.results = results
        self.buy_error = buy_error
        self.searches = []
        self.bought = []

    def search(self, domains):
        self.searches.append(list(domains))
        return {d: self.results[d] for d in domains if d in self.results}

    def buy(self, domain, auto_renew):
        if self.buy_error:
            raise self.buy_error
        self.bought.append(domain)
        return {"task_id": f"task-{domain}", "domains": [domain]}


def empty_state():
    return {"ordered": {}, "failed": {}}


def test_load_domains_skips_blank_comment_and_duplicate_lines(tmp_path):
    path = tmp_path / "domains.txt"
    path.write_text("foo.de\n\n  Bar.de  \n#baz.de\n # qux.de\nfoo.de\n", encoding="utf-8")
    assert check_domain.load_domains(path) == ["foo.de", "bar.de"]


def test_load_domains_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        check_domain.load_domains(tmp_path / "missing.txt")


def test_offer_price_eur():
    assert check_domain.offer_price_eur(entry("a.de", True)) == pytest.approx(13.47)
    assert check_domain.offer_price_eur(entry("a.de", True, create=False)) is None


def test_buys_free_domain_and_remembers_order():
    reg = FakeRegistrar({"free.de": entry("free.de", True), "taken.de": entry("taken.de", False)})
    state = empty_state()
    rows = check_domain.run(reg, ["free.de", "taken.de"], state, CFG, NOW)
    assert reg.bought == ["free.de"]
    assert [r["action"] for r in rows] == ["ordered", "skipped"]
    assert state["ordered"]["free.de"]["task_id"] == "task-free.de"


def test_never_orders_twice():
    reg = FakeRegistrar({"free.de": entry("free.de", True)})
    state = empty_state()
    check_domain.run(reg, ["free.de"], state, CFG, NOW)
    rows = check_domain.run(reg, ["free.de"], state, CFG, NOW + timedelta(hours=1))
    assert reg.bought == ["free.de"]
    assert rows[0]["action"] == "already_ordered"


def test_dry_run_does_not_buy():
    reg = FakeRegistrar({"free.de": entry("free.de", True)})
    state = empty_state()
    rows = check_domain.run(reg, ["free.de"], state, {**CFG, "dry_run": True}, NOW)
    assert reg.bought == []
    assert rows[0]["action"] == "would_buy"
    assert state["ordered"] == {}


def test_price_cap_blocks_premium_domain():
    reg = FakeRegistrar({"k.com": entry("k.com", True, units=25000, nanos=0)})
    rows = check_domain.run(reg, ["k.com"], empty_state(), CFG, NOW)
    assert reg.bought == []
    assert rows[0]["action"] == "over_price_cap"


def test_missing_from_response_is_error_not_purchase():
    reg = FakeRegistrar({})
    rows = check_domain.run(reg, ["ghost.de"], empty_state(), CFG, NOW)
    assert reg.bought == []
    assert rows[0]["action"] == "error"


def test_no_create_offer_is_skipped():
    reg = FakeRegistrar({"x.de": entry("x.de", True, create=False)})
    rows = check_domain.run(reg, ["x.de"], empty_state(), CFG, NOW)
    assert reg.bought == []
    assert rows[0]["action"] == "skipped"


def test_failed_order_waits_before_retry():
    err = check_domain.ScalewayApiError(400, "owner contact must provide an IT PIN", "during purchase")
    reg = FakeRegistrar({"thats.it": entry("thats.it", True, units=7)}, buy_error=err)
    state = empty_state()
    rows = check_domain.run(reg, ["thats.it"], state, CFG, NOW)
    assert rows[0]["action"] == "purchase_failed"
    assert "thats.it" in state["failed"]

    rows = check_domain.run(reg, ["thats.it"], state, CFG, NOW + timedelta(hours=1))
    assert rows[0]["action"] == "retry_later"

    reg.buy_error = None
    rows = check_domain.run(reg, ["thats.it"], state, CFG, NOW + timedelta(hours=25))
    assert rows[0]["action"] == "ordered"
    assert "thats.it" not in state["failed"]


def test_search_is_batched_by_ten():
    domains = [f"d{i}.de" for i in range(23)]
    reg = FakeRegistrar({d: entry(d, False) for d in domains})
    check_domain.run(reg, domains, empty_state(), CFG, NOW)
    assert [len(b) for b in reg.searches] == [10, 10, 3]


def test_idn_matches_punycode_response():
    reg = FakeRegistrar({"xn--bcher-kva.de": entry("xn--bcher-kva.de", False)})
    reg.search = lambda domains: {"xn--bcher-kva.de": entry("xn--bcher-kva.de", False)}
    rows = check_domain.run(reg, ["bücher.de"], empty_state(), CFG, NOW)
    assert rows[0]["action"] == "skipped"


def test_state_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    assert check_domain.load_state(path) == empty_state()
    state = {"ordered": {"a.de": {"task_id": "t"}}, "failed": {}}
    check_domain.save_state(path, state)
    assert check_domain.load_state(path) == state


def test_write_csv_roundtrip(tmp_path):
    csv_path = tmp_path / "out.csv"
    rows = [
        check_domain.status_row("foo.de", True, "ordered", "task t", 13.47),
        check_domain.status_row("bar.de", False, "skipped", "already registered"),
    ]
    check_domain.write_csv(csv_path, rows)
    with csv_path.open(encoding="utf-8") as f:
        read = list(csv.DictReader(f))
    assert [r["domain"] for r in read] == ["foo.de", "bar.de"]
    assert read[0]["price_eur"] == "13.47"
    assert read[1]["available"] == "False"


def test_env_bool(monkeypatch):
    monkeypatch.setenv("X_FLAG", "false")
    assert check_domain.env_bool("X_FLAG", True) is False
    monkeypatch.setenv("X_FLAG", "")
    assert check_domain.env_bool("X_FLAG", True) is True
    monkeypatch.delenv("X_FLAG")
    assert check_domain.env_bool("X_FLAG", False) is False
