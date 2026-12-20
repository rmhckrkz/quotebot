"""Simulates a full RFQ thread in Teams without the SDK."""
import asyncio
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from quotebot.bot.config import Config
from quotebot.bot.handlers import Bot, InFile
from quotebot.bot.store import Rfq, Store

S = Path(__file__).parent.parent / "samples"


class FakeTurn:
    def __init__(self, log, conv="conv-1", user=("u-1", "Aatif"), text="", value=None, reply_to=None, files=()):
        self.log, self.conversation_id, self.conversation_ref = log, conv, {"conversation": {"id": conv}}
        self.user_id, self.user_name = user
        self.text, self.value, self.reply_to_id, self._files = text, value, reply_to, list(files)

    async def files(self):
        return self._files

    async def send_text(self, text):
        self.log.append(("text", text)); return f"a{len(self.log)}"

    async def send_card(self, card):
        json.dumps(card)  # must be serializable
        self.log.append(("card", card)); return f"a{len(self.log)}"

    async def update_card(self, aid, card):
        self.log.append(("update", aid, card))


def inputs(card):
    """Collect default values of all inputs on a card (what Teams would submit untouched)."""
    out = {}
    def walk(x):
        if isinstance(x, dict):
            if x.get("type", "").startswith("Input.") and "id" in x:
                out[x["id"]] = x.get("value")
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(card)
    return out


def actions(card):
    return {a["data"]["qb"]: a["data"] for a in card.get("actions", []) if a["type"] == "Action.Submit"}


def make_bot(tmp_path, approvers=""):
    cfg = Config(database_url=f"sqlite:///{tmp_path}/t.db", files_dir=str(tmp_path / "files"),
                 public_base_url="https://bot.example", approvers=[a for a in approvers.split(",") if a])
    return Bot(cfg, Store(cfg.database_url), today=lambda: date(2026, 12, 13))


def run(c):
    return asyncio.run(c)


def test_full_flow_cisco(tmp_path):
    bot, log = make_bot(tmp_path, approvers="Mohammed Altaieb"), []
    req = InFile("alothaim.yaml", (S / "requests/alothaim_cisco_renewal.yaml").read_bytes())
    run(bot.on_message(FakeTurn(log, text="<at>QuoteBot</at> new RFQ", files=[req])))
    kind, card = log[-1]
    assert kind == "card" and "RFQ-0001" in card["body"][0]["text"]
    a = actions(card)["confirm_request"]

    run(bot.on_message(FakeTurn(log, value={**a, **inputs(card)}, reply_to="a1")))
    assert log[-1][0] == "update"

    quote = InFile("westcon.xlsx", (S / "quotes/westcon_cisco_492051647_alothaim.xlsx").read_bytes())
    run(bot.on_message(FakeTurn(log, files=[quote])))
    kind, check_card = log[-1]
    assert "NEEDS DECISION" in check_card["body"][0]["text"]
    ins = inputs(check_card)
    assert sum(k.startswith("extra_") for k in ins) == 4 and sum(k.startswith("ack_") for k in ins) == 1

    # continue without ticking -> error shown
    cont = actions(check_card)["check_continue"]
    run(bot.on_message(FakeTurn(log, value={**cont, **ins}, reply_to="a3")))
    assert log[-1][0] == "update" and "remaining" in json.dumps(log[-1][2])

    # tick the expiry acknowledgement and include one extra line (Q9 NOURNETSA ISR)
    ins = {k: ("true" if k.startswith("ack_") else v) for k, v in ins.items()}
    ins["extra_9"] = "include"
    run(bot.on_message(FakeTurn(log, value={**cont, **ins}, reply_to="a3")))
    kind, margin_card = log[-1]
    assert kind == "card" and "Margin" in margin_card["body"][0]["text"]
    mi = inputs(margin_card)
    assert mi["pct_all"] == 15.0 and "pct_9" in mi

    # recalc at 10% overall, line 19 at 20%
    rc = actions(margin_card)["margin_recalc"]
    mi.update(pct_all=10, pct_19=20)
    run(bot.on_message(FakeTurn(log, value={**rc, **mi}, reply_to="a6")))
    upd = log[-1][2]
    facts = {f["title"]: f["value"] for b in upd["body"] if b["type"] == "FactSet" for f in b["facts"]}
    cost = Decimal("181413.83") + Decimal("8847.35")
    assert Decimal(facts["Vendor cost"].replace(",", "")) == cost

    # approve by non-approver is refused, then by approver
    ap = actions(margin_card)["margin_approve"]
    run(bot.on_message(FakeTurn(log, value={**ap, **inputs(upd)}, reply_to="a6")))
    assert "not on the procurement or manager list" in json.dumps(log[-1][2])
    run(bot.on_message(FakeTurn(log, user=("u-2", "Mohammed Altaieb"), value={**ap, **inputs(upd)}, reply_to="a6")))
    assert "Approved by Mohammed Altaieb" in json.dumps(log[-1][2])

    with bot.store.session() as s:
        r = s.get(Rfq, 1)
        assert r.status == "DRAFT_CREATED"
        assert r.margin["lines"]["CON-L1NBD-DN2HWPL"] == "20"
        assert r.margin["lines"]["CON-SNT-C92048PE"] == "10"


