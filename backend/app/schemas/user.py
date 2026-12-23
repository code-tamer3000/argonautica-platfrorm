"""Pydantic-схемы пользователей."""
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["participant", "admin"]


class AdminCreateUserRequest(BaseModel):
    """Вход для POST /api/admin/users. Пароль НЕ принимаем — сервер генерит сам.

    `intake_id` обязателен: участник без набора не имеет точки отсчёта окна Динамики.
    В БД колонка остаётся nullable (исторические записи), обязательность — на уровне API.
    """

    username: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    email: str | None = None  # str, не EmailStr — не тащим email-validator
    role: Role = "participant"
    intake_id: int
    # Тариф, по которому участник пришёл (бот-воронка ARG-92). Опционален: ручное
    # заведение через админку по-прежнему не требует тарифа.
    plan_id: int | None = None


class AdminCreateUserResponse(BaseModel):
    """Ответ при создании. one_time_password показывается ОДИН раз."""

    id: int
    username: str
    one_time_password: str


class AdminUpdateUserRequest(BaseModel):
    """Частичное обновление юзера админом. Применяются только переданные поля.

    Заложено под расширение: будущие правки (бан, смена роли) добавляются полем
    здесь и в whitelist эндпоинта — без переписывания обработчика.
    """

    model_config = ConfigDict(extra="forbid")

    can_create_groups: bool | None = None
    can_access_cabin: bool | None = None
    can_view_cabin_entries: bool | None = None
    is_observer: bool | None = None
    # Навигатор (ARG-110): смысл только при role='admin' — валидируется в эндпоинте
    # (по образцу is_observer/role=admin).
    is_navigator: bool | None = None
    # Показать личный дневник этого админа участникам его потока (см. diary_visible) —
    # смысл только при role='admin', тем же образцом валидируется в эндпоинте.
    diary_public: bool | None = None
    role: Role | None = None
    # Перевод участника в другой набор — двигает начало его окна Динамики.
    intake_id: int | None = None
    # Смена тарифа задним числом (напр. понижение/восстановление). При смене
    # эндпоинт синхронизирует dm-членства с новым видимым кругом в обе стороны
    # (см. resync_dm_memberships_after_plan_change) — остальные ограничения
    # (дневники, контакты, задачи/КБ по тарифу) пересчитываются живьём на каждый
    # запрос, кроме уже сданных common-задач — те остаются видны независимо от
    # тарифа (см. docs/TASKS.md "Tariff change cleanup").
    plan_id: int | None = None


class ProfileUpdateRequest(BaseModel):
    """Редактирование своего профиля. Применяются только переданные поля.

    `avatar_media_id=null` — снять аватар; `bio=null` — очистить. `display_name`/
    `settings` пустыми (null) не зануляем (NOT NULL в БД).
    """

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    bio: str | None = None
    avatar_media_id: int | None = None
    settings: dict[str, Any] | None = None


class UserOut(BaseModel):
    """Свой профиль (GET/PATCH /me). `avatar_url` — подписанный media-URL или legacy."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str | None
    display_name: str
    avatar_url: str | None = None
    bio: str | None = None
    role: str
    must_change_password: bool
    can_create_groups: bool
    can_access_cabin: bool
    can_view_cabin_entries: bool
    is_observer: bool = False
    is_navigator: bool = False
    # Держатель самого дешёвого тарифа (`CHEAP_TARIFF_NAME`, ARG-114): независимо
    # от is_observer, видит только свой личный дневник, не «Все дневники» —
    # фронт использует флаг, чтобы сразу открыть его, не показывая список.
    is_cheap_tariff: bool = False
    # Ждём выпускную анкету — фронт перекрывает платформу её экраном (AuthGuard).
    survey_required: bool = False
    # Экспедиция пройдена (анкета сдана): Динамика скрыта, Задачи только сданные,
    # Рубка — только чтение. См. app/services/graduation.py.
    graduated_at: datetime | None = None
    # Клуб «Факел» (ARG-54): ручной тумблер админа, независимый от graduated_at —
    # выпуск открывает пункт меню, тумблер открывает содержимое и чат.
    torch_unlocked: bool = False
    settings: dict[str, Any] = {}
    # Набор участника (ARG-106): дата старта — для гейта Рубки/Календаря на клиенте
    # (`today < intake_starts_on`); приветственный текст — для поп-апа при первом
    # входе. NULL/NULL — участник без набора или набор без текста (старые наборы).
    intake_starts_on: date | None = None
    intake_welcome_message: str | None = None
    # Свой текст окна выпускника у потока (ARG-169); NULL — общий текст на клиенте.
    intake_graduation_popup_text: str | None = None
    intake_torch_hidden: bool = False
    # Мост БЗ (ARG-169): поток, чью базу знаний член клуба видит вдобавок к своей, —
    # id и дата старта (подпись переключателя «мой поток / поток <дата>» в КБ).
    # NULL — тумблер выключен или моста нет.
    kb_bridge_intake_id: int | None = None
    kb_bridge_starts_on: date | None = None
    # АКТИВНЫЙ intake_id (сырой id, не только производные starts_on/welcome) —
    # нужен клиенту, чтобы сузить свой же список dm до текущего потока (пикер
    # пересылки, ForwardPicker.tsx), не завязываясь на admin-only /api/admin/users.
    intake_id: int | None = None
    # Междумирье (см. docs/LIMBO.md): не NULL — грейс-период после понижения с
    # платного тарифа на самый дешёвый, срок на отработку прошлых задач +
    # допзадание. Снимается сам, живьём на следующем запросе (resolve_limbo) —
    # фронт использует только чтобы решить, показывать ли поп-ап.
    limbo_deadline_at: datetime | None = None


class PublicUserOut(BaseModel):
    """Публичный профиль (директория/по id) — без email/settings.

    `plan_id`/`plan_name` (ARG-110) — денормализация тарифа для группировки
    контакт-листа по секциям на клиенте без второго похода в admin-only API.
    """

    id: int
    username: str
    display_name: str
    avatar_url: str | None = None
    bio: str | None = None
    role: str
    plan_id: int | None = None
    plan_name: str | None = None


class AdminUserOut(BaseModel):
    """Ответ GET /api/admin/users — расширенный профиль с admin-полями.

    Включает can_create_groups и другие поля, недоступные через публичный API.
    is_active всегда True: платформа не поддерживает деактивацию пользователей.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    display_name: str
    email: str | None
    role: str
    can_create_groups: bool
    can_access_cabin: bool
    can_view_cabin_entries: bool
    is_observer: bool = False
    is_navigator: bool = False
    diary_public: bool = False
    is_active: bool = True
    graduated_at: datetime | None = None
    created_at: datetime
    # Набор участника: id + дата старта (денормализована, чтобы админка группировала
    # список без второго запроса). NULL — историческая запись без набора.
    intake_id: int | None = None
    intake_starts_on: date | None = None
    # Тариф, по которому пришёл (бот-воронка ARG-92) — денормализован тем же
    # приёмом, что intake_starts_on. NULL — заведён вручную без тарифа.
    plan_id: int | None = None
    plan_name: str | None = None
