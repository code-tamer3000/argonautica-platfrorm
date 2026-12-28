"""Работа с медиа в MinIO (S3-совместимо) через boto3.

Принцип (CLAUDE.md, п.7): байты не гоняем через FastAPI. Клиент льёт/качает файлы
напрямую в MinIO по короткоживущим presigned-URL, которые бэкенд выдаёт ПОСЛЕ
проверки прав. Бакеты приватные. Смена бэкенда хранения (MinIO -> managed-S3)
трогает только этот модуль.

`generate_presigned_url` — локальная операция (подпись), сети не требует, поэтому
синхронный boto3 здесь приемлем. URL подписываются под публичным endpoint —
браузеру нужен адрес, до которого он реально достучится (см. MINIO_PUBLIC_ENDPOINT).
"""
import logging
import mimetypes
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from io import BytesIO
from uuid import uuid4

import boto3
import botocore.auth
import pillow_heif
from botocore.client import BaseClient, Config
from botocore.exceptions import ClientError
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.kb import KbItem, KbItemMedia, KbItemPlan
from app.models.media import MediaAsset
from app.models.message import Message, MessageAttachment
from app.models.playlist import Playlist, PlaylistTrack
from app.models.user import User
from app.schemas.media import AttachmentOut, PlaylistOut, PlaylistTrackOut
from app.services.rooms import assert_room_access, load_room
from app.services.visibility import intake_visible, kb_intake_ids, plan_visible

logger = logging.getLogger(__name__)

# Регистрирует HEIF/HEIC-декодер в Pillow глобально для процесса: после этого
# `PIL.Image.open` сам по сигнатуре байт распознаёт и декодирует HEIC/HEIF, ровно как
# уже умеет для JPEG/PNG/WebP — никакой отдельной ветки "если HEIC" в местах, где мы
# читаем картинку, не нужно. Без этого iPhone-фото, которые браузер иногда шлёт под
# видом image/jpeg (реальные байты — HEIC, ARG-143), валили thumbnail/preview
# генерацию в PIL.UnidentifiedImageError.
pillow_heif.register_heif_opener()

# Формат, которым Pillow помечает картинку после открытия через pillow-heif —
# используем, чтобы отличить настоящий HEIC/HEIF от файла, который просто НАЗВАН
# .jpg/.heic, но по факту им является (или наоборот). Проверяем byte-контент через
# Pillow, а не расширение/заявленный Content-Type.
HEIF_PIL_FORMAT = "HEIF"

# Presigned-URL для ЗАГРУЗКИ (PUT). Час, а не минуты: на медленном мобильном аплинке
# (~3–6 Mbps) крупное видео льётся дольше 15 мин, и подпись протухала ПРЯМО ВО ВРЕМЯ
# заливки — MinIO отвечал 400, отправитель терял и файл, и время (метрики прода: PUT
# на 164с/614с/2351с → 400). Тем же числом живёт Redis-намерение (иначе confirm после
# долгой заливки упрётся в «Unknown or expired upload»), поэтому значение общее. Час
# укладывается в лимит SigV4 (до 7 дней) и не даёт намерениям копиться в Redis.
PRESIGN_EXPIRES = 3600  # 60 минут
_PRESIGN_EXPIRES = PRESIGN_EXPIRES
# Presigned-URL для ЧТЕНИЯ (GET) — длинные: одинаковая подпись в пределах жизни ссылки
# = стабильный URL = браузер реально кэширует байты (Cache-Control на nginx). Для ~20
# доверенных участников суточная ссылка приемлема (SigV4 позволяет до 7 дней).
PRESIGN_GET_EXPIRES = 86_400  # 24 часа

# Окно округления момента подписи GET-URL. В пределах окна один объект = один и тот же
# URL байт в байт → браузерный HTTP-кэш попадает (nginx уже отдаёт immutable). Окно =
# глубина кэша: сутки покрывают «зашёл утром и вечером» одной кэш-записью. Плата — ссылка
# живёт дольше (см. PRESIGN_GET_EXPIRES + PRESIGN_GET_WINDOW ниже), это осознанный выбор
# для ~20 доверенных участников, см. ARG-75.
PRESIGN_GET_WINDOW = 86_400  # 24 часа

# Лок сериализует временный патч botocore.auth.get_current_datetime (см. _frozen_signing_clock):
# подпись должна быть однопоточной операцией, иначе конкурентные вызовы увидят чужое время.
_SIGN_CLOCK_LOCK = threading.Lock()

# Превью: даунскейл до квадрата THUMB_MAX_PX по длинной стороне, WebP. Хватает для
# ленты и лайтбокса-заглушки; оригинал грузится только по клику.
THUMB_MAX_PX = 1024
THUMB_PREFIX = "thumbnails/"

# Промежуточный дериват для полноэкранного просмотра: миниатюры (1024px, q80) для
# лайтбокса мыльные, а оригинал тяжёлый (на проде 90% медиа-трафика — исходники,
# вплоть до 11 МБ на одну фотографию). 1600px хватает для ретины на телефоне и
# типичного десктопного окна, качество чуть выше миниатюрного — картинку смотрят
# во весь экран, а не в ленте.
PREVIEW_MAX_PX = 1600
PREVIEW_QUALITY = 82
PREVIEW_PREFIX = "previews/"


def _build_client(endpoint: str) -> BaseClient:
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=settings.minio_root_user,
        aws_secret_access_key=settings.minio_root_password,
        # s3v4 обязателен для MinIO presigned + поддержки range-запросов на GET.
        config=Config(signature_version="s3v4"),
        region_name="us-east-1",  # заглушка: MinIO не использует регион
    )


