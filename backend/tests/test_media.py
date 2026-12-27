"""Тесты медиа: валидация запроса загрузки, подтверждение (намерение + размер из
MinIO), presigned round-trip, авторизация чтения и владение вложением.

Round-trip ходит в реально поднятый MinIO (localhost:9000). Бакеты создаём фикстурой
(lifespan в тестах не запускается).
"""
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import botocore.auth
import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.media import MediaAsset
from app.models.user import User
from app.services.media import (
    PRESIGN_GET_EXPIRES,
    PRESIGN_GET_WINDOW,
    attachment_download_name,
    build_attachment_out,
    ensure_buckets,
    presign_asset_urls,
    presigned_get_url,
)

from .conftest import (
    AddMembership,
    MakeRoom,
    MakeUser,
    auth_headers,
    login,
)


@pytest.fixture(scope="module", autouse=True)
def _buckets() -> None:
    ensure_buckets()


async def _headers(client: AsyncClient, user: User) -> dict[str, str]:
    tokens = await login(client, user.username, "initpass123")
    return auth_headers(tokens["access_token"])


async def _make_asset(
    session: AsyncSession, owner_id: int, *, kind: str = "image"
) -> MediaAsset:
    """Готовый ассет в БД (без реальной загрузки) — для тестов авторизации/владения."""
    asset = MediaAsset(
        bucket="chat-media",
        storage_key=f"test/{owner_id}-{kind}.bin",
        kind=kind,
        mime_type="image/png",
        size=10,
        created_by=owner_id,
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


# --- валидация запроса загрузки --------------------------------------------


async def test_request_upload_validation(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user()
    headers = await _headers(client, user)

    ok = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "image/png", "size": 1234, "kind": "image"},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["upload_url"] and body["storage_key"]

    # Тип не соответствует виду.
    mismatch = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "image/png", "size": 10, "kind": "file"},
    )
    assert mismatch.status_code == 400

    # Слишком большой файл.
    too_big = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "image/png", "size": 10**12, "kind": "image"},
    )
    assert too_big.status_code == 400

    # Markdown (kind=file) разрешён — используется читалкой глав в базе знаний,
    # а ключ объекта получает расширение .md (нужно для распознавания читалкой).
    md = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "text/markdown", "size": 2048, "kind": "file"},
    )
    assert md.status_code == 200, md.text
    assert md.json()["storage_key"].endswith(".md")


async def test_upload_ticket_ttl_survives_slow_mobile_upload(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """presigned-PUT должен жить достаточно долго для медленного мобильного аплинка.

    Регрессия: TTL был 15 мин, и крупное видео на канале ~3–6 Mbps не успевало
    залиться — подпись протухала во время PUT, MinIO рвал с 400/403, отправитель
    терял файл (метрики прода: PUT на 164с/614с/2351с → 400). TTL подняли до часа;
    тот же час живёт Redis-намерение (иначе confirm упрётся в «expired upload»),
    поэтому `expires_in` тикета — прокси для обоих. Порог 30 мин: заведомо больше
    старых 15 мин (тест падал бы до фикса), с запасом ниже часа.
    """
    user = await make_user()
    headers = await _headers(client, user)

    ticket = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "video/mp4", "size": 50_000_000, "kind": "video"},
    )
    assert ticket.status_code == 200, ticket.text
    assert ticket.json()["expires_in"] >= 30 * 60


async def test_confirm_requires_intent_and_owner(
    client: AsyncClient, make_user: MakeUser
) -> None:
    a = await make_user()
    b = await make_user()

    # Нет намерения для такого ключа.
    unknown = await client.post(
        "/api/media/assets",
        headers=await _headers(client, a),
        json={"storage_key": "nope/missing.png"},
    )
    assert unknown.status_code == 400

    # A запросил загрузку, B пытается подтвердить → 403 (чужое намерение).
    ticket = (
        await client.post(
            "/api/media/uploads",
            headers=await _headers(client, a),
            json={"content_type": "image/png", "size": 10, "kind": "image"},
        )
    ).json()
    by_b = await client.post(
        "/api/media/assets",
        headers=await _headers(client, b),
        json={"storage_key": ticket["storage_key"]},
    )
    assert by_b.status_code == 403


