"""Participation context associated with a signed-in session."""

from sqlalchemy import BigInteger, ForeignKey, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ParticipationSession(Base):
    __tablename__ = "expedition_sessions"
    __table_args__ = {"schema": "identity"}

    sid: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    expedition_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("intakes.id", ondelete="SET NULL")
    )
    revision: Mapped[str] = mapped_column(Text)
    access_snapshot: Mapped[dict[str, int | bool | None]] = mapped_column(JSONB)
