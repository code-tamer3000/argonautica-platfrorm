"""Pydantic-схемы раздела «Задачи».

Задача общая (`type='common'`) или индивидуальная (`type='individual'`, адресована
конкретным юзерам). Сдачи несут текст и/или медиа-вложения (обычный media-flow,
линкуются по media_asset_id). Ревью админа принимает/возвращает сдачу; возврат
обязательно с комментарием. Тип и состав адресатов в MVP неизменяемы после создания.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.media import AttachmentOut, PlaylistOut
from app.schemas.structure import Questions, StructureQuestion


class PairInput(BaseModel):
    """Одна пара при создании парного задания: ровно два разных участника."""

    user_ids: list[int] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def _distinct(self) -> "PairInput":
        if self.user_ids[0] == self.user_ids[1]:
            raise ValueError("A pair needs two distinct users")
        return self


class TaskCreate(BaseModel):
    """Создание задачи. Для individual `assignee_ids` обязателен непустой; для pair
    `pairs` обязателен непустой, каждый участник — максимум в одной паре; для stream
    `participant_ids` — минимум двое (проверяется в эндпоинте, там же валидируется
    существование юзеров)."""

    type: Literal["common", "individual", "pair", "stream", "structure"]
    questions: Questions | None = None
    title: str
    body: str | None = None  # markdown
    kb_item_id: int | None = None
    deadline_at: datetime | None = None
    # NULL — опубликована сразу. Иначе скрыта от не-админов до этого момента
    # (лениво, без планировщика — см. services/tasks.py::published_where).
    publish_at: datetime | None = None
    # Черновик: задача видна только админам, пока он не снят. Ортогонален
    # publish_at (см. models/task.py::Task.is_draft).
    is_draft: bool = False
    assignee_ids: list[int] = []
    # Пары для type='pair'. Организатор встречи выбирается сервером случайно.
    pairs: list[PairInput] = []
    # Участники потока (type='stream'); сетку по ним строит сервер (build_bracket).
    participant_ids: list[int] = []
    # Медиа условия задачи (создаёт admin). Ассеты должны существовать.
    media_asset_ids: list[int] = []
    # Плейлист-вложение условия задачи (docs/FILES.md «Плейлист») — уже созданный
    # через POST /api/media/playlists, ортогонален media_asset_ids.
    playlist_id: int | None = None
    # Изоляция по потоку/тарифу (ARG-96) — применяется в видимости только к
    # type='common'; для individual/pair/stream игнорируется (назначение сильнее).
    intake_id: int | None = None
    plan_ids: list[int] = []


class TaskUpdate(BaseModel):
    """Частичное обновление: применяем только переданные поля (exclude_unset).
    Тип и адресаты в MVP неизменяемы."""

    model_config = ConfigDict(extra="forbid")
    questions: Questions | None = None

    title: str | None = None
    body: str | None = None
    deadline_at: datetime | None = None
    kb_item_id: int | None = None
    publish_at: datetime | None = None
    # None — не трогаем; false — опубликовать черновик; true — снова спрятать.
    is_draft: bool | None = None
    # None — не трогаем набор медиа; список — ЗАМЕНЯЕТ весь набор целиком.
    media_asset_ids: list[int] | None = None
    # Не передан — плейлист не трогаем; id — прикрепить/заменить; явный null —
    # отцепить (сам объект playlists не удаляем, как и media_assets при замене).
    playlist_id: int | None = None
    intake_id: int | None = None
    plan_ids: list[int] | None = None
    # ARG-159: не передан — не трогаем; true/false — сделать обязательным/снять
    # для получения артефакта экспедиции. Только для type='common' (400 иначе).
    required_for_graduation: bool | None = None


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    type: str
    questions: list[StructureQuestion] | None = None
    title: str
    body: str | None
    kb_item_id: int | None
    pair_id: int | None = None  # set only on a cross-task (peer-learning)
    deadline_at: datetime | None
    publish_at: datetime | None = None
    is_draft: bool = False
    created_by: int
    created_at: datetime
    attachments: list[AttachmentOut] = []
    playlist: PlaylistOut | None = None
    intake_id: int | None = None
    plan_ids: list[int] = []
    source_task_id: int | None = None
    required_for_graduation: bool = False


class PairMemberOut(BaseModel):
    """Один участник пары в глазах смотрящего + выданная им перекрёстная задача."""

    user_id: int
    is_meeting_organizer: bool
    # Перекрёстная задача, которую ЭТОТ участник выдал партнёру (если уже выдана).
    cross_task_id: int | None = None
    # Можно ли её ещё редактировать (PATCH .../cross-task/{id}) — пока нет ни одной
    # сдачи. False, если задача не выдана (cross_task_id is None).
    cross_task_editable: bool = False


class PairOut(BaseModel):
    """Пара для карточки парного задания. Участнику отдаётся только его пара;
    админу — любая. `viewer_user_id` — чьими глазами смотрим (для UI-разводки
    «моя задача» / «задача партнёра»); None у админа-неучастника."""

    pair_id: int
    members: list[PairMemberOut]
    both_submitted: bool
    meeting_at: datetime | None
    viewer_user_id: int | None
    can_manage_meeting: bool  # смотрящий — организатор встречи этой пары


class StreamOptionOut(BaseModel):
    """Вариант-кандидат общей фразы внутри узла + кто за него уже проголосовал."""

    id: int
    author_id: int
    text: str
    voter_ids: list[int] = []
    created_at: datetime


class StreamNodeOut(BaseModel):
    """Узел сетки глазами смотрящего.

    `phrase` заполнена, только если фраза УЖЕ видна смотрящему (см.
    services/stream.phrase_visible) — сервер не отдаёт чужие фразы раньше времени.
    `room_id` — только своим членам. `options`/`my_vote_option_id` наполняются лишь
    для активного узла смотрящего.
    """

    id: int
    round: int
    position: int
    side: str | None
    parent_id: int | None
    member_ids: list[int]
    label: str
    phrase: str | None = None
    approved: bool = False
    approved_by_admin: bool = False
    room_id: int | None = None
    is_mine: bool = False  # смотрящий состоит в этом узле
    # Все члены сдали текст своего раунда → подгруппа может выбирать фразу.
    ready: bool = False
    # Кого ещё ждём (только своим членам и админу; чужую кухню не показываем).
    pending_member_ids: list[int] = []
    options: list[StreamOptionOut] = []
    my_vote_option_id: int | None = None


class StreamTextOut(BaseModel):
    """Одна версия личного текста участника (отдаётся только если видна)."""

    version: int
    body: str
    updated_at: datetime


class StreamParticipantOut(BaseModel):
    """Строка участника: докуда он дошёл по своей ветке сетки."""

    user_id: int
    version: int  # версию с этим номером он вправе писать сейчас
    submitted_current: bool  # и уже сдал её
    done: bool  # сдал финальную версию


class StreamOut(BaseModel):
    """Полное состояние потока для канвы — одна ручка кормит всю сетку.

    Глобальных стадий нет: каждый участник и каждый узел двигаются сами, упираясь
    только в соседей (см. services/stream.py).
    """

    depth: int
    finished: bool  # все сдали финальную версию
    deadline_at: datetime | None  # один дедлайн на весь поток (tasks.deadline_at)
    nodes: list[StreamNodeOut]
    participants: list[StreamParticipantOut]
    # Версия, которую смотрящий вправе писать сейчас, и её текущий текст.
    my_version: int
    my_current_text: str | None = None
    # Узлы, чьих фраз он ждёт, чтобы двигаться дальше (пусто — можно писать).
    my_waiting_on: list[int] = []
    # Узел, где он сейчас голосует за общую фразу (None — голосовать негде).
    my_active_node_id: int | None = None
    # Только админу: кто не сдал версию, которую сейчас вправе писать.
    pending_user_ids: list[int] | None = None


class StreamTextInput(BaseModel):
    """Сохранение своей версии текста на текущей text-стадии."""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1)


class StreamOptionInput(BaseModel):
    """Предложить вариант общей фразы в своём узле."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)