async def test_confirm_checks_storage_size_and_consumes_intent_on_success(
    client: AsyncClient, make_user: MakeUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "media_max_upload_bytes", 4)
    headers = await _headers(client, await make_user())
    ticket = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "text/plain", "size": 1, "kind": "file"},
    )
    assert ticket.status_code == 200, ticket.text
    upload = ticket.json()
    body = {"storage_key": upload["storage_key"]}

    missing = await client.post("/api/media/assets", headers=headers, json=body)
    assert missing.status_code == 400
    assert missing.json()["detail"] == "Object not found in storage"

    async with httpx.AsyncClient() as real:
        put = await real.put(
            upload["upload_url"], content=b"12345", headers={"Content-Type": "text/plain"}
        )
        assert put.status_code == 200, put.text
        oversized = await client.post("/api/media/assets", headers=headers, json=body)
        assert oversized.status_code == 400
        assert oversized.json()["detail"] == "Uploaded file exceeds limit"

        put = await real.put(
            upload["upload_url"], content=b"1234", headers={"Content-Type": "text/plain"}
        )
        assert put.status_code == 200, put.text

    confirmed = await client.post("/api/media/assets", headers=headers, json=body)
    assert confirmed.status_code == 201, confirmed.text
    assert confirmed.json()["size"] == 4

    repeated = await client.post("/api/media/assets", headers=headers, json=body)
    assert repeated.status_code == 400
    assert repeated.json()["detail"] == "Unknown or expired upload"


# --- голосовые сообщения (audio) -------------------------------------------


async def test_audio_upload_validation(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user()
    headers = await _headers(client, user)

    # audio-тип принимается для kind=audio.
    ok = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "audio/webm", "size": 4096, "kind": "audio"},
    )
    assert ok.status_code == 200, ok.text

    # Не-audio тип под kind=audio отклоняется.
    mismatch = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "video/mp4", "size": 4096, "kind": "audio"},
    )
    assert mismatch.status_code == 400

    # Крупное аудио проходит: аудиоматериалы (лекции/записи) легитимно большие,
    # аудиолимит поднят достаточно высоко, чтобы они не упирались в потолок.
    big_audio = await client.post(
        "/api/media/uploads",
        headers=headers,
        json={"content_type": "audio/webm", "size": 100 * 1024 * 1024, "kind": "audio"},
    )
    assert big_audio.status_code == 200, big_audio.text


async def test_media_url_reports_kind_and_duration(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    """GET /api/media/{id} отдаёт авторитетный kind и duration (для плеера)."""
    owner = await make_user()
    asset = MediaAsset(
        bucket="chat-media",
        storage_key=f"test/{owner.id}-voice.webm",
        kind="audio",
        mime_type="audio/webm",
        size=2048,
        duration=7,
        created_by=owner.id,
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)

    resp = await client.get(
        f"/api/media/{asset.id}", headers=await _headers(client, owner)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "audio"
    assert body["duration"] == 7


# --- полный presigned round-trip (реальный MinIO) --------------------------


async def test_upload_roundtrip(client: AsyncClient, make_user: MakeUser) -> None:
    user = await make_user()
    headers = await _headers(client, user)
    data = b"\x89PNG\r\n\x1a\n test image bytes"

    ticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            json={"content_type": "image/png", "size": len(data), "kind": "image"},
        )
    ).json()

    async with httpx.AsyncClient() as real:
        # Клиент льёт файл напрямую в MinIO по presigned-PUT.
        put = await real.put(
            ticket["upload_url"], content=data, headers={"Content-Type": "image/png"}
        )
        assert put.status_code == 200, put.text

    confirm = await client.post(
        "/api/media/assets",
        headers=headers,
        json={"storage_key": ticket["storage_key"]},
    )
    assert confirm.status_code == 201, confirm.text
    asset = confirm.json()
    assert asset["size"] == len(data)  # размер взят из MinIO, не от клиента
    assert asset["kind"] == "image"

    url_resp = await client.get(f"/api/media/{asset['id']}", headers=headers)
    assert url_resp.status_code == 200
    async with httpx.AsyncClient() as real:
        got = await real.get(url_resp.json()["url"])
        assert got.status_code == 200
        assert got.content == data


# --- авторизация чтения -----------------------------------------------------