@lru_cache
def _presign_client() -> BaseClient:
    """Клиент для подписи URL — endpoint публичный (его увидит браузер)."""
    return _build_client(settings.minio_public_endpoint)


@lru_cache
def _server_client() -> BaseClient:
    """Клиент для server-side операций (ensure_buckets) — endpoint внутренний."""
    return _build_client(settings.minio_endpoint)


def presigned_put_url(
    bucket: str,
    key: str,
    content_type: str,
    expires: int = _PRESIGN_EXPIRES,
) -> str:
    """URL для прямой загрузки клиент->MinIO (PUT). Выдавать после проверки прав/типа/размера."""
    url: str = _presign_client().generate_presigned_url(
        ClientMethod="put_object",
        Params={"Bucket": bucket, "Key": key, "ContentType": content_type},
        ExpiresIn=expires,
    )
    return url


def _presign_window_start(now: datetime, window: int = PRESIGN_GET_WINDOW) -> datetime:
    """Floor момента подписи вниз до окна (naive UTC — так его ждёт botocore)."""
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)
    epoch = int(now.timestamp())
    floored = epoch - (epoch % window)
    return datetime.fromtimestamp(floored, tz=UTC).replace(tzinfo=None)


@contextmanager
def _frozen_signing_clock(at: datetime) -> Iterator[None]:
    """Подменяет botocore.auth.get_current_datetime на фиксированный момент `at`.

    boto3 не даёт публичного способа задать момент подписи GET-URL — X-Amz-Date всегда
    берётся из botocore.auth.get_current_datetime() внутри SigV4Auth.add_auth. Патч —
    единственный способ добиться округлённой (а значит стабильной по байтам) подписи без
    переписывания SigV4 самостоятельно. Лок сериализует: подмена глобальна для модуля.
    """
    with _SIGN_CLOCK_LOCK:
        original = botocore.auth.get_current_datetime
        botocore.auth.get_current_datetime = lambda remove_tzinfo=True: at
        try:
            yield
        finally:
            botocore.auth.get_current_datetime = original


def presigned_get_url(
    bucket: str,
    key: str,
    expires: int = PRESIGN_GET_EXPIRES,
    download_name: str | None = None,
) -> str:
    """URL для чтения (GET). MinIO поддерживает range-запросы (перемотка видео).

    Момент подписи округляется вниз до PRESIGN_GET_WINDOW: два вызова для одного объекта
    в пределах окна дают идентичный URL байт в байт — это и включает браузерный HTTP-кэш
    (см. PRESIGN_GET_WINDOW). Срок жизни подписи (`ExpiresIn`) отсчитывается от округлённого
    момента, поэтому берём `expires + PRESIGN_GET_WINDOW`: клиент, получивший ссылку в
    последнюю секунду окна, всё равно имеет полный `expires` в запасе.

    `download_name` задаёт `Content-Disposition: attachment` — браузер СКАЧИВАЕТ файл
    (а не открывает инлайн). Кросс-доменный html-атрибут `download` игнорируется, поэтому
    скачивание форсим на стороне хранилища через подписанный response-параметр. Значение
    ОБЯЗАНО быть одинаковым для одного объекта в разных вызовах — оно входит в подпись,
    разное значение = разный URL = кэш-промах.
    """
    params: dict[str, str] = {"Bucket": bucket, "Key": key}
    if download_name is not None:
        params["ResponseContentDisposition"] = f'attachment; filename="{download_name}"'
    at = _presign_window_start(datetime.now(UTC))
    with _frozen_signing_clock(at):
        url: str = _presign_client().generate_presigned_url(
            ClientMethod="get_object",
            Params=params,
            ExpiresIn=expires + PRESIGN_GET_WINDOW,
        )
    return url


def ensure_buckets() -> None:
    """Идемпотентно создать приватные бакеты. Retry пока MinIO не станет доступен."""
    import time

    client = _server_client()
    for attempt in range(12):
        try:
            for bucket in (settings.minio_bucket_media, settings.minio_bucket_kb):
                try:
                    client.head_bucket(Bucket=bucket)
                except ClientError:
                    client.create_bucket(Bucket=bucket)
            return
        except Exception:
            if attempt == 11:
                raise
            time.sleep(5)


# Прогресс загрузки медиа на фронте тянет файл через `fetch` (нужен CORS на чтение
# тела и Content-Length). MinIO по умолчанию отдаёт `Access-Control-Allow-Origin: *`
# (env MINIO_API_CORS_ALLOW_ORIGIN, дефолт `*`), а Content-Length — CORS-safelisted,
# поэтому отдельная настройка бакета не нужна. Если origin в проде сузят — фронт мягко
# откатывается на прямой `<img src>` (см. useMediaProgress.failed).


def build_storage_key(content_type: str) -> str:
    """Серверный ключ объекта: `YYYY/MM/<uuid><ext>`. Имя клиента не используем (§6.4)."""
    now = datetime.now(UTC)
    ext = mimetypes.guess_extension(content_type) or ""
    return f"{now:%Y/%m}/{uuid4().hex}{ext}"


def build_thumb_key(storage_key: str) -> str:
    """Ключ превью в том же бакете: `thumbnails/<storage_key>.webp`."""
    return f"{THUMB_PREFIX}{storage_key}.webp"


def build_preview_key(storage_key: str) -> str:
    """Ключ превью-деривата в том же бакете: `previews/<storage_key>.webp`.

    Отдельный префикс от `thumbnails/` — это разные по назначению объекты (лента vs
    лайтбокс), и смешивать их нельзя: бэкфиллы/уборка ходят по префиксу.
    """
    return f"{PREVIEW_PREFIX}{storage_key}.webp"


