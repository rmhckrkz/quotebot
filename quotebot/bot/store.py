"""Database: RFQs, files, vendor quotes, settings and the audit log.

SQLite locally, PostgreSQL in Azure (DATABASE_URL).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import (JSON, DateTime, ForeignKey, Integer, LargeBinary, String, Text, create_engine, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Rfq(Base):
    __tablename__ = "rfq"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True, default="")
    conversation_id: Mapped[str] = mapped_column(String(400), index=True)
    conversation_ref: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="NEW")
    customer: Mapped[str] = mapped_column(String(300), default="")
    end_customer: Mapped[str] = mapped_column(String(300), default="")
    request_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    request_card_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    owner_name: Mapped[str] = mapped_column(String(200), default="")
    owner_id: Mapped[str] = mapped_column(String(200), default="")
    margin: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    zoho_estimate_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    zoho_estimate_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)
    quotes: Mapped[list["VendorQuote"]] = relationship(back_populates="rfq", order_by="VendorQuote.id")


class StoredFile(Base):
    __tablename__ = "file"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rfq_id: Mapped[Optional[int]] = mapped_column(ForeignKey("rfq.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(20))           # request | quote | report | estimate
    filename: Mapped[str] = mapped_column(String(300))
    path: Mapped[str] = mapped_column(String(500))          # local cache copy (container disk is temporary)
    content: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)   # the file itself
    token: Mapped[str] = mapped_column(String(80), unique=True)   # unguessable download token
    uploaded_by: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class VendorQuote(Base):
    __tablename__ = "vendor_quote"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rfq_id: Mapped[int] = mapped_column(ForeignKey("rfq.id"))
    file_id: Mapped[int] = mapped_column(ForeignKey("file.id"))
    vendor: Mapped[str] = mapped_column(String(300), default="")
    ref: Mapped[str] = mapped_column(String(200), default="")
    quote_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")   # ACTIVE | SUPERSEDED
    check_card_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    margin_card_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    decisions: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    rfq: Mapped[Rfq] = relationship(back_populates="quotes")


class Event(Base):
    __tablename__ = "event"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rfq_id: Mapped[Optional[int]] = mapped_column(ForeignKey("rfq.id"), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    user: Mapped[str] = mapped_column(String(200), default="")
    action: Mapped[str] = mapped_column(String(60))
    details: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)


class Setting(Base):
    __tablename__ = "setting"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


DEFAULT_SETTINGS = {
    "margin_rules": {"default_pct": "15", "mode": "markup", "rounding": "cent", "by_brand": {}, "by_vendor": {}},
    "approvers": [],          # managers: Teams display names or Entra object ids; approve any margin
    "procurement": [],        # procurement staff: approve when every line is at or above the rule %
}


class Store:
    def __init__(self, url: str):
        # Render / Heroku style URLs -> SQLAlchemy psycopg3 driver
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                url = "postgresql+psycopg://" + url[len(prefix):]
        kw = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {"pool_pre_ping": True}
        self.engine = create_engine(url, **kw)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> Session:
        return self.Session()

    # ---- settings ----
    def get_setting(self, key: str):
        with self.session() as s:
            row = s.get(Setting, key)
            return row.value if row else DEFAULT_SETTINGS.get(key)

    def set_setting(self, key: str, value):
        with self.session() as s:
            row = s.get(Setting, key)
            if row:
                row.value = value
            else:
                s.add(Setting(key=key, value=value))
            s.commit()

    # ---- rfq ----
    def rfq_by_conversation(self, s: Session, conversation_id: str, open_only: bool = True) -> Optional[Rfq]:
        """Latest RFQ of a thread. A channel thread is one RFQ; a personal chat can hold several in a row."""
        q = select(Rfq).where(Rfq.conversation_id == conversation_id)
        if open_only:
            q = q.where(Rfq.status.notin_(["DRAFT_CREATED", "CANCELLED"]))
        return s.scalar(q.order_by(Rfq.id.desc()))

    def rfq_by_code(self, s: Session, code: str) -> Optional[Rfq]:
        code = code.upper().strip()
        if code.isdigit():
            code = f"RFQ-{int(code):04d}"
        return s.scalar(select(Rfq).where(Rfq.code == code))

    def new_rfq(self, s: Session, conversation_id: str, ref: dict | None, owner_name: str, owner_id: str) -> Rfq:
        r = Rfq(conversation_id=conversation_id, conversation_ref=ref, owner_name=owner_name, owner_id=owner_id)
        s.add(r)
        s.flush()
        r.code = f"RFQ-{r.id:04d}"
        return r

    def log(self, s: Session, rfq: Optional[Rfq], user: str, action: str, **details):
        s.add(Event(rfq_id=rfq.id if rfq else None, user=user, action=action,
                    details=json.loads(json.dumps(details, default=str))))

    def open_rfqs(self, s: Session) -> list[Rfq]:
        return list(s.scalars(select(Rfq).where(Rfq.status.notin_(["DRAFT_CREATED", "CANCELLED"]))
                              .order_by(Rfq.id)))
