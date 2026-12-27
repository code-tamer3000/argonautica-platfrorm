"""Pydantic-схемы раздела «Аргонавты» (ростер потока + профиль участника).

См. docs/ARGONAUTS.md: состав списка — весь intake смотрящего, включая наблюдателей
(отдельной секцией внизу);
`tasks_done`/`tasks` считаются только по common-задачам, видимым смотрящему (тот же
двойной фильтр поток+тариф, что и в разделе «Задачи»). `expedition_feat` — текст
последней сдачи именованной задачи «Освобождаем оперативку» (см. EXPEDITION_FEAT_TASK_TITLE
в services/argonauts.py); `expedition_feat_task_id`/`_status` — чтобы фронт мог дать
владельцу профиля отредактировать её через уже существующий TaskComposer.
"""
from datetime import datetime

from pydantic import BaseModel

from app.schemas.structure import StructureEntryOut, StructureQuestion


class ArgonautOut(BaseModel):
    """Одна плитка ростера."""

    id: int
    username: str
    display_name: str
    avatar_url: str | None = None
    role: str
    plan_id: int | None = None
    plan_name: str | None = None
    tasks_done: int
    # Не колонка БД, а признак секции «Наблюдатели»: флаг `users.is_observer` ЛИБО
    # тариф OBSERVER_TARIFF_NAME (см. services/argonauts.py `_roster`).
    is_observer: bool = False


class ArgonautsListOut(BaseModel):
    """Ответ `GET /api/argonauts`: опциональная секция «Факел» сверху (ARG-155/165,
    все `torch_unlocked` пользователи платформы, кросс-интейк) + обычный ростер
    потока снизу, без изменений. `torch` отсутствует в ответе целиком (не пустой
    список, не null-поле — ключа нет), если current_user не член клуба: не
    члену клуба нечего знать даже о существовании секции. См. api/argonauts.py
    `list_argonauts`, которая руками убирает ключ перед отдачей."""

    torch: list[ArgonautOut] | None = None
    roster: list[ArgonautOut]


class ArgonautTaskOut(BaseModel):
    """Одна строка в списке задач на странице участника."""

    task_id: int
    title: str
    status: str
    deadline_at: datetime | None = None
    reviewed_at: datetime | None = None
    # Текст ПОСЛЕДНЕЙ сдачи (TaskSubmission.body) по этому назначению — фронт
    # раскрывает его аккордеоном в самой строке, без перехода на /tasks/{id}.
    # None, если сдачи нет (не должно случаться для accepted/submitted, но
    # схема не завязана на это гарантией).
    submission_text: str | None = None
    questions: list[StructureQuestion] | None = None
    entries: list[StructureEntryOut] = []


class ArgonautDetailOut(BaseModel):
    """Профиль участника + его видимые смотрящему задачи + ссылка на дневник."""

    id: int
    username: str
    display_name: str
    avatar_url: str | None = None
    bio: str | None = None
    role: str
    plan_id: int | None = None
    plan_name: str | None = None
    tasks_done: int
    is_observer: bool = False
    diary_room_id: int | None = None
    tasks: list[ArgonautTaskOut]
    expedition_feat: str | None = None
    # id задачи + статус НАЗНАЧЕНИЯ ЦЕЛЕВОГО юзера (не смотрящего) — нужны фронту,
    # чтобы на СВОЕЙ странице показать TaskComposer (POST /api/tasks/{id}/submissions,
    # уже готовый компонент раздела «Задачи») и отредактировать «Подвиг».
    # null у обоих — задачи нет/не видна смотрящему, либо у юзера нет назначения.
    expedition_feat_task_id: int | None = None
    expedition_feat_status: str | None = None
    # Может ли current_user написать этому участнику личное сообщение — зеркало
    # `assert_peer_visible`/`contact_visible` (ARG-110), той же проверки, что стоит
    # на POST /api/rooms. Ростер по потоку шире (видны все), запись — по рангу
    # тарифа, поэтому это отдельное поле, а не "виден в ростере => можно писать".
    can_message: bool = False
    # ARG-155/166: гейт секции «Стена» на фронте — видна только если И цель, И
    # смотрящий torch_unlocked (см. docs/TORCH.md). Колонка БД, не вычисление.
    torch_unlocked: bool = False
