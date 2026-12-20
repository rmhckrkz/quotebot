"""Zoho client against a fake Zoho API, and the AI reader's result mapping (no real API calls)."""
import asyncio
import socket
from decimal import Decimal
from pathlib import Path

from aiohttp import web

from quotebot.ai_extract import Extractor
from quotebot.bot.config import Config
from quotebot.matcher import check
from quotebot.parsers import read_quote
from quotebot.pricing import MarginRules, build_estimate
from quotebot.requests import load_request
from quotebot.zoho import ZohoClient

S = Path(__file__).parent.parent / "samples"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def test_zoho_create_estimate():
    got = {}

    async def token(req):
        assert req.query["grant_type"] == "refresh_token"
        return web.json_response({"access_token": "tok", "expires_in": 3600})

    async def contacts(req):
        assert req.headers["Authorization"] == "Zoho-oauthtoken tok" and req.query["organization_id"] == "org1"
        return web.json_response({"code": 0, "contacts": [{"contact_id": "c1", "contact_name": "Saadeddin"}]})

    async def items(req):
        return web.json_response({"code": 0, "items": []})

    async def estimates(req):
        got["body"] = await req.json()
        return web.json_response({"code": 0, "estimate": {"estimate_id": "e1", "estimate_number": "EST-000248"}})

    async def run():
        app = web.Application()
        app.router.add_post("/oauth/v2/token", token)
        app.router.add_get("/books/v3/contacts", contacts)
        app.router.add_get("/books/v3/items", items)
        app.router.add_post("/books/v3/estimates", estimates)
        port = free_port()
        r = web.AppRunner(app); await r.setup(); await web.TCPSite(r, "127.0.0.1", port).start()
        cfg = Config(zoho_client_id="id", zoho_client_secret="s", zoho_refresh_token="rt", zoho_org_id="org1",
                     zoho_tax_id="tax15")
        z = ZohoClient(cfg)
        z.api, z.accounts = f"http://127.0.0.1:{port}/books/v3", f"http://127.0.0.1:{port}"
        req = load_request(str(S / "requests/saadeddin_fortinet_coterm.yaml"))
        q = read_quote(str(S / "quotes/exclusive_fortinet_EXN-NM-FNR-031226-405.pdf"))
        est = build_estimate(check(req, q), MarginRules(default_pct=Decimal(10)))
        out = await z.create_estimate(req, q, est)
        await r.cleanup()
        return out

    est_id, est_no, url = asyncio.run(run())
    assert est_no == "EST-000248"
    b = got["body"]
    assert b["customer_id"] == "c1" and len(b["line_items"]) == 3
    assert b["line_items"][0]["name"] == "COTERM-8169340-1" and b["line_items"][0]["tax_id"] == "tax15"
    assert b["line_items"][0]["rate"] == 329430.17


def test_ai_quote_mapping(monkeypatch):
    fake = {"vendor": "Ingram Micro", "ref": "Q-77", "valid_until": "2026-12-31", "currency": "sar",
            "subtotal": 1000, "lines": [{"sku": "SFP-10G-SR", "description": "10G SR optic", "qty": 4,
                                         "unit_price": 250, "end_customer": "Lana Logistics"}],
            "conditions": ["50% advance"]}
    ex = Extractor("sk-test", "m")

    async def fake_call(*a, **k):
        return fake
    monkeypatch.setattr(ex, "_call", fake_call)
    q = asyncio.run(ex.extract_quote(str(S / "requests/misk_mde_p2.yaml")))
    assert q.currency == "SAR" and q.lines[0].unit_cost == Decimal("250") and q.lines[0].qty == 4
    assert q.computed_subtotal == q.subtotal and q.conditions == ["50% advance"]


def test_ai_call_uses_auto_tool_choice_and_retries(tmp_path):
    import asyncio
    from types import SimpleNamespace as NS
    from quotebot.ai_extract import Extractor, REQUEST_TOOL
    f = tmp_path / "req.txt"; f.write_text("2x FortiGate-40F renewal for Saadeddin")
    ex = Extractor("sk-test", "claude-sonnet-5-5")
    calls = []

    class Text(NS):
        def model_dump(self): return {"type": "text", "text": self.text}

    async def create(**kw):
        calls.append(kw)
        if len(calls) == 1:
            return NS(content=[Text(type="text", text="Here is what I found")])
        return NS(content=[NS(type="tool_use", name=REQUEST_TOOL["name"], input={"customer": "Saadeddin", "lines": []})])
    ex.client = NS(messages=NS(create=create))
    d = asyncio.run(ex._call(str(f), REQUEST_TOOL, "Extract."))
    assert d["customer"] == "Saadeddin"
    assert all(c["tool_choice"] == {"type": "auto"} for c in calls) and len(calls) == 2
    assert Extractor("k", "claude-haiku-5-5")._tool_choice(REQUEST_TOOL)["type"] == "tool"


