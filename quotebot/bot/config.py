"""All settings come from environment variables (Azure Container Apps secrets in production)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _list(v: str) -> list[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


@dataclass
class Config:
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "sqlite:///data/quotebot.db"))
    files_dir: str = field(default_factory=lambda: os.getenv("FILES_DIR", "data/files"))
    public_base_url: str = field(default_factory=lambda: (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL")
                                                          or "http://localhost:3978").rstrip("/"))
    # AI extraction
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"))
    # Zoho
    zoho_product: str = field(default_factory=lambda: os.getenv("ZOHO_PRODUCT", "books"))      # books | invoice
    zoho_dc: str = field(default_factory=lambda: os.getenv("ZOHO_DC", "com"))                  # com | sa | eu | in ...
    zoho_client_id: str = field(default_factory=lambda: os.getenv("ZOHO_CLIENT_ID", ""))
    zoho_client_secret: str = field(default_factory=lambda: os.getenv("ZOHO_CLIENT_SECRET", ""))
    zoho_refresh_token: str = field(default_factory=lambda: os.getenv("ZOHO_REFRESH_TOKEN", ""))
    zoho_org_id: str = field(default_factory=lambda: os.getenv("ZOHO_ORG_ID", ""))
    zoho_tax_id: str = field(default_factory=lambda: os.getenv("ZOHO_TAX_ID", ""))             # 15% VAT tax id
    # People
    approvers: list[str] = field(default_factory=lambda: _list(os.getenv("APPROVERS", "")))      # managers
    procurement: list[str] = field(default_factory=lambda: _list(os.getenv("PROCUREMENT", "")))  # buyers

    @property
    def zoho_enabled(self) -> bool:
        return all([self.zoho_client_id, self.zoho_client_secret, self.zoho_refresh_token, self.zoho_org_id])

    @property
    def ai_enabled(self) -> bool:
        return bool(self.anthropic_api_key)
