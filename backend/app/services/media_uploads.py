"""Выдача билета и подтверждение прямой загрузки в MinIO."""
import json
from time import perf_counter
from typing import TypedDict

from fastapi import HTTPException, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.metrics import log_media_metric, record_step
from app.core.redis import redis_client
from app.db.session import after_commit
from app.models.media import MediaAsset
from app.schemas.media import ConfirmRequest, UploadRequest, UploadTicket
from app.services.media import (
    PRESIGN_EXPIRES,
    build_storage_key,
    generate_image_preview,
    generate_image_thumbnail,
    generate_image_variant,
    presigned_put_url,
    stat_object,
)
from app.services.ratelimit import enforce_rate_limit
from app.services.transcode_queue import enqueue as enqueue_transcode

# Разрешённые типы по виду медиа (§6.4): имя/тип клиента не считаем доверенными.
_ALLOWED_FILE_MIME = {
    "application/pdf",
    "application/zip",
    "text/plain",
    # Markdown — используется читалкой глав в базе знаний (см. KB.md).
    # Разные ОС/браузеры отдают разный тип для .md, поэтому оба варианта.
    "text/markdown",
    "text/x-markdown",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _validate_content_type(kind: str, content_type: str) -> None:
    ok = (
        (kind == "image" and content_type.startswith("image/"))
        or (kind == "video" and content_type.startswith("video/"))
        or (kind == "audio" and content_type.startswith("audio/"))
        or (kind == "file" and content_type in _ALLOWED_FILE_MIME)
    )
    if not ok:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"content_type {content_type!r} not allowed for kind {kind!r}",
        )


def _max_bytes_for(kind: str) -> int:
    """Потолок размера по виду медиа: у голосовых свой низкий лимит (§6.4)."""
    if kind == "audio":
        return settings.media_max_audio_bytes
    return settings.media_max_upload_bytes


def _intent_key(storage_key: str) -> str:
    return f"media:upload:{storage_key}"


class _UploadIntent(TypedDict):
    kind: str
    mime_type: str
    max_size: int
    user_id: int


async def request_upload(*, user_id: int, request: UploadRequest) -> UploadTicket:
    """Проверить тип и размер, сохранить намерение и выдать presigned-PUT."""
    await enforce_rate_limit(
        f"rl:upload:{user_id}", settings.rate_limit_upload_per_minute
    )
    _validate_content_type(request.kind, request.content_type)
    max_size = _max_bytes_for(request.kind)
    if request.size > max_size:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"File too large (max {max_size} bytes)",
        )

    bucket = settings.minio_bucket_media
    storage_key = build_storage_key(request.content_type)
    intent: _UploadIntent = {
        "kind": request.kind,
        "mime_type": request.content_type,
        "max_size": max_size,
        "user_id": user_id,
    }
    await redis_client.set(
        _intent_key(storage_key), json.dumps(intent), ex=PRESIGN_EXPIRES
    )

    upload_url = presigned_put_url(bucket, storage_key, request.content_type)
    return UploadTicket(
        upload_url=upload_url,
        bucket=bucket,
        storage_key=storage_key,
        expires_in=PRESIGN_EXPIRES,
    )


async def confirm_upload(
    session: AsyncSession, *, user_id: int, request: ConfirmRequest
) -> MediaAsset:
    """Подтвердить загрузку внутри транзакции вызывающей стороны."""
    intent = await _load_owned_intent(request.storage_key, user_id)
    bucket = settings.minio_bucket_media
    size, stat_ms = await _check_uploaded_object(bucket, request.storage_key, intent["max_size"])
    asset = await _create_asset(
        session, user_id=user_id, request=request, intent=intent, bucket=bucket, size=size
    )
    thumb_ms = await _apply_previews(session, asset, request.thumb_storage_key)
    _register_transcode(session, asset)
    await _finish_upload(asset, stat_ms=stat_ms, thumb_ms=thumb_ms)
    return asset


async def _load_owned_intent(storage_key: str, user_id: int) -> _UploadIntent:
    raw = await redis_client.get(_intent_key(storage_key))
    if raw is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown or expired upload")
    intent: _UploadIntent = json.loads(raw)
    if intent["user_id"] != user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your upload")
    return intent


async def _check_uploaded_object(
    bucket: str, storage_key: str, max_size: int
) -> tuple[int, float]:
    # Тайминг: клиент ждёт confirm целиком, а внутри — сетевой head_object и (для
    # картинок) синхронная генерация превью. Меряем шаги отдельно, чтобы видеть,
    # что из них — узкое место «долгой отправки» (docs/FILES.md «Сбор метрик»).
    started_at = perf_counter()
    size = await run_in_threadpool(stat_object, bucket, storage_key)
    stat_ms = (perf_counter() - started_at) * 1000
    if size is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Object not found in storage")
    if size > max_size:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Uploaded file exceeds limit")
    return size, stat_ms


async def _create_asset(
    session: AsyncSession,
    *,
    user_id: int,
    request: ConfirmRequest,
    intent: _UploadIntent,
    bucket: str,
    size: int,
) -> MediaAsset:
    asset = MediaAsset(
        bucket=bucket,
        storage_key=request.storage_key,
        kind=intent["kind"],
        mime_type=intent["mime_type"],
        size=size,
        width=request.width,
        height=request.height,
        duration=request.duration,
        # Видео/аудио уходят в фоновый транскод (видео → H.264 720p+faststart, аудио →
        # AAC/M4A ради совместимости с iOS). Помечаем 'processing' сразу: у видео это
        # даёт клиенту спиннер/постер, у аудио — просто отдаём оригинал молча, пока
        # вариант не готов (serving_key откатывается на storage_key). По готовности
        # воркер сменит на 'done' и пришлёт WS-событие. Оригинал заливается как есть —
        # никакого сжатия в браузере (docs/FILES.md).
        transcode_status="processing" if intent["kind"] in ("video", "audio") else None,
        created_by=user_id,
    )
    session.add(asset)
    await session.flush()
    await session.refresh(asset)
    return asset