def test_commands_and_rules(tmp_path):
    bot, log = make_bot(tmp_path), []
    run(bot.on_message(FakeTurn(log, text="margin rules default 12 margin whole")))
    assert "12" in log[-1][1] and "margin" in log[-1][1]
    run(bot.on_message(FakeTurn(log, text="margin rules brand Fortinet 8")))
    assert "Fortinet" in log[-1][1]
    run(bot.on_message(FakeTurn(log, text="pending")))
    assert "No open RFQs" in log[-1][1]


def test_unknown_request_without_ai(tmp_path):
    bot, log = make_bot(tmp_path), []
    run(bot.on_message(FakeTurn(log, files=[InFile("request.pdf", b"%PDF-1.4")])))
    assert "AI reader is not connected" in log[-1][1]


def _to_margin(bot, log, approvers=None):
    req = InFile("r.yaml", (S / "requests/saadeddin_fortinet_coterm.yaml").read_bytes())
    run(bot.on_message(FakeTurn(log, files=[req])))
    c = log[-1][1]
    run(bot.on_message(FakeTurn(log, value={**actions(c)["confirm_request"], **inputs(c)}, reply_to="a1")))
    q = InFile("q.pdf", (S / "quotes/exclusive_fortinet_EXN-NM-FNR-031226-405.pdf").read_bytes())
    run(bot.on_message(FakeTurn(log, files=[q])))
    chk = log[-1][1]
    ins = {k: ("true" if k.startswith("ack_") else v) for k, v in inputs(chk).items()}
    run(bot.on_message(FakeTurn(log, value={**actions(chk)["check_continue"], **ins}, reply_to="a3")))
    return log[-1][1]


def test_procurement_floor(tmp_path):
    bot, log = make_bot(tmp_path), []
    bot.store.set_setting("approvers", ["Manager One"])
    bot.store.set_setting("procurement", ["Aatif"])
    m = _to_margin(bot, log)
    ap = actions(m)["margin_approve"]
    # procurement below the 15% rule on one line -> refused
    low = {**inputs(m), "pct_2": 10}
    run(bot.on_message(FakeTurn(log, value={**ap, **low}, reply_to="m")))
    assert "below the rule" in json.dumps(log[-1][2]) and "Manager One" in json.dumps(log[-1][2])
    # someone outside both lists -> refused
    run(bot.on_message(FakeTurn(log, user=("u-9", "Stranger"), value={**ap, **inputs(m)}, reply_to="m")))
    assert "not on the procurement or manager list" in json.dumps(log[-1][2])
    # procurement at/above rule -> approved
    high = {**inputs(m), "pct_all": 18}
    run(bot.on_message(FakeTurn(log, value={**ap, **high}, reply_to="m")))
    assert "Approved by Aatif" in json.dumps(log[-1][2])


def test_manager_can_go_below_floor(tmp_path):
    bot, log = make_bot(tmp_path), []
    bot.store.set_setting("approvers", ["Manager One"])
    bot.store.set_setting("procurement", ["Aatif"])
    m = _to_margin(bot, log)
    ap = actions(m)["margin_approve"]
    run(bot.on_message(FakeTurn(log, user=("u-m", "Manager One"), value={**ap, **inputs(m), "pct_all": 5}, reply_to="m")))
    assert "Approved by Manager One" in json.dumps(log[-1][2])
    with bot.store.session() as s:
        assert len(s.get(Rfq, 1).margin["below_rule_lines"]) == 3


def test_team_command(tmp_path):
    bot, log = make_bot(tmp_path), []
    bot.store.set_setting("approvers", ["RM"])
    run(bot.on_message(FakeTurn(log, user=("u-x", "Aatif"), text="team procurement add Aatif")))
    assert "Only managers" in log[-1][1]
    run(bot.on_message(FakeTurn(log, user=("u-r", "RM"), text="team procurement add Mahammad Aatif")))
    assert "Mahammad Aatif" in log[-1][1]
    run(bot.on_message(FakeTurn(log, user=("u-r", "RM"), text="team procurement remove mahammad aatif")))
    assert "Mahammad Aatif" not in log[-1][1]


def test_margin_card_40_lines_fits():
    from quotebot.bot.cards import margin_card
    from quotebot.models import Line
    from quotebot.pricing import EstimateLine, MarginRules, totals
    est = [EstimateLine(item=f"CON-SNT-C9200{i:02d}PE", description="x", qty=Decimal(3), unit_cost=Decimal("100"),
                        pct=Decimal(15), rate=Decimal("115"), source=Line(line_no=i)) for i in range(1, 41)]
    card = margin_card(1, 1, "RFQ-0001", est, totals(est), MarginRules(), Decimal(15),
                       floors={i: Decimal(15) for i in range(1, 41)})
    ids = [x for x in json.dumps(card).split('"id": "')[1:]]
    assert sum(1 for x in ids if x.startswith("pct_")) == 41      # 40 lines + overall
    assert len(json.dumps(card)) < 28000                        # Teams card size limit


