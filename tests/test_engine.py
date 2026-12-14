from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from quotebot.matcher import check
from quotebot.models import Line, Request
from quotebot.normalize import same_party, sku_key
from quotebot.parsers import read_quote
from quotebot.pricing import MarginRules, build_estimate, sell_price, totals
from quotebot.requests import load_request

S = Path(__file__).parent.parent / "samples"
TODAY = date(2026, 12, 13)
CISCO = str(S / "quotes/westcon_cisco_492051647_alothaim.xlsx")
FORTI = str(S / "quotes/exclusive_fortinet_EXN-NM-FNR-031226-405.pdf")
MDE = str(S / "quotes/logicom_mde_HH-20261126-018.html")


# ---------- readers: totals must equal the vendor's own figures ----------
@pytest.mark.parametrize("path,sub,vat,total,lines", [
    (CISCO, "220782.88", "33117.43", "253900.31", 19),
    (FORTI, "1358992.09", "203848.81", "1562840.91", 3),
    (MDE, "86430.00", "12964.50", "99394.50", 1),
])
def test_reader_totals(path, sub, vat, total, lines):
    q = read_quote(path)
    assert q.subtotal == Decimal(sub) and q.vat == Decimal(vat) and q.total == Decimal(total)
    assert len(q.lines) == lines
    assert abs(q.computed_subtotal - q.subtotal) < Decimal("0.01")


def test_fortinet_serial_counts():
    q = read_quote(FORTI)
    assert [len(l.serials) for l in q.lines] == [106, 2, 5]
    assert q.valid_until == date(2026, 12, 10)


def test_cisco_end_customers_and_validity():
    q = read_quote(CISCO)
    ecs = {l.end_customer for l in q.lines}
    assert "KBR AMCDE" in ecs and "NOURNETSA" in ecs
    assert q.valid_until == date(2026, 10, 27)


def test_mde_email_fields():
    q = read_quote(MDE)
    l = q.lines[0]
    assert l.sku == "CFQ7TTC0LGV0:000X" and l.qty == 1000 and l.unit_cost == Decimal("86.43")
    assert q.revision == "02" and any("Education" in c for c in q.conditions)


# ---------- normalization ----------
def test_sku_key():
    assert sku_key("c9200-48p-e=") == sku_key("C9200 48P E") == "C920048PE"


def test_same_party():
    assert same_party("Al-Othaim", "ABDULLAH ALOTHAIM MARKETS")
    assert same_party("Al-Othaim", "AL OTHAIM MARKETS  COMPANY")
    assert not same_party("Al-Othaim", "KBR AMCDE")


# ---------- matching ----------
def test_cisco_flags_other_customers_and_expiry():
    res = check(load_request(str(S / "requests/alothaim_cisco_renewal.yaml")), read_quote(CISCO), TODAY)
    codes = [i.code for i in res.blocking]
    assert codes.count("EXTRA_OTHER_CUSTOMER") == 4 and "EXPIRED" in codes
    assert all(r.status == "MATCH" for r in res.lines if r.req)
    est = build_estimate(res, MarginRules(default_pct=Decimal("0")))
    assert totals(est)["cost"] == Decimal("181413.83")


def test_fortinet_matches_by_model_and_device_count():
    res = check(load_request(str(S / "requests/saadeddin_fortinet_coterm.yaml")), read_quote(FORTI), TODAY)
    assert [r.status for r in res.lines] == ["MATCH"] * 3
    assert {i.code for i in res.blocking} == {"EXPIRED", "CONDITIONS"}


def test_qty_mismatch_and_missing():
    req = Request(rfq_id="T", end_customer="Saadeddin", lines=[
        Line(sku="FortiGate-40F", qty=Decimal(100), line_no=1),
        Line(sku="FortiGate-60F", qty=Decimal(3), line_no=2)])
    res = check(req, read_quote(FORTI), date(2026, 12, 5))
    st = {r.req.sku: r.status for r in res.lines if r.req}
    assert st == {"FortiGate-40F": "QTY_MISMATCH", "FortiGate-60F": "MISSING"}
    assert sum(1 for r in res.lines if r.status == "EXTRA") == 2   # 601E and 101F not requested


def test_mde_description_match_needs_confirmation():
    res = check(load_request(str(S / "requests/misk_mde_p2.yaml")), read_quote(MDE), TODAY)
    assert res.lines[0].status == "MATCH_BY_DESCRIPTION"
    assert {"CONFIRM_ITEM", "END_CUSTOMER", "CONDITIONS"} <= {i.code for i in res.blocking}


# ---------- pricing ----------
def test_markup_vs_margin():
    assert sell_price(Decimal(100), Decimal(20), "markup") == Decimal("120.00")
    assert sell_price(Decimal(100), Decimal(20), "margin") == Decimal("125.00")
    assert sell_price(Decimal("86.43"), Decimal(15), "markup", "up_whole") == Decimal("100")


def test_brand_rule_and_override():
    res = check(load_request(str(S / "requests/saadeddin_fortinet_coterm.yaml")), read_quote(FORTI), TODAY)
    rules = MarginRules(default_pct=Decimal(15), by_brand={"Fortinet": Decimal(8)})
    est = build_estimate(res, rules, overrides={2: Decimal(5)})
    assert [e.pct for e in est] == [Decimal(8), Decimal(5), Decimal(8)]
