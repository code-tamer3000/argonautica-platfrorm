"""Independent profiles attached to a user's membership in an expedition."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "expedition_id", name="uq_memberships_user_expedition"),
        UniqueConstraint("id", "expedition_id", name="uq_memberships_expedition_scope"),
        {"schema": "expeditions"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    # The legacy intake remains the canonical expedition during the expansion.
    expedition_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("intakes.id", ondelete="CASCADE")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=false())
    can_view_cabin_entries: Mapped[bool] = mapped_column(Boolean, server_default=false())


class ExpeditionAdmin(Base):
    __tablename__ = "admins"
    __table_args__ = {"schema": "expeditions"}

    membership_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("expeditions.memberships.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )

    is_navigator: Mapped[bool] = mapped_column(Boolean, server_default=false())


class Participant(Base):
    __tablename__ = "participants"
    __table_args__ = (
        CheckConstraint("plan_id IS NULL OR expedition_id IS NOT NULL", name="plan_scope"),
        ForeignKeyConstraint(
            ("membership_id", "expedition_id"),
            ("expeditions.memberships.id", "expeditions.memberships.expedition_id"),
            name="fk_participants_membership_scope",
            deferrable=True,
        ),
        ForeignKeyConstraint(
            ("plan_id", "expedition_id"),
            ("commerce.plans.id", "commerce.plans.expedition_id"),
            name="fk_participants_plan_scope",
            deferrable=True,
        ),
        {"schema": "expeditions"},
    )

    membership_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("expeditions.memberships.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    enrolled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Profiles already populated during expansion acquire their scope during domain backfill.
    expedition_id: Mapped[int | None] = mapped_column(BigInteger)
    plan_id: Mapped[int | None] = mapped_column(BigInteger)
    graduated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    welcome_popup_dismissed: Mapped[bool] = mapped_column(Boolean, server_default=false())