def test_crm_account_choice(tmp_path):
    bot, log = make_bot(tmp_path), []
    bot.cfg.zoho_client_id = bot.cfg.zoho_client_secret = bot.cfg.zoho_refresh_token = bot.cfg.zoho_org_id = "x"
    bot.cfg.zoho_crm = True

    class FakeZoho:
        async def search_accounts(self, name):
            return [{"id": "A1", "Account_Name": "Ashraq Development Company", "Billing_City": "Al Khobar"},
                    {"id": "A2", "Account_Name": "Ashraq Development Company - Riyadh"}]
    bot.zoho = FakeZoho()
    req = InFile("alothaim.yaml", (S / "requests/alothaim_cisco_renewal.yaml").read_bytes())
    run(bot.on_message(FakeTurn(log, text="new RFQ", files=[req])))
    card = log[-1][1]
    vals = {**actions(card)["confirm_request"], **inputs(card), "customer": "Ashraq"}
    run(bot.on_message(FakeTurn(log, value=vals, reply_to="a1")))
    kind, choice = log[-1]
    assert kind == "card" and "Which CRM account" in choice["body"][0]["text"]
    picks = [a["data"] for a in choice["actions"]]
    assert picks[0]["acc"] == "A1" and len(picks) == 2
    with bot.store.session() as s:
        assert s.get(Rfq, 1).status == "REQUEST_REVIEW"
    run(bot.on_message(FakeTurn(log, user=("u-2", "Raiymbek"), value=picks[1], reply_to="a3")))
    with bot.store.session() as s:
        r = s.get(Rfq, 1)
        assert r.status == "AWAITING_QUOTE" and r.customer == "Ashraq Development Company - Riyadh"
        assert r.margin["zoho_progress"] == {"account_id": "A2", "account_name": "Ashraq Development Company - Riyadh"}
    assert any(x[0] == "update" and "Client set to" in json.dumps(x[2]) for x in log)


def test_team_name_with_nbsp_matches(tmp_path):
    bot = make_bot(tmp_path)
    bot.store.set_setting("procurement", ["Mahammad\u00a0Aatif  Tegginmani\u200b"])
    t = FakeTurn([], user=("aad-2", "Mahammad Aatif Tegginmani"))
    assert bot.is_procurement(t)


def test_missing_books_customer_asks_then_creates(tmp_path):
    from quotebot.zoho import NeedsBooksCustomer
    bot, log = make_bot(tmp_path, approvers="Mohammed Altaieb"), []
    bot.cfg.zoho_client_id = bot.cfg.zoho_client_secret = bot.cfg.zoho_refresh_token = bot.cfg.zoho_org_id = "x"
    bot.cfg.zoho_crm = True
    calls = []

    class FakeZoho:
        async def search_accounts(self, name):
            return [{"id": "A9", "Account_Name": "Testing"}]

        async def create_all(self, code, req, quote, est, progress):
            calls.append(dict(progress))
            if not progress.get("books_customer_id"):
                e = NeedsBooksCustomer("A9", "Testing"); e.progress = {**progress, "products": {"x": "P1"}}
                raise e
            return {**progress, "estimate_id": "e1", "estimate_number": "EST-1", "estimate_url": "u1",
                    "quote_id": "q1", "quote_url": "u2"}

        async def import_books_customer(self, account_id):
            return "BC-77"
    bot.zoho = FakeZoho()

    req = InFile("r.yaml", (S / "requests/saadeddin_fortinet_coterm.yaml").read_bytes())
    run(bot.on_message(FakeTurn(log, text="new RFQ", files=[req])))
    card = log[-1][1]
    run(bot.on_message(FakeTurn(log, value={**actions(card)["confirm_request"], **inputs(card), "customer": "Testing"},
                                reply_to="a1")))
    q = InFile("q.pdf", (S / "quotes/exclusive_fortinet_EXN-NM-FNR-031226-405.pdf").read_bytes())
    run(bot.on_message(FakeTurn(log, files=[q])))
    kind, chk = log[-1]
    if "Margin" not in chk["body"][0]["text"]:
        ins = {k: ("true" if k.startswith("ack_") else v) for k, v in inputs(chk).items()}
        run(bot.on_message(FakeTurn(log, value={**actions(chk)["check_continue"], **ins}, reply_to="a4")))
    margin_card = log[-1][1]
    ap = actions(margin_card)["margin_approve"]
    mgr = ("u-2", "Mohammed Altaieb")
    run(bot.on_message(FakeTurn(log, user=mgr, value={**ap, **inputs(margin_card)}, reply_to="m1")))
    kind, miss = log[-1]
    assert kind == "card" and "Customer missing" in miss["body"][0]["text"]
    cc = actions(miss)["create_customer"]
    run(bot.on_message(FakeTurn(log, user=mgr, value=cc, reply_to="c1")))
    assert calls[-1]["books_customer_id"] == "BC-77" and calls[-1]["products"] == {"x": "P1"}
    with bot.store.session() as s:
        r = s.get(Rfq, 1)
        assert r.status == "DRAFT_CREATED" and r.zoho_estimate_number == "EST-1"
