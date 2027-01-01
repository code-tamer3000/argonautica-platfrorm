"""Expedition and tariff models referenced by target membership profiles."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Text,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Expedition(Base):
    __tablename__ = "expeditions"
    __table_args__ = (
        UniqueConstraint("starts_on", name="uq_intakes_starts_on"),
        {"schema": "expeditions"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str | None] = mapped_column(Text)
    starts_on: Mapped[date] = mapped_column(Date)
    ends_on: Mapped[date] = mapped_column(Date)
    welcome_message: Mapped[str | None] = mapped_column(Text)
    graduation_popup_text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExpeditionPlan(Base):
    __tablename__ = "plans"
    __table_args__ = (
        UniqueConstraint("id", "expedition_id", name="uq_plans_expedition_scope"),
        UniqueConstraint("expedition_id", "legacy_plan_id", name="uq_plans_expedition_legacy_plan"),
        {"schema": "commerce"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    legacy_plan_id: Mapped[int | None] = mapped_column(BigInteger)
    expedition_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("expeditions.expeditions.id", deferrable=True)
    )
    name: Mapped[str] = mapped_column(Text)
    price: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(Text, server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=true())
    discipline_tracked: Mapped[bool] = mapped_column(Boolean, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
