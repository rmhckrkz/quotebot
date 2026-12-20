"""Web server: Teams messages in (/api/messages), report downloads out (/files/...).

Run locally:  python -m quotebot.bot.app      (port 3978)
Bot identity comes from CONNECTIONS__SERVICE_CONNECTION__SETTINGS__{CLIENTID,CLIENTSECRET,TENANTID}.
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
from os import environ

import aiohttp
from aiohttp import web
from microsoft_agents.activity import Activity, ActivityTypes, Attachment, load_configuration_from_env
from microsoft_agents.authentication.msal import MsalConnectionManager
from microsoft_agents.hosting.aiohttp import CloudAdapter, jwt_authorization_middleware, start_agent_process
from microsoft_agents.hosting.core import (AgentApplication, MemoryStorage, MessageFactory, TurnContext,
                                           TurnState)
try:  # moved to a private module in microsoft-agents 1.11
    from microsoft_agents.hosting.core.app.m365_attachment_downloader import M365AttachmentDownloader
except ImportError:
    from microsoft_agents.hosting.core.app._input.m365_attachment_downloader import M365AttachmentDownloader
from sqlalchemy import select

from .. import VERSION
from .config import Config
from .handlers import Bot, InFile
from .store import Store, StoredFile

log = logging.getLogger("quotebot")
STARTED = __import__("datetime").datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
CARD = "application/vnd.microsoft.card.adaptive"
DOWNLOAD_INFO = "application/vnd.microsoft.teams.file.download.info"
SKIP_ATTACHMENT_TYPES = ("text/html", CARD)


class TeamsTurn:
    """Wraps one Teams activity for the workflow in handlers.py."""

    def __init__(self, ctx: TurnContext, downloader: M365AttachmentDownloader,
                 anon_downloader: M365AttachmentDownloader | None = None):
        a = ctx.activity
        self.ctx, self.downloader = ctx, downloader
        ident = getattr(ctx, "identity", None)
        self.dev_mode = bool(ident is not None and ident.allow_anonymous)
        if anon_downloader and self.dev_mode:
            self.downloader = anon_downloader     # local testing only
        self.conversation_id = a.conversation.id
        self.conversation_ref = a.get_conversation_reference().model_dump(mode="json", by_alias=True, exclude_none=True)
        frm = a.from_property
        self.user_id = (getattr(frm, "aad_object_id", None) or frm.id) if frm else ""
        self.user_name = (frm.name if frm else "") or "unknown"
        self.text = a.text or ""
        self.value = a.value if isinstance(a.value, dict) else None
        self.reply_to_id = a.reply_to_id

    async def files(self) -> list[InFile]:
        atts = [x for x in (self.ctx.activity.attachments or [])
                if not (x.content_type or "").startswith(SKIP_ATTACHMENT_TYPES)]
        if not atts:
            return []
        out: list[InFile] = []
        # Files sent to the bot in Teams come with a pre-authenticated, short-lived download URL.
        direct = [x for x in atts if x.content_type == DOWNLOAD_INFO and isinstance(x.content, dict)]
        if direct:
            async with aiohttp.ClientSession() as http:
                for x in direct:
                    url = x.content.get("downloadUrl", "")
                    if not (url.startswith("https://") or (self.dev_mode and url.startswith("http://"))):
                        continue
                    try:
                        async with http.get(url) as r:
                            if r.status == 200:
                                out.append(InFile(x.name or "file", await r.read()))
                    except aiohttp.ClientError as e:
                        log.warning("download failed: %s", e)
        if len(direct) < len(atts):
            try:
                got = await self.downloader.download_files(self.ctx)
            except Exception as e:  # noqa: BLE001
                log.warning("attachment download failed: %s", e)
                got = []
            out += [InFile(f.filename or f"file{i}", f.content) for i, f in enumerate(got)
                    if f.content and f.content_type != DOWNLOAD_INFO and not f.content.startswith(b'{"downloadUrl"')]
        if atts and not out:
            await self.send_text("I could not open the attached file. Files posted in a channel need the "
                                 "SharePoint permission (IT setup step). Meanwhile, send the file to me in a "
                                 "personal chat, or check that it is not a link-only attachment.")
        return out

    async def send_text(self, text: str) -> str:
        r = await self.ctx.send_activity(MessageFactory.text(text))
        return getattr(r, "id", "") or ""

    async def send_card(self, card: dict) -> str:
        act = Activity(type=ActivityTypes.message, attachments=[Attachment(content_type=CARD, content=card)])
        r = await self.ctx.send_activity(act)
        return getattr(r, "id", "") or ""

    async def update_card(self, activity_id: str, card: dict) -> None:
        if not activity_id:
            await self.send_card(card)
            return
        act = Activity(type=ActivityTypes.message, id=activity_id,
                       attachments=[Attachment(content_type=CARD, content=card)])
        await self.ctx.update_activity(act)


def build_bot(cfg: Config) -> Bot:
    store = Store(cfg.database_url)
    extractor = zoho = None
    if cfg.ai_enabled:
        from ..ai_extract import Extractor
        extractor = Extractor(cfg.anthropic_api_key, cfg.anthropic_model)
    if cfg.zoho_enabled:
        from ..zoho import ZohoClient
        zoho = ZohoClient(cfg)
    return Bot(cfg, store, extractor, zoho)


def create_app(cfg: Config | None = None, env=None) -> web.Application:
    cfg = cfg or Config()
    sdk_config = load_configuration_from_env(env if env is not None else environ)
    connections = MsalConnectionManager(**sdk_config)
    adapter = CloudAdapter(connection_manager=connections)
    agent = AgentApplication[TurnState](storage=MemoryStorage(), connection_manager=connections, **sdk_config)
    downloader = M365AttachmentDownloader(connections)
    anon_downloader = M365AttachmentDownloader(connections, use_anonymous=True)
    bot = build_bot(cfg)

    tasks: set[asyncio.Task] = set()

    async def run_turn(c: TurnContext):
        try:
            await bot.on_message(TeamsTurn(c, downloader, anon_downloader))
        except Exception:  # noqa: BLE001
            log.exception("background turn failed")
            await c.send_activity("Something went wrong while processing this. The error was logged.")

    @agent.activity(ActivityTypes.message)
    async def on_message(ctx: TurnContext, state: TurnState):
        # Teams expects an answer within ~15 s; reading quotes and calling Zoho can take longer,
        # so the work continues in the background on the same conversation.
        if ctx.identity is None:
            return await run_turn(ctx)
        task = asyncio.create_task(adapter.continue_conversation_with_claims(
            claims_identity=ctx.identity, continuation_activity=ctx.activity, callback=run_turn))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    @agent.error
    async def on_error(ctx: TurnContext, error: Exception):
        log.exception("turn failed", exc_info=error)
        await ctx.send_activity("Something went wrong on my side. The error was logged.")

    async def messages(req: web.Request) -> web.Response:
        return await start_agent_process(req, agent, adapter)

    async def files(req: web.Request) -> web.StreamResponse:
        with bot.store.session() as s:
            sf = s.scalar(select(StoredFile).where(StoredFile.token == req.match_info["token"]))
        if not sf or sf.content is None:
            raise web.HTTPNotFound()
        ctype = mimetypes.guess_type(sf.filename)[0] or "application/octet-stream"
        return web.Response(body=sf.content, headers={"Content-Type": ctype,
                                                      "Content-Disposition": f'attachment; filename="{sf.filename}"'})

    async def health(_req):
        return web.json_response({"ok": True, "ai": cfg.ai_enabled, "zoho": cfg.zoho_enabled,
                                  "crm": cfg.crm_enabled, "version": VERSION, "started": STARTED})

    # JWT check only on /api/messages; file links rely on unguessable tokens.
    @web.middleware
    async def auth_only_messages(request, handler):
        if request.path == "/api/messages":
            return await jwt_authorization_middleware(request, handler)
        return await handler(request)

    app = web.Application(middlewares=[auth_only_messages], client_max_size=50 * 1024 * 1024)
    app.router.add_post("/api/messages", messages)
    app.router.add_get("/files/{token}/{name}", files)
    app.router.add_get("/health", health)
    app["agent_configuration"] = sdk_config
    app["bot"] = bot
    return app


def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    web.run_app(create_app(), host="0.0.0.0", port=int(os.getenv("PORT", "3978")))


if __name__ == "__main__":
    main()