async def test_media_read_authorization(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    member = await make_user()
    outsider = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, member.id, "member")

    asset = await _make_asset(session, owner.id)

    # Загрузивший всегда может получить ссылку.
    own = await client.get(
        f"/api/media/{asset.id}", headers=await _headers(client, owner)
    )
    assert own.status_code == 200

    # Пока ассет ни к чему не привязан — посторонний не видит.
    before = await client.get(
        f"/api/media/{asset.id}", headers=await _headers(client, member)
    )
    assert before.status_code == 403

    # Owner прикрепляет ассет к сообщению в комнате.
    posted = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=await _headers(client, owner),
        json={"content": "see attachment", "attachment_ids": [asset.id]},
    )
    assert posted.status_code == 201

    # Теперь участник комнаты видит ассет, а посторонний — нет.
    member_resp = await client.get(
        f"/api/media/{asset.id}", headers=await _headers(client, member)
    )
    assert member_resp.status_code == 200
    outsider_resp = await client.get(
        f"/api/media/{asset.id}", headers=await _headers(client, outsider)
    )
    assert outsider_resp.status_code == 403


async def test_cannot_attach_someone_elses_asset(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=b.id)
    await add_membership(room.id, b.id, "owner")

    foreign = await _make_asset(session, a.id)  # ассет A
    own = await _make_asset(session, b.id)  # ассет B
    headers = await _headers(client, b)

    # B не может прикрепить чужой ассет.
    bad = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "x", "attachment_ids": [foreign.id]},
    )
    assert bad.status_code == 404

    # Свой — можно.
    good = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "x", "attachment_ids": [own.id]},
    )
    assert good.status_code == 201
    assert good.json()["attachment_ids"] == [own.id]


# --- превью + presigned-URL прямо в ленте (быстрая доставка) ----------------