class StreamVoteInput(BaseModel):
    """Отдать/сменить голос за вариант."""

    model_config = ConfigDict(extra="forbid")

    option_id: int


class StreamPhraseInput(BaseModel):
    """Админ продавливает фразу узла (поток не должен зависать)."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)


class TaskWithStatusOut(TaskOut):
    """Задача с состоянием для текущего юзера и агрегатами прогресса."""

    my_status: str | None  # None — для common юзер ещё не взаимодействовал
    late: bool
    deadline_soon: bool
    assignee_count: int | None  # только individual, иначе None
    submitted_count: int
    accepted_count: int
    # Ждут проверки: сдано и ещё не отревьюено (статус 'submitted'). Для бейджа админа.
    unreviewed_count: int
    # Знаменатель прогресса «сдали X из Y»: individual → число адресатов;
    # common → число активных участников платформы (назначения ленивы).
    total_recipients: int
    # Только для type='pair': пара(ы) смотрящего. Участник видит одну свою пару;
    # админ — все пары задания. None/[] для обычных задач.
    pairs: list[PairOut] | None = None
    # Только для type='stream': состояние сетки глазами смотрящего. None иначе.
    stream: StreamOut | None = None


class MeetingUpdate(BaseModel):
    """Назначить/перенести встречу (meeting_at) или отменить (null)."""

    meeting_at: datetime | None = None


class CrossTaskCreate(BaseModel):
    """Выдать задачу партнёру внутри пары. Получатель предопределён (партнёр).
    Полный набор полей обычной задачи; дедлайн опционален."""

    title: str
    body: str | None = None
    deadline_at: datetime | None = None
    media_asset_ids: list[int] = []


class CrossTaskUpdate(BaseModel):
    """Правка выданной перекрёстной задачи (пока нет сдач)."""

    model_config = ConfigDict(extra="forbid")
    questions: Questions | None = None

    title: str | None = None
    body: str | None = None
    deadline_at: datetime | None = None
    media_asset_ids: list[int] | None = None


class ProgressOut(BaseModel):
    done: int
    total: int


class TaskListOut(BaseModel):
    items: list[TaskWithStatusOut]
    progress: ProgressOut
    attention_count: int


class SubmissionCreate(BaseModel):
    """Сдача задачи: текст и/или вложения (хоть что-то, как у сообщения)."""

    body: str | None = None
    attachment_ids: list[int] = []

    @model_validator(mode="after")
    def _must_carry_something(self) -> "SubmissionCreate":
        has_text = bool(self.body and self.body.strip())
        if not (has_text or self.attachment_ids):
            raise ValueError("Submission must carry text or attachments")
        return self


class SubmissionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    assignment_id: int
    user_id: int
    body: str | None
    created_at: datetime
    attachments: list[AttachmentOut] = []
    # Сдано после дедлайна — и общий счётчик поздних сдач ПОСЛЕ этой (ARG-131),
    # чтобы фронт сразу показал попап-предупреждение без второго запроса.
    late: bool = False
    late_submissions_count: int = 0
    answers: dict[str, str | int] | None = None


class TaskTrackOut(BaseModel):
    """Трек одного назначения: статус + все его сдачи (для экрана сдач)."""

    assignment_id: int
    user_id: int
    status: str
    late: bool
    reviewed_at: datetime | None
    submissions: list[SubmissionOut]


class ReviewRequest(BaseModel):
    """Ревью сдачи: принять или вернуть. Комментарий при возврате необязателен."""

    action: Literal["accept", "return"]
    comment: str | None = None


class TaskCommentCreate(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


class TaskCommentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    submission_id: int
    author_id: int
    body: str
    created_at: datetime


class AdminAssignmentOut(BaseModel):
    """Строка админского экрана прогресса задачи.

    Для common (ARG-133) включает и тех, кому задача видна, но кто ещё не
    сдавал — у них строки назначения ещё нет (ленивое создание), поэтому
    `assignment_id`/`status`/`reviewed_at` — `None`, а `submission_count` — 0.
    Для individual/pair/stream — только реально назначенные (видимость там уже
    через явное членство, «пустых» строк не бывает)."""

    assignment_id: int | None
    user_id: int
    display_name: str
    avatar_url: str | None = None
    status: str | None
    late: bool
    reviewed_at: datetime | None
    submission_count: int
    # Эффективный дедлайн (персональный override ?? дедлайн задачи) — ARG-133.
    deadline_at: datetime | None = None


class ReviewQueueItemOut(BaseModel):
    """Строка админского раздела «Проверка» (ARG-134) — все сдачи в статусе
    'submitted' по всем задачам сразу, отсортированные по дате сдачи (старые
    первыми). Развернуть в трек со сдачами — отдельным запросом
    GET /api/tasks/{task_id}/submissions (уже существующий, TaskTrackOut).

    `plan_id`/`plan_name` — тариф сдавшего на МОМЕНТ ПРОСМОТРА (истории смены
    тарифа у пользователя нет), только для группировки очереди на фронте; null —
    тариф не назначен (`users.plan_id` nullable)."""

    assignment_id: int
    task_id: int
    task_title: str
    task_type: str
    user_id: int
    display_name: str
    avatar_url: str | None = None
    submitted_at: datetime
    late: bool
    plan_id: int | None = None
    plan_name: str | None = None


class AssignmentDeadlineUpdate(BaseModel):
    """Персональный override дедлайна одному участнику общей задачи (ARG-133).
    `null` — снять override, вернуться к общему дедлайну задачи."""

    deadline_at: datetime | None


class TaskLibraryItemOut(BaseModel):
    """Строка админского хаба «База заданий»: одна задача любого потока, кроме
    перекрёстных задач парного обучения (`pair_id IS NOT NULL` — те участники
    выдают друг другу, в общую базу им не место)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    type: str
    questions: list[StructureQuestion] | None = None
    title: str
    body: str | None
    kb_item_id: int | None = None
    attachments: list[AttachmentOut] = []
    # Плейлист-вложение условия задачи — та же форма, что в TaskOut. Нужен не
    # только для показа в списке: форма редактирования («База заданий» → карандаш)
    # инициализируется ИМЕННО этим объектом, и без него уже прикреплённый плейлист
    # молча исчезал из формы (ARG-139, отзыв после выката).
    playlist: PlaylistOut | None = None
    intake_id: int | None
    plan_ids: list[int] = []
    deadline_at: datetime | None
    publish_at: datetime | None
    is_draft: bool = False
    created_at: datetime
    created_by: int
    submitted_count: int
    total_recipients: int
    # Корень «семейства» переизданий (сама задача, если это оригинал; иначе —
    # задача, с которой её склонировали).
    source_task_id: int | None
    # Потоки, на которые семейство этой задачи (корень + все клоны) уже
    # переиздано — чтобы UI не давал переиздать дважды на один поток.
    published_intake_ids: list[int] = []
    # ARG-159: обязательна ли задача для получения артефакта экспедиции.
    required_for_graduation: bool = False


class TaskLibraryListOut(BaseModel):
    items: list[TaskLibraryItemOut]


class RepublishRequest(BaseModel):
    """Переиздать задачу для другого потока: клон без сдач (ARG-хаб «База
    заданий»). Всегда создаёт общую (`common`) задачу, независимо от типа
    источника — переиздание не переносит конкретных адресатов прошлого потока.
    `plan_ids: None` — скопировать тарифы источника как есть; `[]` — снять
    тарифное ограничение (доступно всем тарифам потока)."""

    model_config = ConfigDict(extra="forbid")

    intake_id: int
    deadline_at: datetime | None = None
    publish_at: datetime | None = None
    plan_ids: list[int] | None = None
