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
    assert "not on the approver list" in json.dumps(log[-1][2])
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
