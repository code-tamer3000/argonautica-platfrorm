"""Pydantic-схемы комнат и членства."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

RoomType = Literal["dm", "group", "channel"]


class CreateRoomRequest(BaseModel):
    """Создание комнаты. Поля зависят от типа (валидируются в эндпоинте):
    dm → peer_id; group/channel → name. `intake_id` у обычной группы задаёт
    admin-контекст потока (участник не может переопределить свой поток); у channel
    это изоляция контента (ARG-96). `plan_ids` применимы только к channel.
    """

    type: RoomType
    name: str | None = None
    peer_id: int | None = None
    intake_id: int | None = None
    plan_ids: list[int] = []
    # dm/group, создаваемые внутри раздела «Факел» (ARG-54, часть 2): другой круг
    # видимости приглашаемого (`assert_torch_peer_visible`) и `rooms.torch_scope=True`
    # на результате. Игнорируется для type='channel'. См. docs/TORCH.md.
    torch: bool = False


class UpdateChannelRequest(BaseModel):
    """Правка канала (admin): название и изоляция по потоку/тарифу (ARG-96).

    `intake_id`/`plan_ids` отсутствуют в теле — не трогаем; переданы — заменяют
    целиком (null у intake_id = «общий для всех потоков», [] у plan_ids = «всем
    тарифам»).
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    intake_id: int | None = None
    plan_ids: list[int] | None = None


class UpdateGroupNameRequest(BaseModel):
    """Переименование группы (ARG-162) — владелец группы или platform-admin, та же
    проверка прав, что и у обложки (`UpdateRoomAvatarRequest`). Валидация значения
    (strip/непустое/лимит длины) — в эндпоинте, см. `_validate_room_name`."""

    model_config = ConfigDict(extra="forbid")

    name: str


class UpdateGroupReadonlyRequest(BaseModel):
    """Переключение режима «только чтение» для группы (ARG-142) — только admin."""

    model_config = ConfigDict(extra="forbid")

    is_readonly: bool


class UpdateRoomAvatarRequest(BaseModel):
    """Обложка личного дневника (`PATCH /api/rooms/{id}/avatar`) — владелец меняет
    свой аватар-media-ассет; `null` снимает обложку. См. docs/ROOMS.md."""

    model_config = ConfigDict(extra="forbid")

    avatar_media_id: int | None = None


class RoomOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    type: str
    name: str | None
    avatar_url: str | None
    created_at: datetime
    unread_count: int = 0
    is_personal: bool = False
    is_news: bool = False
    # Singleton-комната клуба «Факел» (ARG-54) — клиент находит её среди списка
    # комнат по этому флагу, как is_news (см. docs/ROOMS.md).
    is_torch: bool = False
    # Комната относится к разделу «Факел» — либо это сама singleton-комната
    # клуба (тогда is_torch тоже true), либо dm/группа, созданная внутри раздела.
    # Клиент фильтрует по этому полю список чатов и Рубки (исключая), и Факела
    # (включая) — см. docs/TORCH.md.
    torch_scope: bool = False
    # Только group: композер закрыт всем, кроме admin (ARG-142). Фронт скрывает
    # композер по этому полю; сервер 403-ит тот же путь независимо от него
    # (assert_can_post), см. docs/ROOMS.md.
    is_readonly: bool = False
    # Вопрос-«виджет» над композером (ARG-171): клиент рисует карточку с полем ответа.
    prompt_text: str | None = None
    # Закрепление в списке чатов (ARG-172): не None — выше остальных, по возрастанию.
    pin_order: int | None = None
    created_by: int = 0
    peer_id: int | None = None  # заполняется только для type='dm'
    # Комната подгруппы потока: узел сетки и его задача. Клиент вешает на такую
    # комнату виджет голосования за общую фразу. None у обычных комнат.
    stream_node_id: int | None = None
    stream_task_id: int | None = None
    # Поток комнаты: channel — изоляция по потоку/тарифу (ARG-96); обычные dm/group
    # — классификация комнаты для списка и проверки доступа (ARG-193).
    intake_id: int | None = None
    plan_ids: list[int] = []
    # Только is_personal: тариф ВЛАДЕЛЬЦА дневника (не «изоляция», а denormalized
    # ярлык), чтобы «Все дневники» можно было сгруппировать по тарифу без похода
    # в admin-only /api/admin/users. None — владелец без тарифа. admin-владелец —
    # sentinel id (_ADMIN_OWNER_PLAN_ID, не настоящий plans.id) и name="Админ",
    # своя секция группировки (см. groupDiariesByPlan, ARG-110).
    owner_plan_id: int | None = None
    owner_plan_name: str | None = None
    # Только dm: одностороннее ограничение записи (ARG-110, часть B) — пир этой
    # dm-комнаты админ без is_navigator, а у смотрящего нет права ему писать
    # (не топ-2 тарифа потока). True — фронт скрывает композер; сервер 403-ит тот
    # же путь (assert_can_write) независимо от этого поля.
    dm_write_locked: bool = False
    # Только dm: АКТИВНЫЙ intake_id пира — денормализованный ярлык (та же идея,
    # что owner_intake_id у дневника), чтобы клиент мог сузить список dm до
    # «текущего потока» (пикер пересылки, ForwardPicker.tsx) без похода в
    # admin-only /api/admin/users. None — пир без набора (историческая запись).
    peer_intake_id: int | None = None
    peer_is_intake_navigator: bool = False


class AddMemberRequest(BaseModel):
    """Добавляемый — существующий юзер платформы (по id). Роль всегда 'member'."""

    user_id: int


class MemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    room_id: int
    user_id: int
    role_in_room: str
    joined_at: datetime