async def test_image_thumbnail_and_attachment_in_feed(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Реальная картинка: при подтверждении генерится превью (thumb_url), а лента
    отдаёт вложение с готовыми presigned-URL — без per-asset round-trip.
    """
    from io import BytesIO

    from PIL import Image

    owner = await make_user()
    headers = await _headers(client, owner)
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")

    buf = BytesIO()
    Image.new("RGB", (1200, 800), (100, 140, 200)).save(buf, format="PNG")
    data = buf.getvalue()

    ticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            json={"content_type": "image/png", "size": len(data), "kind": "image"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        put = await real.put(
            ticket["upload_url"], content=data, headers={"Content-Type": "image/png"}
        )
        assert put.status_code == 200, put.text

    asset = (
        await client.post(
            "/api/media/assets",
            headers=headers,
            json={"storage_key": ticket["storage_key"], "width": 1200, "height": 800},
        )
    ).json()

    # Превью сгенерировалось и отдаётся отдельным presigned-URL.
    url_out = (await client.get(f"/api/media/{asset['id']}", headers=headers)).json()
    assert url_out["thumb_url"] is not None
    async with httpx.AsyncClient() as real:
        thumb = await real.get(url_out["thumb_url"])
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/webp"

    # Лента несёт вложение с готовыми ссылками — клиенту не нужен запрос на ассет.
    await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "фото", "attachment_ids": [asset["id"]]},
    )
    feed = (
        await client.get(f"/api/rooms/{room.id}/messages", headers=headers)
    ).json()
    att = feed[0]["attachments"][0]
    assert att["asset_id"] == asset["id"]
    assert att["kind"] == "image"
    assert att["url"] and att["thumb_url"]
    assert att["width"] == 1200 and att["height"] == 800


async def test_heic_image_mislabeled_as_jpeg_gets_thumbnail_and_jpeg_variant(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """ARG-143: iOS иногда шлёт HEIC-фото с `File.type='image/jpeg'` — реальные байты
    HEIC. До фикса это валило `generate_image_thumbnail`/`generate_image_preview` в
    `PIL.UnidentifiedImageError` (thumb_url оставался None), а отдаваемый как `url`
    оригинал не рендерился ни в одном браузере кроме Safari/iOS. После фикса Pillow
    умеет декодировать HEIC (register_heif_opener), превью генерируются как обычно, и
    сверх того сервер кладёт JPEG-вариант — `url` ведёт на него, а не на сырой HEIC.
    """
    import os
    from io import BytesIO

    from PIL import Image

    owner = await make_user()
    headers = await _headers(client, owner)
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")

    # Шум, а не заливка: однотонная картинка сжимается HEVC-интра почти до нуля, и
    # WebP-дериват оказался бы не легче такого "оригинала" (сервер намеренно тогда
    # не создаёт preview_key) — см. тот же приём в test_image_preview_in_attachment_payload.
    buf = BytesIO()
    Image.frombytes("RGB", (1200, 800), os.urandom(1200 * 800 * 3)).save(buf, format="HEIF")
    data = buf.getvalue()
    assert data[4:12] == b"ftypheic" or data[4:12] == b"ftypmif1"  # действительно HEIC

    ticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            # Заявленный тип — image/jpeg, как реально приходит с части iPhone
            # (см. ARG-143); сервер не должен ему доверять.
            json={"content_type": "image/jpeg", "size": len(data), "kind": "image"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        put = await real.put(
            ticket["upload_url"], content=data, headers={"Content-Type": "image/jpeg"}
        )
        assert put.status_code == 200, put.text

    asset = (
        await client.post(
            "/api/media/assets",
            headers=headers,
            json={"storage_key": ticket["storage_key"], "width": 1200, "height": 800},
        )
    ).json()

    url_out = (await client.get(f"/api/media/{asset['id']}", headers=headers)).json()
    assert url_out["thumb_url"] is not None, "thumbnail не сгенерировался — HEIC не декодировался"
    # preview_url тут не проверяем: для шумной (нужной ради размера HEIC-оригинала)
    # картинки WebP-дериват сам по себе может не выйти легче оригинала — тот же
    # best-effort «не легче — не создаём», что и для обычных JPEG (не про ARG-143).

    # `url` больше не сырой HEIC, а сконвертированный JPEG-вариант — открывается как
    # обычная картинка любым Pillow/браузером.
    async with httpx.AsyncClient() as real:
        original = await real.get(url_out["url"])
        assert original.status_code == 200
        with Image.open(BytesIO(original.content)) as img:
            assert img.format == "JPEG"

        thumb = await real.get(url_out["thumb_url"])
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/webp"


async def test_image_preview_in_attachment_payload(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Крупная картинка получает средний дериват для лайтбокса: в payload вложения
    приходит `preview_url` (и он реально скачивается), а `url` остаётся оригиналом.
    У ассета без preview_key (видео/файл/легаси) `preview_url` — None.
    """
    import os
    from io import BytesIO

    from PIL import Image

    owner = await make_user()
    headers = await _headers(client, owner)
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")

    # Шум, а не заливка: сжимаемая однотонная картинка весит килобайты, и дериват
    # оказался бы не легче оригинала (тогда сервер намеренно его не создаёт).
    buf = BytesIO()
    Image.frombytes("RGB", (2400, 1600), os.urandom(2400 * 1600 * 3)).save(
        buf, format="JPEG", quality=95
    )
    data = buf.getvalue()

    ticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            json={"content_type": "image/jpeg", "size": len(data), "kind": "image"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        put = await real.put(
            ticket["upload_url"], content=data, headers={"Content-Type": "image/jpeg"}
        )
        assert put.status_code == 200, put.text

    asset_id = (
        await client.post(
            "/api/media/assets",
            headers=headers,
            json={"storage_key": ticket["storage_key"], "width": 2400, "height": 1600},
        )
    ).json()["id"]

    # Ассет без деривата — payload должен отдать preview_url = None.
    plain = await _make_asset(session, owner.id, kind="file")

    await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "фото", "attachment_ids": [asset_id, plain.id]},
    )
    feed = (await client.get(f"/api/rooms/{room.id}/messages", headers=headers)).json()
    by_id = {att["asset_id"]: att for att in feed[0]["attachments"]}

    image_att = by_id[asset_id]
    assert image_att["preview_url"] is not None
    assert image_att["url"] != image_att["preview_url"]  # url — по-прежнему оригинал
    async with httpx.AsyncClient() as real:
        preview = await real.get(image_att["preview_url"])
        assert preview.status_code == 200
        assert preview.headers["content-type"] == "image/webp"
        # Смысл деривата: он ЛЕГЧЕ оригинала, иначе сервер его не создаёт.
        assert len(preview.content) < len(data)

    assert by_id[plain.id]["preview_url"] is None

    # KB-вложения резолвятся не через payload сообщения, а через GET /api/media/{id};
    # без preview_url в этом ответе тот путь молча тянул бы оригинал.
    single = (await client.get(f"/api/media/{asset_id}", headers=headers)).json()
    assert single["preview_url"] is not None
    assert single["url"] != single["preview_url"]
    single_plain = (await client.get(f"/api/media/{plain.id}", headers=headers)).json()
    assert single_plain["preview_url"] is None