def build_variant_key(storage_key: str) -> str:
    """Ключ конвертированного варианта картинки: `variants/<storage_key>.jpg`.

    Нужен только когда оригинал сам по себе не рендерится в браузере (HEIC/HEIF) —
    тогда `serving_key` отдаёт этот вариант вместо `storage_key`, аналогично видео
    (`variant_key`/`variant_mime`, ADR-024), но синхронно, без очереди воркера.
    """
    return f"variants/{storage_key}.jpg"


def generate_image_variant(bucket: str, key: str) -> tuple[str | None, str | None]:
    """Если объект на самом деле HEIC/HEIF (по байтам, не по заявленному Content-Type) —
    сконвертировать в JPEG и вернуть `(variant_key, variant_mime)`. Для обычных
    JPEG/PNG/WebP возвращает `(None, None)` — конвертировать нечего, оригинал и так
    рендерится везде.

    Best-effort, как и генерация превью: любая ошибка (битый файл, экзотический
    HEIC-вариант, память) → `(None, None)`, подтверждение загрузки не падает.
    `thumb_key`/`preview_key` от этого не зависят — их даёт `_encode_webp_thumbnail`
    через тот же зарегистрированный HEIF-опенер независимо от этой функции.
    """
    from PIL import Image, ImageOps  # локальный импорт: Pillow нужен только тут

    try:
        client = _server_client()
        obj = client.get_object(Bucket=bucket, Key=key)
        raw = obj["Body"].read()
        with Image.open(BytesIO(raw)) as src:
            if src.format != HEIF_PIL_FORMAT:
                return None, None
            img = ImageOps.exif_transpose(src) or src
            img = img.convert("RGB")
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=92)
        variant_key = build_variant_key(key)
        client.put_object(
            Bucket=bucket, Key=variant_key, Body=buf.getvalue(), ContentType="image/jpeg"
        )
        return variant_key, "image/jpeg"
    except Exception:
        logger.warning("HEIC variant conversion failed for %s/%s", bucket, key, exc_info=True)
        return None, None


def _encode_webp_thumbnail(
    raw: bytes, max_px: int = THUMB_MAX_PX, quality: int = 80
) -> bytes:
    """Ужать байты картинки до квадрата `max_px` и вернуть WebP-байты.

    Общий кодек для превью картинок, постеров видео (дефолт — миниатюра для ленты) и
    для среднего деривата лайтбокса (`PREVIEW_MAX_PX`/`PREVIEW_QUALITY`). Учитывает
    поворот из EXIF и приводит режим к RGB/RGBA.
    """
    from PIL import Image, ImageOps  # локальный импорт: Pillow нужен только тут

    with Image.open(BytesIO(raw)) as src:
        img = ImageOps.exif_transpose(src) or src  # учесть поворот из EXIF
        img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
        img.thumbnail((max_px, max_px))
        buf = BytesIO()
        img.save(buf, format="WEBP", quality=quality, method=4)
    return buf.getvalue()


def generate_image_thumbnail(bucket: str, key: str, mime_type: str) -> str | None:
    """Best-effort превью картинки: тянем оригинал из MinIO, ужимаем, кладём рядом.

    Возвращает ключ превью или None при любой ошибке — генерация превью НЕ должна
    ронять подтверждение загрузки (битый файл, не-картинка, чуть иной формат). Тяжёлая
    (сеть + декодирование), поэтому вызывать через run_in_threadpool. Единственное
    место, где байты проходят через бэкенд, и то один раз на загрузку, не на просмотр.
    """
    try:
        client = _server_client()
        obj = client.get_object(Bucket=bucket, Key=key)
        webp = _encode_webp_thumbnail(obj["Body"].read())
        thumb_key = build_thumb_key(key)
        client.put_object(
            Bucket=bucket, Key=thumb_key, Body=webp, ContentType="image/webp"
        )
        return thumb_key
    except Exception:
        logger.warning("thumbnail generation failed for %s/%s", bucket, key, exc_info=True)
        return None


def generate_image_preview(bucket: str, key: str, mime_type: str) -> str | None:
    """Best-effort средний дериват картинки для лайтбокса (WebP ≤PREVIEW_MAX_PX).

    Возвращает ключ превью или None. None — при любой ошибке (как
    `generate_image_thumbnail`: генерация НЕ должна ронять подтверждение загрузки), а
    также когда дериват вышел НЕ легче оригинала: у маленькой картинки ресайза не
    происходит, и WebP может оказаться тяжелее исходника — хранить и отдавать такой
    объект бессмысленно, пусть клиент берёт оригинал. Тяжёлая (сеть + декодирование),
    поэтому вызывать через run_in_threadpool.
    """
    try:
        client = _server_client()
        obj = client.get_object(Bucket=bucket, Key=key)
        raw = obj["Body"].read()
        webp = _encode_webp_thumbnail(raw, PREVIEW_MAX_PX, PREVIEW_QUALITY)
        if len(webp) >= len(raw):
            return None
        preview_key = build_preview_key(key)
        client.put_object(
            Bucket=bucket, Key=preview_key, Body=webp, ContentType="image/webp"
        )
        return preview_key
    except Exception:
        logger.warning("preview generation failed for %s/%s", bucket, key, exc_info=True)
        return None