def test_sniff_ext_and_image_block(tmp_path):
    from quotebot.bot.handlers import sniff_ext
    from quotebot.ai_extract import _content_blocks
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 50
    assert sniff_ext(png) == ".png"
    assert sniff_ext(b"%PDF-1.7 ...") == ".pdf"
    assert sniff_ext(b"\xff\xd8\xff\xe0") == ".jpg"
    assert sniff_ext(b"From: a@b.c\nSubject: PR\n\nhi") == ".eml"
    assert sniff_ext(b"need 2 laptops") == ".txt"
    f = tmp_path / "file0.png"; f.write_bytes(png)
    blocks = _content_blocks(str(f))
    assert blocks[0]["type"] == "image" and blocks[0]["source"]["media_type"] == "image/png"


def test_zoho_crm_flow_deal_products_estimate_quote():
    got = {"products": [], "fail_quote": True}

    async def token(req):
        return web.json_response({"access_token": "tok", "expires_in": 3600})

    async def accounts(req):
        return web.json_response({"data": [{"id": "A1", "Account_Name": "Saadeddin"}]})

    async def deals(req):
        got["deal"] = (await req.json())["data"][0]
        return web.json_response({"data": [{"status": "success", "details": {"id": "D1"}}]})

    async def psearch(req):
        if "COTERM-8169340-1" in req.query["criteria"]:
            return web.json_response({"data": [{"id": "P-existing"}]})
        return web.Response(status=204)

    async def pcreate(req):
        row = (await req.json())["data"][0]
        if not got.get("dup_done"):
            got["dup_done"] = True
            return web.json_response({"data": [{"code": "DUPLICATE_DATA", "status": "error", "message": "duplicate data",
                                                "details": {"api_name": "Product_Name",
                                                            "duplicate_record": {"id": "P-dup"}}}]}, status=400)
        got["products"].append(row)
        return web.json_response({"data": [{"status": "success", "details": {"id": f"P{len(got['products'])}"}}]})

    async def contacts(req):
        if req.query.get("zcrm_account_id") == "A1":
            return web.json_response({"code": 0, "contacts": [{"contact_id": "c1", "contact_name": "SAADEDDIN",
                                                               "zcrm_account_id": "A1"}]})
        return web.json_response({"code": 0, "contacts": [{"contact_id": f"x{i}", "contact_name": f"Other {i}"}
                                                          for i in range(200)]})

    async def items(req):
        return web.json_response({"code": 0, "items": []})

    async def estimates(req):
        got["est"] = await req.json()
        got["est_calls"] = got.get("est_calls", 0) + 1
        return web.json_response({"code": 0, "estimate": {"estimate_id": "e1", "estimate_number": "QT-000248"}})

    async def quotes(req):
        if got["fail_quote"]:
            got["fail_quote"] = False
            return web.json_response({"data": [{"status": "error", "code": "INVALID_DATA", "message": "boom"}]}, status=400)
        got["quote"] = (await req.json())["data"][0]
        return web.json_response({"data": [{"status": "success", "details": {"id": "Q1"}}]})

    async def run():
        app = web.Application()
        app.router.add_post("/oauth/v2/token", token)
        app.router.add_get("/crm/v8/Accounts/search", accounts)
        app.router.add_post("/crm/v8/Deals", deals)
        app.router.add_get("/crm/v8/Products/search", psearch)
        app.router.add_post("/crm/v8/Products", pcreate)
        app.router.add_post("/crm/v8/Quotes", quotes)
        app.router.add_post("/crm/v2/Quotes", quotes)
        app.router.add_get("/books/v3/contacts", contacts)
        app.router.add_get("/books/v3/items", items)
        app.router.add_post("/books/v3/estimates", estimates)
        port = free_port()
        r = web.AppRunner(app); await r.setup(); await web.TCPSite(r, "127.0.0.1", port).start()
        cfg = Config(zoho_client_id="id", zoho_client_secret="s", zoho_refresh_token="rt", zoho_org_id="org1",
                     zoho_tax_id="tax15", zoho_crm=True, zoho_crm_tax="VAT")
        z = ZohoClient(cfg)
        base = f"http://127.0.0.1:{port}"
        z.api, z.accounts, z.crm, z.crm_v2 = f"{base}/books/v3", base, f"{base}/crm/v8", f"{base}/crm/v2"
        req = load_request(str(S / "requests/saadeddin_fortinet_coterm.yaml"))
        q = read_quote(str(S / "quotes/exclusive_fortinet_EXN-NM-FNR-031226-405.pdf"))
        est = build_estimate(check(req, q), MarginRules(default_pct=Decimal(10)))
        out = await z.create_all("RFQ-0009", req, q, est)
        await r.cleanup()
        return out, est

    p, est = asyncio.run(run())
    assert "deal_id" not in p and "deal" not in got        # no Deal unless ZOHO_CRM_DEAL=1
    assert p["estimate_number"] == "QT-000248" and p["quote_id"] == "Q1"
    assert "zcrm_potential_id" not in got["est"] and got["est"]["customer_id"] == "c1"
    assert p["products"][est[0].item] == "P-existing" and len(got["products"]) == len(est) - 2
    assert p["products"][est[1].item] == "P-dup"
    # v8 failed once, v2 fallback carried Product_Details with the same prices and VAT
    pd = got["quote"]["Product_Details"]
    assert pd[0]["list_price"] == float(est[0].rate) and pd[0]["line_tax"] == [{"name": "VAT", "percentage": 15}]
    assert "Deal_Name" not in got["quote"] and got["quote"]["Account_Name"] == {"id": "A1"} and got["est_calls"] == 1