async def test_video_client_poster_becomes_thumb(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    """Видео: клиент отдельным объектом заливает постер-кадр и передаёт его ключ в
    confirm как thumb_storage_key — сервер подхватывает его как thumb_url (видеофайл
    на бэкенд не тянется). Постер своего media_assets не получает.
    """
    from io import BytesIO

    from PIL import Image

    owner = await make_user()
    headers = await _headers(client, owner)

    # 1) Заливаем «видео» (байты произвольные — сервер их не декодирует).
    video_bytes = b"\x00\x01\x02\x03" * 64
    vticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            json={"content_type": "video/mp4", "size": len(video_bytes), "kind": "video"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        put = await real.put(
            vticket["upload_url"],
            content=video_bytes,
            headers={"Content-Type": "video/mp4"},
        )
        assert put.status_code == 200, put.text

    # 2) Заливаем постер (как это делает клиент) — БЕЗ подтверждения /assets.
    buf = BytesIO()
    Image.new("RGB", (640, 360), (30, 30, 30)).save(buf, format="WEBP")
    poster = buf.getvalue()
    pticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            json={"content_type": "image/webp", "size": len(poster), "kind": "image"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        put = await real.put(
            pticket["upload_url"],
            content=poster,
            headers={"Content-Type": "image/webp"},
        )
        assert put.status_code == 200, put.text

    # 3) Подтверждаем видео, передавая ключ постера.
    asset = (
        await client.post(
            "/api/media/assets",
            headers=headers,
            json={
                "storage_key": vticket["storage_key"],
                "width": 640,
                "height": 360,
                "thumb_storage_key": pticket["storage_key"],
            },
        )
    ).json()

    url_out = (await client.get(f"/api/media/{asset['id']}", headers=headers)).json()
    assert url_out["kind"] == "video"
    assert url_out["thumb_url"] is not None
    async with httpx.AsyncClient() as real:
        thumb = await real.get(url_out["thumb_url"])
        assert thumb.status_code == 200


async def test_backfill_image_dims_fills_legacy_rows(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Легаси-картинка (width/height = NULL, как до того, как клиент начал их слать)
    получает размеры после прогона backfill_image_dims — и они доезжают до ленты через
    resolve_attachments (AttachmentOut.width/height).
    """
    from io import BytesIO

    from PIL import Image

    from app.services.media import resolve_attachments
    from scripts.backfill_image_dims import main as run_backfill

    owner = await make_user()
    headers = await _headers(client, owner)
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")

    buf = BytesIO()
    Image.new("RGB", (300, 150), (10, 20, 30)).save(buf, format="PNG")
    data = buf.getvalue()

    ticket = (
        await client.post(
            "/api/media/uploads",
            headers=headers,
            json={"content_type": "image/png", "size": len(data), "kind": "image"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        put = await real.put(
            ticket["upload_url"], content=data, headers={"Content-Type": "image/png"}
        )
        assert put.status_code == 200, put.text

    # Подтверждаем БЕЗ width/height — имитирует легаси-строку, залитую до того, как
    # клиент начал слать размеры.
    asset = (
        await client.post(
            "/api/media/assets",
            headers=headers,
            json={"storage_key": ticket["storage_key"]},
        )
    ).json()
    assert asset["width"] is None and asset["height"] is None

    posted = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "фото", "attachment_ids": [asset["id"]]},
    )
    assert posted.status_code == 201, posted.text
    message_id = posted.json()["id"]

    await run_backfill()

    refreshed = await session.get(MediaAsset, asset["id"])
    assert refreshed is not None
    assert refreshed.width == 300 and refreshed.height == 150

    # Повторный прогон идемпотентен — не трогает уже заполненную строку.
    await run_backfill()
    await session.refresh(refreshed)
    assert refreshed.width == 300 and refreshed.height == 150

    attachments = await resolve_attachments(session, [message_id])
    out = attachments[message_id][0]
    assert out.width == 300 and out.height == 150


async def test_backfill_heic_variant_fills_legacy_rows(
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    """ARG-143: легаси-строка, залитая ДО фикса — HEIC-байты лежат в MinIO под именем
    `.jpg`, `variant_key` пуст (Pillow тогда не умел HEIC, конвертации не было).
    Бэкофилл проходит по ней, распознаёт HEIC по байтам и проставляет `variant_key`.
    Обычная (не HEIC) легаси-строка без `variant_key` бэкофилл не трогает.
    """
    from io import BytesIO

    from PIL import Image

    from app.services.media import _server_client
    from scripts.backfill_heic_variant import main as run_backfill

    owner = await make_user()

    heic_buf = BytesIO()
    Image.new("RGB", (400, 300), (5, 5, 5)).save(heic_buf, format="HEIF")
    heic_key = f"test/{owner.id}-legacy.jpg"
    _server_client().put_object(
        Bucket="chat-media", Key=heic_key, Body=heic_buf.getvalue(), ContentType="image/jpeg"
    )
    heic_asset = MediaAsset(
        bucket="chat-media", storage_key=heic_key, kind="image", mime_type="image/jpeg",
        size=len(heic_buf.getvalue()), created_by=owner.id,
    )

    jpeg_buf = BytesIO()
    Image.new("RGB", (400, 300), (5, 5, 5)).save(jpeg_buf, format="JPEG")
    jpeg_key = f"test/{owner.id}-legacy-real.jpg"
    _server_client().put_object(
        Bucket="chat-media", Key=jpeg_key, Body=jpeg_buf.getvalue(), ContentType="image/jpeg"
    )
    jpeg_asset = MediaAsset(
        bucket="chat-media", storage_key=jpeg_key, kind="image", mime_type="image/jpeg",
        size=len(jpeg_buf.getvalue()), created_by=owner.id,
    )

    session.add_all([heic_asset, jpeg_asset])
    await session.commit()
    await session.refresh(heic_asset)
    await session.refresh(jpeg_asset)

    await run_backfill()

    await session.refresh(heic_asset)
    await session.refresh(jpeg_asset)
    assert heic_asset.variant_key is not None
    assert heic_asset.variant_mime == "image/jpeg"
    assert jpeg_asset.variant_key is None  # обычный JPEG — конвертировать нечего

    # Повторный прогон идемпотентен.
    await run_backfill()
    await session.refresh(heic_asset)
    assert heic_asset.variant_key is not None


async def test_video_poster_key_from_other_user_ignored(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    """thumb_storage_key нельзя указать на чужой объект: намерение загрузки постера
    принадлежит другому пользователю → сервер его не подхватывает (thumb_url = None).
    """
    attacker = await make_user()
    victim = await make_user()
    a_headers = await _headers(client, attacker)
    v_headers = await _headers(client, victim)

    # Жертва заливает картинку (создаёт намерение под своим user_id).
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (10, 10), (0, 0, 0)).save(buf, format="WEBP")
    poster = buf.getvalue()
    vp = (
        await client.post(
            "/api/media/uploads",
            headers=v_headers,
            json={"content_type": "image/webp", "size": len(poster), "kind": "image"},
        )
    ).json()

    # Атакующий заливает своё видео и пытается присвоить ему чужой ключ постера.
    video_bytes = b"\x00" * 128
    vt = (
        await client.post(
            "/api/media/uploads",
            headers=a_headers,
            json={"content_type": "video/mp4", "size": len(video_bytes), "kind": "video"},
        )
    ).json()
    async with httpx.AsyncClient() as real:
        await real.put(
            vt["upload_url"], content=video_bytes, headers={"Content-Type": "video/mp4"}
        )

    asset = (
        await client.post(
            "/api/media/assets",
            headers=a_headers,
            json={
                "storage_key": vt["storage_key"],
                "thumb_storage_key": vp["storage_key"],
            },
        )
    ).json()
    url_out = (await client.get(f"/api/media/{asset['id']}", headers=a_headers)).json()
    assert url_out["thumb_url"] is None


# --- стабильный presigned-URL (ARG-75) --------------------------------------
#
# Момент подписи округляется вниз до PRESIGN_GET_WINDOW: сеть не нужна (generate_presigned_url
# — локальная операция), поэтому эти тесты не трогают MinIO. Время подменяем monkeypatch'ем
# datetime внутри app.services.media (freezegun/time-machine в проекте нет).


class _FrozenDateTime(datetime):
    """Подмена datetime.now() внутри app.services.media на фиксированный момент."""

    _frozen: "datetime"

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return cls._frozen if tz is None else cls._frozen.astimezone(tz)


def _freeze(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    frozen = type("_Frozen", (_FrozenDateTime,), {"_frozen": at})
    monkeypatch.setattr("app.services.media.datetime", frozen)


def _query(url: str) -> dict[str, str]:
    parts = parse_qs(urlsplit(url).query)
    return {k: v[0] for k, v in parts.items()}


def test_presigned_get_url_stable_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два вызова в пределах одних суток UTC → идентичный URL байт в байт — это и есть
    вся починка: браузерный HTTP-кэш ключуется полным URL, промах был структурным."""
    day_start = datetime(2026, 8, 16, 0, 0, 0, tzinfo=UTC)

    _freeze(monkeypatch, day_start.replace(hour=0, minute=0, second=1))
    url_a = presigned_get_url("chat-media", "2026/08/obj.jpg")

    _freeze(monkeypatch, day_start.replace(hour=23, minute=59, second=59))
    url_b = presigned_get_url("chat-media", "2026/08/obj.jpg")

    assert url_a == url_b


def test_presigned_get_url_changes_across_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подпись в следующих сутках UTC → другой URL (округление реально скользит, а не
    залипает на одном значении навсегда)."""
    _freeze(monkeypatch, datetime(2026, 8, 16, 23, 59, 59, tzinfo=UTC))
    url_a = presigned_get_url("chat-media", "2026/08/obj.jpg")

    _freeze(monkeypatch, datetime(2026, 8, 17, 0, 0, 1, tzinfo=UTC))
    url_b = presigned_get_url("chat-media", "2026/08/obj.jpg")

    assert url_a != url_b


def test_presigned_get_url_expiry_covers_full_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ссылка, подписанная в последнюю секунду окна, живёт от РЕАЛЬНОГО момента выдачи
    не меньше PRESIGN_GET_EXPIRES — иначе клиент, получивший ссылку под конец окна,
    терял бы доступ раньше, чем сейчас (было ровно 24 ч от выдачи, вне зависимости от
    округления)."""
    real_now = datetime(2026, 8, 16, 23, 59, 59, tzinfo=UTC)
    _freeze(monkeypatch, real_now)

    url = presigned_get_url("chat-media", "2026/08/obj.jpg")
    q = _query(url)

    signed_at = datetime.strptime(q["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    expires_in = int(q["X-Amz-Expires"])
    expiration = signed_at.timestamp() + expires_in
    remaining_from_real_now = expiration - real_now.timestamp()

    assert remaining_from_real_now >= PRESIGN_GET_EXPIRES
    assert expires_in == PRESIGN_GET_EXPIRES + PRESIGN_GET_WINDOW


def test_presigned_get_url_download_name_changes_signature() -> None:
    """`download_name` входит в подпись через ResponseContentDisposition — разное
    значение обязано давать разный URL (иначе один объект «скачать» vs «открыть»
    делили бы кэш-запись и путали браузер)."""
    url_inline = presigned_get_url("chat-media", "2026/08/obj.bin")
    url_download = presigned_get_url(
        "chat-media", "2026/08/obj.bin", download_name="report.pdf"
    )
    assert url_inline != url_download


# --- presign_asset_urls (аватары/обложки/стикеры) --------------------------


async def test_presign_asset_urls_prefers_thumbnail(
    session: AsyncSession, make_user: MakeUser
) -> None:
    """Ассет с thumb_key подписывается по миниатюре, а не по оригиналу — иначе
    аватар/обложка продолжают тянуть полноразмерный файл (ARG-122)."""
    owner = await make_user()
    asset = await _make_asset(session, owner.id)
    asset.thumb_key = f"thumbnails/{asset.storage_key}.webp"
    await session.commit()

    signed = await presign_asset_urls(session, {asset.id})

    assert urlsplit(signed[asset.id]).path.endswith(asset.thumb_key)


async def test_presign_asset_urls_falls_back_to_original_without_thumbnail(
    session: AsyncSession, make_user: MakeUser
) -> None:
    """thumb_key IS NULL → откат на оригинал, картинка не пропадает."""
    owner = await make_user()
    asset = await _make_asset(session, owner.id)
    assert asset.thumb_key is None

    signed = await presign_asset_urls(session, {asset.id})

    assert urlsplit(signed[asset.id]).path.endswith(asset.storage_key)


def test_attachment_download_name_matches_across_call_sites() -> None:
    """Один источник истины для download_name (см. ARG-75: раньше выражение было
    продублировано в media.py и api/media.py — расхождение развело бы URL одного
    объекта по двум кэш-записям)."""
    file_asset = MediaAsset(
        id=1, bucket="chat-media", storage_key="2026/08/uuid.pdf", kind="file",
        mime_type="application/pdf", size=10, created_by=1,
    )
    image_asset = MediaAsset(
        bucket="chat-media", storage_key="2026/08/uuid.jpg", kind="image",
        mime_type="image/jpeg", size=10, created_by=1,
    )
    assert attachment_download_name(file_asset) == "uuid.pdf"
    assert attachment_download_name(image_asset) is None

    out_a = build_attachment_out(file_asset)
    out_b = build_attachment_out(file_asset)
    assert out_a.url == out_b.url


def test_frozen_signing_clock_does_not_leak() -> None:
    """После presigned_get_url botocore.auth.get_current_datetime обязан быть
    оригинальной функцией — иначе патч утёк бы в остальной код (регрессия «патч
    протёк» на конкурентные вызовы вне presigned_get_url)."""
    original = botocore.auth.get_current_datetime
    presigned_get_url("chat-media", "2026/08/obj.jpg")
    assert botocore.auth.get_current_datetime is original


# --- альбом: несколько вложений в одном сообщении --------------------------


async def _make_assets(
    session: AsyncSession, owner_id: int, count: int
) -> list[MediaAsset]:
    """`count` независимых ассетов одного владельца (разные storage_key)."""
    assets = [
        MediaAsset(
            bucket="chat-media",
            storage_key=f"test/album-{owner_id}-{i}.png",
            kind="image",
            mime_type="image/png",
            size=10,
            created_by=owner_id,
        )
        for i in range(count)
    ]
    session.add_all(assets)
    await session.commit()
    for asset in assets:
        await session.refresh(asset)
    return assets


async def test_album_limit_six_attachments_per_message(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Потолок альбома (MAX_ATTACHMENTS): шесть вложений проходят и возвращаются
    в порядке ассетов, седьмое — 422 (столько же показывает сеткой клиент)."""
    user = await make_user()
    room = await make_room(created_by=user.id)
    await add_membership(room.id, user.id, "owner")
    headers = await _headers(client, user)
    assets = await _make_assets(session, user.id, 7)

    ok = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "альбом", "attachment_ids": [a.id for a in assets[:6]]},
    )
    assert ok.status_code == 201
    assert ok.json()["attachment_ids"] == [a.id for a in assets[:6]]
    assert [att["asset_id"] for att in ok.json()["attachments"]] == [
        a.id for a in assets[:6]
    ]

    too_many = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "перебор", "attachment_ids": [a.id for a in assets]},
    )
    assert too_many.status_code == 422


async def test_duplicate_attachment_ids_collapse(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Один и тот же ассет, присланный дважды, схлопывается в одну строку связи:
    (message_id, media_asset_id) — первичный ключ, дубль ронял бы запрос 500-й."""
    user = await make_user()
    room = await make_room(created_by=user.id)
    await add_membership(room.id, user.id, "owner")
    asset = (await _make_assets(session, user.id, 1))[0]

    resp = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=await _headers(client, user),
        json={"content": "дубль", "attachment_ids": [asset.id, asset.id]},
    )
    assert resp.status_code == 201
    assert resp.json()["attachment_ids"] == [asset.id]