def read_image_dimensions(bucket: str, key: str) -> tuple[int, int] | None:
    """Best-effort размеры картинки: тянем оригинал из MinIO, читаем через Pillow.

    Для бэкфилла легаси-строк (`backfill_image_dims.py`), у которых `width/height`
    не пришли от клиента. Возвращает `(width, height)` или `None` при любой ошибке
    (битый файл, объекта нет в хранилище) — как `generate_image_thumbnail`, не должно
    ронять прогон. Вызывать через run_in_threadpool (сеть + декодирование).
    """
    from PIL import Image  # локальный импорт: Pillow нужен только тут

    try:
        client = _server_client()
        obj = client.get_object(Bucket=bucket, Key=key)
        with Image.open(BytesIO(obj["Body"].read())) as img:
            width, height = img.size
        return width, height
    except Exception:
        logger.warning("dims read failed for %s/%s", bucket, key, exc_info=True)
        return None


def generate_video_poster(bucket: str, key: str) -> tuple[str | None, int | None]:
    """Постер-кадр + длительность для видео, залитого без клиентского постера (ffmpeg).

    Возвращает `(thumb_key | None, duration_seconds | None)`. Best-effort: любая ошибка
    (нет ffmpeg, битый файл, объекта нет) → `(None, None)`, ничего не роняем.

    ВНИМАНИЕ: тянет видеофайл на бэкенд — это против принципа «байты видео мимо FastAPI»
    (CLAUDE.md п.7). Отсюда — только офлайн-бэкфилл старых записей (постер новых видео
    снимает клиент при загрузке), НЕ горячий путь. Вызывать через run_in_threadpool.
    """
    import os
    import subprocess
    import tempfile

    tmp_path: str | None = None
    try:
        client = _server_client()
        obj = client.get_object(Bucket=bucket, Key=key)
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tmp:
            tmp_path = tmp.name
            for chunk in obj["Body"].iter_chunks(1024 * 1024):
                tmp.write(chunk)

        duration = _ffprobe_duration(tmp_path)
        # Кадр берём на 1-й секунде (первый кадр часто чёрный/интро); для совсем коротких
        # клипов — с нуля. `-ss` до `-i` = быстрый seek по ключевым кадрам.
        seek = "0" if duration is not None and duration < 2 else "1"
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", seek, "-i", tmp_path,
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
            capture_output=True, timeout=120,
        )
        if proc.returncode != 0 or not proc.stdout:
            logger.warning(
                "ffmpeg poster failed for %s/%s: %s",
                bucket, key, proc.stderr[:500].decode("utf-8", "replace"),
            )
            return None, duration

        webp = _encode_webp_thumbnail(proc.stdout)
        thumb_key = build_thumb_key(key)
        client.put_object(
            Bucket=bucket, Key=thumb_key, Body=webp, ContentType="image/webp"
        )
        return thumb_key, duration
    except Exception:
        logger.warning("video poster generation failed for %s/%s", bucket, key, exc_info=True)
        return None, None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _ffprobe_duration(path: str) -> int | None:
    """Длительность видео в секундах через ffprobe (округлённо) или None при ошибке."""
    import subprocess

    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        val = out.stdout.strip()
        return round(float(val)) if val else None
    except Exception:
        return None


def stat_object(bucket: str, key: str) -> int | None:
    """Реальный размер объекта в MinIO (байты) или None, если объекта нет.

    Сетевой вызов (boto3 синхронный) — в эндпоинте оборачивать в run_in_threadpool.
    """
    try:
        head = _server_client().head_object(Bucket=bucket, Key=key)
    except ClientError:
        return None
    size: int = head["ContentLength"]
    return size


