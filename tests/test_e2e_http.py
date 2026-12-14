"""End-to-end over HTTP: a fake Teams/connector service talks to the real bot web app (Agents SDK)."""
import asyncio
import json
import socket
from pathlib import Path

from aiohttp import ClientSession, web

from quotebot.bot.app import create_app
from quotebot.bot.config import Config

S = Path(__file__).parent.parent / "samples"


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


async def scenario(tmp_path):
    sent, n = [], {"i": 0}
    files = {"req.yaml": (S / "requests/saadeddin_fortinet_coterm.yaml").read_bytes(),
             "quote.pdf": (S / "quotes/exclusive_fortinet_EXN-NM-FNR-031226-405.pdf").read_bytes()}

    async def post_activity(req):
        n["i"] += 1
        body = await req.json()
        sent.append(("POST", req.path, body))
        return web.json_response({"id": f"act-{n['i']}"})

    async def put_activity(req):
        sent.append(("PUT", req.path, await req.json()))
        return web.json_response({"id": req.match_info["aid"]})

    async def download(req):
        return web.Response(body=files[req.match_info["name"]])

    conn = web.Application()
    conn.router.add_post("/v3/conversations/{cid}/activities", post_activity)
    conn.router.add_post("/v3/conversations/{cid}/activities/{rid}", post_activity)
    conn.router.add_put("/v3/conversations/{cid}/activities/{aid}", put_activity)
    conn.router.add_get("/download/{name}", download)
    cport, bport = free_port(), free_port()
    crun = web.AppRunner(conn); await crun.setup(); await web.TCPSite(crun, "127.0.0.1", cport).start()

    env = {"CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID": "test-app",
           "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__TENANTID": "test-tenant",
           "CONNECTIONS__SERVICE_CONNECTION__SETTINGS__ANONYMOUS_ALLOWED": "true"}
    cfg = Config(database_url=f"sqlite:///{tmp_path}/e2e.db", files_dir=str(tmp_path / "f"),
                 public_base_url=f"http://127.0.0.1:{bport}")
    bapp = create_app(cfg, env=env)
    brun = web.AppRunner(bapp); await brun.setup(); await web.TCPSite(brun, "127.0.0.1", bport).start()
    svc = f"http://127.0.0.1:{cport}/"

    def activity(**kw):
        a = {"type": "message", "id": f"in-{len(sent)}", "channelId": "msteams", "serviceUrl": svc,
             "conversation": {"id": "19:procurement@thread.tacv2;messageid=111", "conversationType": "channel"},
             "from": {"id": "29:aatif", "name": "Aatif", "aadObjectId": "aad-aatif"},
             "recipient": {"id": "28:test-app", "name": "QuoteBot"}}
        a.update(kw)
        return a

    def file_att(name):
        return {"contentType": "application/vnd.microsoft.teams.file.download.info", "name": name,
                "content": {"downloadUrl": f"{svc}download/{name}", "fileType": name.split(".")[-1]}}

    async with ClientSession() as http:
        async def say(expect=1, **kw):
            before = len(sent)
            r = await http.post(f"http://127.0.0.1:{bport}/api/messages", json=activity(**kw))
            assert r.status in (200, 201, 202), await r.text()
            for _ in range(100):                      # replies arrive from the background task
                if len(sent) >= before + expect:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.1)

        await say(text="<at>QuoteBot</at> new RFQ", attachments=[file_att("req.yaml")])
        card = sent[-1][2]["attachments"][0]["content"]
        assert "RFQ-0001" in card["body"][0]["text"]
        data = next(a["data"] for a in card["actions"] if a["data"]["qb"] == "confirm_request")
        await say(value={**data, "customer": "Saadeddin", "end_customer": "Saadeddin"}, replyToId="act-1")
        assert sent[-1][0] == "PUT"

        await say(text="", attachments=[file_att("quote.pdf")])
        check = sent[-1][2]["attachments"][0]["content"]
        assert "NEEDS DECISION" in check["body"][0]["text"]
        report_url = next(a["url"] for a in check["actions"] if a["type"] == "Action.OpenUrl")
        r = await http.get(report_url)
        assert r.status == 200 and (await r.read())[:2] == b"PK"      # xlsx is a zip

        await say(text="status")
        assert "AWAITING" in json.dumps(sent[-1][2]) or "QUOTE_CHECK" in json.dumps(sent[-1][2])
        h = await (await http.get(f"http://127.0.0.1:{bport}/health")).json()
        assert h["ok"] is True

    await brun.cleanup(); await crun.cleanup()
    return sent


def test_e2e(tmp_path):
    sent = asyncio.run(scenario(tmp_path))
    assert len(sent) >= 4
