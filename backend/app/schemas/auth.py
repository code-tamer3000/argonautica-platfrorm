"""Pydantic-схемы аутентификации."""
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.user import UserOut


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class RecoveryLinkOut(BaseModel):
    # Ссылка на intake-бота для «Забыли пароль?»; None — бот для контура не настроен.
    url: str | None


class AvailableParticipationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str | None
    starts_on: date
    ends_on: date


class ParticipationCapabilitiesOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    expedition_id: int | None
    membership_id: int | None
    is_platform_admin: bool
    is_expedition_admin: bool
    is_participant: bool
    is_navigator: bool
    has_cabin_review_grant: bool
    can_access_expedition: bool
    can_administer: bool
    can_review_cabin: bool


class ParticipationContextOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    revision: str
    capabilities: ParticipationCapabilitiesOut


class ParticipationsOut(BaseModel):
    available_participations: list[AvailableParticipationOut]
    participation: ParticipationContextOut


class CommunicationsContextOut(BaseModel):
    can_create_groups: bool
    graduated_at: datetime | None


class ParticipationListOut(ParticipationsOut):
    legacy_revision: str | None
    communications: CommunicationsContextOut | None = None


class ParticipationSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expedition_id: int = Field(strict=True, gt=0, le=2**63 - 1)


class MeOut(UserOut):
    available_participations: list[AvailableParticipationOut] = Field(default_factory=list)
    participation: ParticipationContextOut | None = None