def test_zoho_wrong_org_id_is_corrected():
    async def token(req):
        return web.json_response({"access_token": "tok", "expires_in": 3600})

    async def contacts(req):
        if req.query["organization_id"] != "org2":
            return web.json_response({"code": 6041, "message": "Invalid value passed for organization_id"})
        return web.json_response({"code": 0, "contacts": [{"contact_id": "c1", "contact_name": "Saadeddin"}]})

    async def orgs(req):
        return web.json_response({"code": 0, "organizations": [{"organization_id": "org2", "name": "SAT"}]})

    async def run():
        app = web.Application()
        app.router.add_post("/oauth/v2/token", token)
        app.router.add_get("/books/v3/contacts", contacts)
        app.router.add_get("/books/v3/organizations", orgs)
        port = free_port()
        r = web.AppRunner(app); await r.setup(); await web.TCPSite(r, "127.0.0.1", port).start()
        cfg = Config(zoho_client_id="id", zoho_client_secret="s", zoho_refresh_token="rt", zoho_org_id="wrong")
        z = ZohoClient(cfg)
        z.api, z.accounts = f"http://127.0.0.1:{port}/books/v3", f"http://127.0.0.1:{port}"
        import aiohttp
        async with aiohttp.ClientSession() as http:
            c = await z.find_customer(http, "Saadeddin")
        await r.cleanup()
        return c, cfg.zoho_org_id

    c, org = asyncio.run(run())
    assert c["contact_id"] == "c1" and org == "org2"



def test_books_customer_missing_is_not_guessed():
    from quotebot.zoho import NeedsBooksCustomer

    async def token(req):
        return web.json_response({"access_token": "tok", "expires_in": 3600})

    async def contacts(req):        # no customer linked to A9; a look-alike name exists
        return web.json_response({"code": 0, "contacts": [] if req.query.get("zcrm_account_id") else
                                  [{"contact_id": "x", "contact_name": "GCC Electrical Testing Laboratory"}]})

    async def run():
        app = web.Application()
        app.router.add_post("/oauth/v2/token", token)
        app.router.add_get("/books/v3/contacts", contacts)
        port = free_port()
        r = web.AppRunner(app); await r.setup(); await web.TCPSite(r, "127.0.0.1", port).start()
        z = ZohoClient(Config(zoho_client_id="i", zoho_client_secret="s", zoho_refresh_token="r", zoho_org_id="o"))
        z.api, z.accounts = f"http://127.0.0.1:{port}/books/v3", f"http://127.0.0.1:{port}"
        import aiohttp
        try:
            async with aiohttp.ClientSession() as http:
                await z.find_books_customer(http, "Testing", "A9")
        except NeedsBooksCustomer as e:
            return e
        finally:
            await r.cleanup()

    e = asyncio.run(run())
    assert e is not None and e.account_id == "A9"