async def assert_media_access(
    session: AsyncSession, asset: MediaAsset, user: User
) -> None:
    """Доступ к чтению ассета (авторизация на каждом запросе, п.1).

    Разрешаем, если юзер его загрузил, либо ассет прикреплён к живому сообщению в
    комнате, к которой у юзера есть доступ, либо привязан к опубликованному
    материалу базы знаний (его медиа видит любой участник). Иначе — 403.
    """
    if asset.created_by == user.id:
        return

    # Потоки базы знаний юзера: свой + мост члена клуба (ARG-169).
    kb_intakes = await kb_intake_ids(session, user)
    selected = session.info.get("expedition_intake_id")
    # Медиа опубликованного материала базы знаний доступно любому участнику (§4.9),
    # с двойным фильтром поток+тариф (ARG-96) — тем же, что и assert_kb_item_visible.
    kb_items = (
        await session.execute(
            select(KbItem)
            .join(KbItemMedia, KbItemMedia.kb_item_id == KbItem.id)
            .where(KbItemMedia.media_asset_id == asset.id)
            .distinct()
        )
    ).scalars().all()
    for kb_item in kb_items:
        if user.role == "admin":
            if selected is None or kb_item.intake_id in (None, selected):
                return
            continue
        if not kb_item.published:
            continue
        if kb_item.intake_id is not None and kb_item.intake_id not in kb_intakes:
            continue
        if await plan_visible(
            session, KbItemPlan.plan_id, KbItemPlan.kb_item_id, kb_item.id, user.plan_id
        ):
            return

    # Медиа задач (условие задачи ИЛИ сдача): доступно тому, кто видит саму задачу
    # (common → любой активный участник; individual → адресат/админ). Импорт
    # локальный — избегаем цикла (services.tasks не должен тянуть services.media на
    # уровне модуля).
    from app.models.task import (
        Task,
        TaskAssignment,
        TaskMedia,
        TaskPlan,
        TaskSubmission,
        TaskSubmissionMedia,
    )
    from app.services.expedition_scope import task_in_expedition
    from app.services.tasks import is_published

    async def _visible_task(task: Task) -> bool:
        """Видит ли юзер задачу: common → любой (с двойным фильтром поток+тариф,
        ARG-96, тем же, что и assert_task_visible); иначе админ/адресат.

        У pair и stream назначение заведено на каждого участника, поэтому проверка
        по task_assignments покрывает и их — отдельной ветки не нужно. Отложенная
        публикация (база заданий) гейтит ВСЕ типы — запланированная задача не
        отдаёт ни своё медиа условия, ни медиа сдачи раньше publish_at.
        """
        if user.role == "admin":
            return selected is None or await session.scalar(
                select(Task.id).where(Task.id == task.id, task_in_expedition(selected))
            ) is not None
        if not is_published(task):
            return False
        if task.type in ("common", "structure"):
            if not intake_visible(task.intake_id, user):
                return False
            return await plan_visible(
                session, TaskPlan.plan_id, TaskPlan.task_id, task.id, user.plan_id
            )
        assignee = await session.scalar(
            select(TaskAssignment.id).where(
                TaskAssignment.task_id == task.id,
                TaskAssignment.user_id == user.id,
            )
        )
        return assignee is not None

    # Медиа условия задачи (task_media).
    attached_task_rows = await session.execute(
        select(Task)
        .join(TaskMedia, TaskMedia.task_id == Task.id)
        .where(
            TaskMedia.media_asset_id == asset.id,
            Task.deleted_at.is_(None),
        )
        .distinct()
    )
    for task in attached_task_rows.scalars().all():
        if await _visible_task(task):
            return

    # Медиа сдачи задачи (task_submission_media).
    task_rows = await session.execute(
        select(Task)
        .join(TaskAssignment, TaskAssignment.task_id == Task.id)
        .join(TaskSubmission, TaskSubmission.assignment_id == TaskAssignment.id)
        .join(
            TaskSubmissionMedia,
            TaskSubmissionMedia.submission_id == TaskSubmission.id,
        )
        .where(
            TaskSubmissionMedia.media_asset_id == asset.id,
            Task.deleted_at.is_(None),
        )
        .distinct()
    )
    for task in task_rows.scalars().all():
        if await _visible_task(task):
            return

    room_ids = (
        (
            await session.execute(
                select(Message.room_id)
                .join(
                    MessageAttachment, MessageAttachment.message_id == Message.id
                )
                .where(
                    MessageAttachment.media_asset_id == asset.id,
                    Message.deleted_at.is_(None),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    for room_id in room_ids:
        try:
            room = await load_room(session, room_id)
            await assert_room_access(session, room, user)
            return
        except HTTPException:
            continue

    # Плейлист (docs/FILES.md «Плейлист»): свой ACL нет, доступ читается через
    # носителя (сообщение/задача/материал КБ), к которому плейлист прикреплён —
    # тем же путём, что и обычное вложение того же носителя выше. Ассет может быть
    # треком ИЛИ обложкой плейлиста.
    playlist_ids = set(
        (
            await session.execute(
                select(PlaylistTrack.playlist_id).where(
                    PlaylistTrack.media_asset_id == asset.id
                )
            )
        ).scalars().all()
    ) | set(
        (
            await session.execute(
                select(Playlist.id).where(Playlist.cover_media_id == asset.id)
            )
        ).scalars().all()
    )
    if playlist_ids:
        for kb_item in (
            (
                await session.execute(
                    select(KbItem).where(KbItem.playlist_id.in_(playlist_ids))
                )
            )
            .scalars()
            .all()
        ):
            if user.role == "admin":
                if selected is None or kb_item.intake_id in (None, selected):
                    return
                continue
            if not kb_item.published:
                continue
            if kb_item.intake_id is not None and kb_item.intake_id not in kb_intakes:
                continue
            if await plan_visible(
                session, KbItemPlan.plan_id, KbItemPlan.kb_item_id, kb_item.id, user.plan_id
            ):
                return

        for task in (
            (
                await session.execute(
                    select(Task).where(
                        Task.playlist_id.in_(playlist_ids), Task.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        ):
            if await _visible_task(task):
                return

        playlist_room_ids = (
            (
                await session.execute(
                    select(Message.room_id).where(
                        Message.playlist_id.in_(playlist_ids),
                        Message.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        for room_id in playlist_room_ids:
            try:
                room = await load_room(session, room_id)
                await assert_room_access(session, room, user)
                return
            except HTTPException:
                continue

    raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this media asset")


async def presign_asset_urls(
    session: AsyncSession, asset_ids: set[int]
) -> dict[int, str]:
    """`{asset_id: presigned-GET}` батчем для аватаров/обложек/стикеров.

    Подписывает `thumb_key` (≤1024px WebP), когда он есть — эти объекты видны в
    аватарках, обложках комнат/дневников и стикерах, где оригинал (до нескольких МБ)
    не даёт видимого выигрыша в качестве. При `thumb_key IS NULL` откат на оригинал
    (`storage_key`), картинка не пропадает.

    Подпись локальна (без сети) — N+1 по сети не создаёт. Картинки аватаров/стикеров
    видны любому активному участнику, поэтому подписываем без `assert_media_access`
    (вызывающие эндпоинты и так под аутентификацией).
    """
    if not asset_ids:
        return {}
    rows = await session.execute(
        select(
            MediaAsset.id, MediaAsset.bucket, MediaAsset.storage_key, MediaAsset.thumb_key
        ).where(MediaAsset.id.in_(asset_ids))
    )
    return {
        asset_id: presigned_get_url(bucket, thumb_key or storage_key)
        for asset_id, bucket, storage_key, thumb_key in rows.all()
    }


def serving_key(asset: MediaAsset) -> str:
    """Какой объект отдаём под `url`. Видео/аудио с готовым транскодом — вариант; картинка
    с заполненным `variant_key` — тоже вариант (конвертированный из HEIC/HEIF на confirm,
    синхронно, см. `generate_image_variant` и ARG-143); всё остальное (не video/audio/image,
    транскод не готов/провалился/легаси, обычная картинка без варианта) — оригинал. Так
    stale-клиент и упавший транскод/конвертация всё равно получают воспроизводимый/
    отображаемый оригинал (docs/FILES.md «Транскод видео»/«Транскод аудио»/«Thumbnails»,
    rollout с blue-green)."""
    if asset.kind == "image" and asset.variant_key:
        return asset.variant_key
    if (
        asset.kind in ("video", "audio")
        and asset.transcode_status == "done"
        and asset.variant_key
    ):
        return asset.variant_key
    return asset.storage_key


def attachment_download_name(asset: MediaAsset) -> str | None:
    """`download_name` для `presigned_get_url` — файлы (pdf/doc/zip) форсят скачивание,
    картинки/видео остаются инлайн. Один источник истины: значение входит в подпись
    URL, расхождение между вызывающими развело бы один объект по двум кэш-записям."""
    if asset.kind != "file":
        return None
    return asset.storage_key.rsplit("/", 1)[-1]


def build_attachment_out(asset: MediaAsset) -> AttachmentOut:
    """Вложение с готовыми presigned-URL (отдаваемый объект + превью). Подпись локальна.

    Для видео `url` ведёт на транскод-вариант, когда он готов (transcode_status='done'),
    иначе на оригинал; `transcode_status` уходит клиенту, чтобы рисовать processing/failed.
    У картинок дополнительно `preview_url` (средний дериват для лайтбокса, если он есть);
    `url` при этом остаётся оригиналом — он нужен для скачивания.
    """
    url = presigned_get_url(
        asset.bucket, serving_key(asset), download_name=attachment_download_name(asset)
    )
    thumb_url = (
        presigned_get_url(asset.bucket, asset.thumb_key) if asset.thumb_key else None
    )
    preview_url = (
        presigned_get_url(asset.bucket, asset.preview_key) if asset.preview_key else None
    )
    return AttachmentOut(
        asset_id=asset.id,
        url=url,
        thumb_url=thumb_url,
        preview_url=preview_url,
        kind=asset.kind,
        mime_type=asset.mime_type,
        size=asset.size,
        width=asset.width,
        height=asset.height,
        duration=asset.duration,
        transcode_status=asset.transcode_status,
    )


async def can_access_playlist(
    session: AsyncSession, playlist: Playlist, user: User
) -> bool:
    """Видит ли юзер этот плейлист (и, значит, может ли прикрепить его к своему
    носителю — пикер «выбрать существующий», docs/FILES.md «Плейлист»).

    Свой — всегда. Чужой — только если есть доступ к его трекам, то есть плейлист
    уже прикреплён к носителю, который юзер и так видит. Считаем тем же
    `assert_media_access` по первому треку, что и обычное чтение медиа: одна
    точка истины. Раньше прикрепить можно было ТОЛЬКО свой плейлист; область
    расширена сознательно, но не до «любой на платформе» — иначе музыка из чужой
    лички утекала бы в общий чат в обход авторизации носителя (IDOR, угроза №1).
    """
    if playlist.created_by == user.id:
        return True
    first = await session.scalar(
        select(PlaylistTrack.media_asset_id)
        .where(PlaylistTrack.playlist_id == playlist.id)
        .order_by(PlaylistTrack.position)
        .limit(1)
    )
    if first is None:
        return False
    asset = await session.get(MediaAsset, first)
    if asset is None:
        return False
    try:
        await assert_media_access(session, asset, user)
    except HTTPException:
        return False
    return True


async def load_attachable_playlist(
    session: AsyncSession, playlist_id: int, user: User
) -> Playlist:
    """Плейлист, который юзеру разрешено прикрепить к носителю, иначе 404.

    404, а не 403: чужой недоступный плейлист для юзера не существует — та же
    семантика, что у недоступного media_asset_id (см. `can_access_playlist`).
    """
    playlist = await session.get(Playlist, playlist_id)
    if playlist is None or not await can_access_playlist(session, playlist, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Playlist not found")
    return playlist


async def build_playlist_out(session: AsyncSession, playlist: Playlist) -> PlaylistOut:
    return (await _build_playlist_outputs(session, [playlist]))[playlist.id]


async def _build_playlist_outputs(
    session: AsyncSession, playlists: Sequence[Playlist]
) -> dict[int, PlaylistOut]:
    """Загрузить треки и их медиа вместе с обложками для всех плейлистов."""
    if not playlists:
        return {}

    tracks = await session.scalars(
        select(PlaylistTrack)
        .where(PlaylistTrack.playlist_id.in_([playlist.id for playlist in playlists]))
        .order_by(PlaylistTrack.playlist_id, PlaylistTrack.position)
    )
    tracks_by_playlist: dict[int, list[PlaylistTrack]] = {}
    asset_ids = {
        playlist.cover_media_id for playlist in playlists if playlist.cover_media_id is not None
    }
    for track in tracks:
        tracks_by_playlist.setdefault(track.playlist_id, []).append(track)
        asset_ids.add(track.media_asset_id)

    assets_by_id: dict[int, MediaAsset] = {}
    if asset_ids:
        assets = await session.scalars(select(MediaAsset).where(MediaAsset.id.in_(asset_ids)))
        assets_by_id = {asset.id: asset for asset in assets}
    return {
        playlist.id: _playlist_out(playlist, tracks_by_playlist.get(playlist.id, []), assets_by_id)
        for playlist in playlists
    }


def _playlist_out(
    playlist: Playlist, tracks: list[PlaylistTrack], assets_by_id: dict[int, MediaAsset]
) -> PlaylistOut:
    cover_url = None
    if playlist.cover_media_id is not None and playlist.cover_media_id in assets_by_id:
        cover_asset = assets_by_id[playlist.cover_media_id]
        cover_url = presigned_get_url(
            cover_asset.bucket, cover_asset.thumb_key or cover_asset.storage_key
        )

    track_outs: list[PlaylistTrackOut] = []
    for track in tracks:
        asset = assets_by_id.get(track.media_asset_id)
        if asset is None:
            # Ассет мягко исчез (не должно случаться — media_assets не удаляются),
            # трек молча пропускаем, а не роняем весь плейлист 500-й.
            continue
        track_outs.append(
            PlaylistTrackOut(
                id=track.id,
                asset_id=asset.id,
                position=track.position,
                title=track.title,
                artist=track.artist,
                duration=track.duration if track.duration is not None else asset.duration,
                url=presigned_get_url(
                    asset.bucket,
                    serving_key(asset),
                    download_name=attachment_download_name(asset),
                ),
                mime_type=asset.mime_type,
                size=asset.size,
            )
        )

    return PlaylistOut(
        id=playlist.id,
        title=playlist.title,
        cover_url=cover_url,
        created_by=playlist.created_by,
        created_at=playlist.created_at,
        tracks=track_outs,
    )


async def resolve_playlists(
    session: AsyncSession, playlist_ids: list[int]
) -> dict[int, PlaylistOut]:
    """`{playlist_id: PlaylistOut}` батчем — зеркало `resolve_attachments`, для
    вставки в payload сообщения/задачи/материала КБ. Доступ гейтится носителем на
    уровне вызывающего эндпоинта (кто читает носителя — читает и его плейлист)."""
    if not playlist_ids:
        return {}
    playlists = (
        (
            await session.execute(
                select(Playlist).where(Playlist.id.in_(playlist_ids))
            )
        )
        .scalars()
        .all()
    )
    return await _build_playlist_outputs(session, playlists)


async def create_playlist(
    session: AsyncSession,
    user: User,
    title: str,
    cover_media_id: int | None,
    tracks: list[tuple[int, str, str | None, int | None]],
) -> Playlist:
    """Создаёт плейлист + треки. `tracks` — `(media_asset_id, title, artist,
    duration)` в порядке прикрепления (позиция = индекс в списке, docs/FILES.md
    «Плейлист»). Все переданные ассеты должны существовать и быть `kind='audio'`
    (обложка — отдельно, `kind='image'`); иначе 404/400. Плейлист сам по себе не
    прикреплён ни к чему — следующий запрос (отправка сообщения / создание
    задачи / материала КБ) проставит `playlist_id` на носителе.
    """
    asset_ids = [t[0] for t in tracks]
    rows = await session.execute(
        select(MediaAsset).where(MediaAsset.id.in_(asset_ids))
    )
    assets_by_id = {a.id: a for a in rows.scalars().all()}
    if set(assets_by_id) != set(asset_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
    for asset_id in asset_ids:
        if assets_by_id[asset_id].kind != "audio":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Asset {asset_id} is not an audio file",
            )

    if cover_media_id is not None:
        cover_asset = await session.get(MediaAsset, cover_media_id)
        if cover_asset is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Cover media not found")
        if cover_asset.kind != "image":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Cover must be an image"
            )

    playlist = Playlist(
        title=title, cover_media_id=cover_media_id, created_by=user.id
    )
    session.add(playlist)
    await session.flush()

    for position, (media_asset_id, track_title, artist, duration) in enumerate(tracks):
        session.add(
            PlaylistTrack(
                playlist_id=playlist.id,
                media_asset_id=media_asset_id,
                position=position,
                title=track_title,
                artist=artist,
                duration=duration,
            )
        )
    await session.flush()
    await session.refresh(playlist)
    return playlist


async def assert_playlist_editor(
    session: AsyncSession, playlist_id: int, user: User
) -> Playlist:
    """Плейлист существует и правку может сделать `user` — иначе 404/403. Правка
    (переименование/обложка/удаление трека) доступна автору ИЛИ любому админу
    (ARG-139, отзыв после ревью — расширено с «только автор»: админ модерирует
    контент платформы так же, как чужие сообщения/задачи). Носитель тут не
    смотрим: право на правку — авторство плейлиста или роль, а не видимость его
    карьера (см. docs/FILES.md «Плейлист»)."""
    playlist = await session.get(Playlist, playlist_id)
    if playlist is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Playlist not found")
    if playlist.created_by != user.id and user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your playlist")
    return playlist


async def rename_playlist(session: AsyncSession, playlist: Playlist, title: str) -> None:
    """Переименование (ARG-139, отзыв после ревью). Состав/порядок треков
    остаётся снимком на момент прикрепления."""
    playlist.title = title
    await session.flush()


async def set_playlist_cover(
    session: AsyncSession, playlist: Playlist, cover_media_id: int | None
) -> None:
    """Одна обложка на ВЕСЬ плейлист (не per-track) — заменяет обложку, снятую
    при создании из ID3 первого трека, либо задаёт её впервые (ARG-139, отзыв
    после ревью). `None` — очистить, вернуться к заглушке дизайн-системы."""
    if cover_media_id is not None:
        cover_asset = await session.get(MediaAsset, cover_media_id)
        if cover_asset is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Cover media not found")
        if cover_asset.kind != "image":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Cover must be an image")
    playlist.cover_media_id = cover_media_id
    await session.flush()


async def remove_playlist_track(
    session: AsyncSession, playlist: Playlist, track_id: int
) -> None:
    """Убрать один трек. Плейлист не может остаться пустым — минимум один трек;
    удалить последний означает удалить сам носитель (сообщение/задачу/материал),
    а не плейлист по отдельности (у него нет самостоятельного жизненного цикла)."""
    track = await session.get(PlaylistTrack, track_id)
    if track is None or track.playlist_id != playlist.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Track not found")
    count = await session.scalar(
        select(func.count())
        .select_from(PlaylistTrack)
        .where(PlaylistTrack.playlist_id == playlist.id)
    )
    if count is not None and count <= 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Playlist must keep at least one track — delete its carrier instead",
        )
    await session.delete(track)
    await session.flush()


async def resolve_attachments(
    session: AsyncSession, message_ids: list[int]
) -> dict[int, list[AttachmentOut]]:
    """`{message_id: [AttachmentOut, ...]}` батчем — без N+1 по сети и по БД.

    Два запроса на всю ленту: связи message↔asset и сами ассеты. Подпись presigned
    локальна. Доступ гейтится комнатой на уровне вызывающего эндпоинта (кто читает
    сообщение — читает и вложения), поэтому per-asset проверка тут не нужна.
    """
    if not message_ids:
        return {}
    rows = await session.execute(
        select(MessageAttachment.message_id, MessageAttachment.media_asset_id)
        .where(MessageAttachment.message_id.in_(message_ids))
        .order_by(MessageAttachment.media_asset_id)
    )
    per_message: dict[int, list[int]] = {}
    all_ids: set[int] = set()
    for message_id, asset_id in rows.all():
        per_message.setdefault(message_id, []).append(asset_id)
        all_ids.add(asset_id)
    if not all_ids:
        return {}
    assets = (
        (await session.execute(select(MediaAsset).where(MediaAsset.id.in_(all_ids))))
        .scalars()
        .all()
    )
    out_by_id = {asset.id: build_attachment_out(asset) for asset in assets}
    return {
        message_id: [out_by_id[aid] for aid in asset_ids if aid in out_by_id]
        for message_id, asset_ids in per_message.items()
    }


async def message_targets_for_asset(
    session: AsyncSession, asset_id: int
) -> list[tuple[int, int]]:
    """`[(room_id, message_id), ...]` — все живые сообщения чата, к которым прикреплён
    ассет (одно видео может попасть в несколько через repost). Нужно транскод-воркеру,
    чтобы разослать WS-событие `attachment.updated` в нужные комнаты. Задачи/БЗ сюда не
    попадают — у них нет room-канала; там вариант подхватится при следующем чтении."""
    rows = await session.execute(
        select(Message.room_id, Message.id)
        .join(MessageAttachment, MessageAttachment.message_id == Message.id)
        .where(
            MessageAttachment.media_asset_id == asset_id,
            Message.deleted_at.is_(None),
        )
    )
    return [(room_id, message_id) for room_id, message_id in rows.all()]


async def resolve_submission_attachments(
    session: AsyncSession, submission_ids: list[int]
) -> dict[int, list[AttachmentOut]]:
    """`{submission_id: [AttachmentOut, ...]}` батчем — зеркало resolve_attachments,
    но по связи task_submission_media. Доступ гейтится видимостью задачи на уровне
    вызывающего эндпоинта (кто видит сдачу — видит её вложения).
    """
    from app.models.task import TaskSubmissionMedia

    if not submission_ids:
        return {}
    rows = await session.execute(
        select(
            TaskSubmissionMedia.submission_id, TaskSubmissionMedia.media_asset_id
        )
        .where(TaskSubmissionMedia.submission_id.in_(submission_ids))
        .order_by(TaskSubmissionMedia.media_asset_id)
    )
    per_submission: dict[int, list[int]] = {}
    all_ids: set[int] = set()
    for submission_id, asset_id in rows.all():
        per_submission.setdefault(submission_id, []).append(asset_id)
        all_ids.add(asset_id)
    if not all_ids:
        return {}
    assets = (
        (await session.execute(select(MediaAsset).where(MediaAsset.id.in_(all_ids))))
        .scalars()
        .all()
    )
    out_by_id = {asset.id: build_attachment_out(asset) for asset in assets}
    return {
        submission_id: [out_by_id[aid] for aid in asset_ids if aid in out_by_id]
        for submission_id, asset_ids in per_submission.items()
    }


async def resolve_task_attachments(
    session: AsyncSession, task_ids: list[int]
) -> dict[int, list[AttachmentOut]]:
    """`{task_id: [AttachmentOut, ...]}` батчем — зеркало resolve_submission_attachments,
    но по связи task_media (медиа самого условия задачи). Доступ гейтится видимостью
    задачи на уровне вызывающего эндпоинта (кто видит задачу — видит её медиа).
    """
    from app.models.task import TaskMedia

    if not task_ids:
        return {}
    rows = await session.execute(
        select(TaskMedia.task_id, TaskMedia.media_asset_id)
        .where(TaskMedia.task_id.in_(task_ids))
        .order_by(TaskMedia.media_asset_id)
    )
    per_task: dict[int, list[int]] = {}
    all_ids: set[int] = set()
    for task_id, asset_id in rows.all():
        per_task.setdefault(task_id, []).append(asset_id)
        all_ids.add(asset_id)
    if not all_ids:
        return {}
    assets = (
        (await session.execute(select(MediaAsset).where(MediaAsset.id.in_(all_ids))))
        .scalars()
        .all()
    )
    out_by_id = {asset.id: build_attachment_out(asset) for asset in assets}
    return {
        task_id: [out_by_id[aid] for aid in asset_ids if aid in out_by_id]
        for task_id, asset_ids in per_task.items()
    }