async def _apply_previews(
    session: AsyncSession, asset: MediaAsset, thumb_storage_key: str | None
) -> float:
    # Превью, чтобы лента отдавала лёгкий thumbnail, а не оригинал. Best-effort —
    # неудача превью не должна ронять подтверждение загрузки:
    #  - картинки: сервер сам тянет оригинал из MinIO и ужимает;
    #  - видео: постер-кадр снял клиент при загрузке и залил отдельным объектом,
    #    сервер лишь проверяет намерение и подхватывает его ключ (тянуть видео на
    #    бэкенд ради одного кадра дорого и против принципа «байты мимо FastAPI»).
    thumb_key: str | None = None
    preview_key: str | None = None
    thumb_ms = 0.0
    if asset.kind == "image":
        started_at = perf_counter()
        thumb_key = await run_in_threadpool(
            generate_image_thumbnail, asset.bucket, asset.storage_key, asset.mime_type
        )
        # Средний дериват для лайтбокса — чтобы полноэкранный просмотр не тянул
        # оригинал (docs/FILES.md «Превью для лайтбокса»). Так же best-effort: None
        # (ошибка или дериват не легче исходника) просто оставляет оригинал.
        preview_key = await run_in_threadpool(
            generate_image_preview, asset.bucket, asset.storage_key, asset.mime_type
        )
        # Оригинал сам по себе может оказаться HEIC/HEIF под видом image/jpeg (iPhone,
        # ARG-143) — такое не рендерится ни в одном браузере кроме Safari/iOS. Если
        # это так, конвертируем в JPEG и отдаём его как `url` вместо оригинала
        # (serving_key). Для обычных JPEG/PNG/WebP — no-op, (None, None).
        variant_key, variant_mime = await run_in_threadpool(
            generate_image_variant, asset.bucket, asset.storage_key
        )
        if variant_key is not None:
            asset.variant_key = variant_key
            asset.variant_mime = variant_mime
        thumb_ms = (perf_counter() - started_at) * 1000
    elif asset.kind == "video" and thumb_storage_key:
        thumb_key = await _consume_client_thumbnail(
            asset.created_by, asset.bucket, thumb_storage_key
        )
    if thumb_key is not None:
        asset.thumb_key = thumb_key
    if preview_key is not None:
        asset.preview_key = preview_key
    if thumb_key is not None or preview_key is not None or asset.variant_key is not None:
        await session.flush()
    return thumb_ms


async def _consume_client_thumbnail(
    user_id: int, bucket: str, thumb_storage_key: str
) -> str | None:
    """Проверить и «съесть» постер видео, залитый клиентом отдельным объектом.

    Ключ постера обязан иметь живое намерение загрузки в Redis того же пользователя и
    вида `image` (клиент получал ticket через `/api/media/uploads`, kind=image) — иначе
    thumb_key можно было бы указать на чужой/произвольный объект. Проверяем факт объекта
    в MinIO и гасим намерение (постер не станет отдельным media_assets). None — если
    что-то не сходится: тогда видео просто останется без постера, не роняем подтверждение.
    """
    raw = await redis_client.get(_intent_key(thumb_storage_key))
    if raw is None:
        return None
    intent: _UploadIntent = json.loads(raw)
    if intent["user_id"] != user_id or intent["kind"] != "image":
        return None
    size = await run_in_threadpool(stat_object, bucket, thumb_storage_key)
    if size is None:
        return None
    await redis_client.delete(_intent_key(thumb_storage_key))
    return thumb_storage_key


def _register_transcode(session: AsyncSession, asset: MediaAsset) -> None:
    # Видео/аудио → фоновый транскод. Ставим в очередь ТОЛЬКО после успешного commit
    # (иначе воркер может забрать джобу до того, как строка появится в БД — «нашёл, а
    # её нет»). Клиентский постер (thumb_key выше) даёт видео мгновенное превью, пока
    # вариант готовится; у аудио превью нет — до готовности вариант отдаём оригинал.
    if asset.kind in ("video", "audio"):
        asset_id = asset.id
        after_commit(session, lambda: enqueue_transcode(asset_id))


async def _finish_upload(asset: MediaAsset, *, stat_ms: float, thumb_ms: float) -> None:
    await redis_client.delete(_intent_key(asset.storage_key))

    # Серверная разбивка confirm (best-effort, не роняет ответ): сколько заняли
    # head_object и генерация превью. Копим в те же агрегаты, source="server".
    log_media_metric(
        {
            "op": "upload",
            "kind": asset.kind,
            "source": "server",
            "size": asset.size,
            "steps": {"stat_ms": round(stat_ms), "thumbnail_ms": round(thumb_ms)},
            "user_id": asset.created_by,
        }
    )
    await record_step("upload", asset.kind, "server", "stat", stat_ms)
    if asset.kind == "image":
        await record_step("upload", asset.kind, "server", "thumbnail", thumb_ms)
