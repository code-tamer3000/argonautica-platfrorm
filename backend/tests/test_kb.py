"""Тесты базы знаний (SPEC §4.9): авторство только admin, видимость черновик/публикация,
привязка медиа и доступ к нему через расширенный assert_media_access.

MediaAsset сидим прямо через session (MinIO не нужен — presigned_get_url подписывает
URL локально, объект в хранилище для подписи не требуется)."""
import re

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models.kb import KbItemMedia
from app.models.media import MediaAsset
from app.models.plan import Plan
from app.models.user import User

from .conftest import MakeUser, auth_headers, login


def test_kb_openapi_operations() -> None:
    progress = "/items/{item_id}/media/{asset_id}/progress"
    expected = (
        ("get", "/categories", "list_categories", "200"),
        ("post", "/categories", "create_category", "201"),
        ("patch", "/categories/{category_id}", "update_category", "200"),
        ("delete", "/categories/{category_id}", "delete_category", "204"),
        ("post", "/items", "create_item", "201"),
        ("patch", "/items/{item_id}", "update_item", "200"),
        ("delete", "/items/{item_id}", "delete_item", "204"),
        ("post", "/items/{item_id}/media", "attach_media", "200"),
        ("delete", "/items/{item_id}/media/{media_asset_id}", "detach_media", "204"),
        ("get", "/items", "list_items", "200"),
        ("get", "/items/{item_id}", "get_item", "200"),
        ("get", progress, "get_video_progress", "200"),
        ("put", progress, "set_video_progress", "200"),
        ("delete", progress, "reset_video_progress", "204"),
        ("get", "/items/{item_id}/comments", "list_comments", "200"),
        ("post", "/items/{item_id}/comments", "create_comment", "201"),
        ("delete", "/comments/{comment_id}", "delete_comment", "204"),
    )
    paths = {
        path: operations for path, operations in app.openapi()["paths"].items()
        if path.startswith("/api/kb/")
    }
    assert list(paths) == list(dict.fromkeys("/api/kb" + path for _, path, _, _ in expected))
    assert {(method, path) for path, operations in paths.items() for method in operations} == {
        (method, "/api/kb" + path) for method, path, _, _ in expected
    }
    for method, path, name, status_code in expected:
        full_path = "/api/kb" + path
        operation = paths[full_path][method]
        path_suffix = re.sub(r"\W", "_", full_path)
        assert operation["operationId"] == f"{name}{path_suffix}_{method}"
        assert operation["tags"] == ["kb"]
        assert status_code in operation["responses"]


async def _headers(client: AsyncClient, user: User) -> dict[str, str]:
    tokens = await login(client, user.username, "initpass123")
    return auth_headers(tokens["access_token"])


async def _make_asset(
    session: AsyncSession, owner_id: int, kind: str = "image"
) -> MediaAsset:
    asset = MediaAsset(
        bucket="chat-media",
        storage_key="2026/06/x.png" if kind == "image" else "2026/06/x.mp4",
        kind=kind,
        mime_type="image/png" if kind == "image" else "video/mp4",
        size=10,
        created_by=owner_id,
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


async def _create_item(
    client: AsyncClient, headers: dict[str, str], **body: object
) -> dict:
    resp = await client.post("/api/kb/items", headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_draft_hidden_from_participant_visible_to_admin(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_headers = await _headers(client, admin)
    member_headers = await _headers(client, member)

    item = await _create_item(client, admin_headers, title="Draft", body="# wip")
    assert item["published"] is False

    # Участник не видит черновик ни в списке, ни поштучно (404, не раскрываем).
    listed = await client.get("/api/kb/items", headers=member_headers)
    assert listed.status_code == 200
    assert item["id"] not in {i["id"] for i in listed.json()}
    one = await client.get(f"/api/kb/items/{item['id']}", headers=member_headers)
    assert one.status_code == 404

    # Admin видит черновик.
    admin_one = await client.get(f"/api/kb/items/{item['id']}", headers=admin_headers)
    assert admin_one.status_code == 200
    assert admin_one.json()["title"] == "Draft"


async def test_publish_makes_visible(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_headers = await _headers(client, admin)
    member_headers = await _headers(client, member)

    item = await _create_item(client, admin_headers, title="Article")
    patched = await client.patch(
        f"/api/kb/items/{item['id']}", headers=admin_headers, json={"published": True}
    )
    assert patched.status_code == 200
    assert patched.json()["published"] is True

    one = await client.get(f"/api/kb/items/{item['id']}", headers=member_headers)
    assert one.status_code == 200
    listed = await client.get("/api/kb/items", headers=member_headers)
    assert item["id"] in {i["id"] for i in listed.json()}


async def test_create_echoes_plan_ids_and_reads_return_saved_plan_ids(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    headers = await _headers(client, admin)
    plans = [Plan(name="KB basic", price=1000), Plan(name="KB full", price=2000)]
    session.add_all(plans)
    await session.commit()
    saved_ids = sorted(plan.id for plan in plans)
    requested_ids = [saved_ids[1], saved_ids[0], saved_ids[1]]

    item = await _create_item(client, headers, title="Plans", plan_ids=requested_ids)
    assert item["plan_ids"] == requested_ids

    item_url = f"/api/kb/items/{item['id']}"
    detail = await client.get(item_url, headers=headers)
    assert detail.status_code == 200
    assert detail.json()["plan_ids"] == saved_ids
    listed = await client.get("/api/kb/items", headers=headers)
    assert listed.status_code == 200
    assert next(row for row in listed.json() if row["id"] == item["id"])["plan_ids"] == saved_ids
    updated = await client.patch(item_url, headers=headers, json={"plan_ids": requested_ids})
    assert updated.status_code == 200
    assert updated.json()["plan_ids"] == saved_ids


async def test_non_admin_cannot_author(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    member_headers = await _headers(client, member)

    item = await _create_item(client, await _headers(client, admin), title="A")

    created = await client.post(
        "/api/kb/items", headers=member_headers, json={"title": "x"}
    )
    assert created.status_code == 403
    patched = await client.patch(
        f"/api/kb/items/{item['id']}", headers=member_headers, json={"title": "y"}
    )
    assert patched.status_code == 403
    deleted = await client.delete(f"/api/kb/items/{item['id']}", headers=member_headers)
    assert deleted.status_code == 403
    attached = await client.post(
        f"/api/kb/items/{item['id']}/media",
        headers=member_headers,
        json={"media_asset_ids": [1]},
    )
    assert attached.status_code == 403


async def test_media_link_and_access_gated_by_publish(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_headers = await _headers(client, admin)
    member_headers = await _headers(client, member)

    asset = await _make_asset(session, admin.id)
    item = await _create_item(
        client, admin_headers, title="With media", media_asset_ids=[asset.id]
    )
    assert item["media_asset_ids"] == [asset.id]

    # Пока черновик — участник не получает ссылку на медиа (403).
    before = await client.get(f"/api/media/{asset.id}", headers=member_headers)
    assert before.status_code == 403

    # После публикации медиа опубликованного материала доступно участнику.
    await client.patch(
        f"/api/kb/items/{item['id']}", headers=admin_headers, json={"published": True}
    )
    after = await client.get(f"/api/media/{asset.id}", headers=member_headers)
    assert after.status_code == 200
    assert "url" in after.json()


async def test_detach_media_revokes_access(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_headers = await _headers(client, admin)
    member_headers = await _headers(client, member)

    asset = await _make_asset(session, admin.id)
    item = await _create_item(
        client,
        admin_headers,
        title="Pub",
        published=True,
        media_asset_ids=[asset.id],
    )
    assert (await client.get(f"/api/media/{asset.id}", headers=member_headers)).status_code == 200

    detached = await client.delete(
        f"/api/kb/items/{item['id']}/media/{asset.id}", headers=admin_headers
    )
    assert detached.status_code == 204

    one = await client.get(f"/api/kb/items/{item['id']}", headers=admin_headers)
    assert one.json()["media_asset_ids"] == []
    # Без связи — участник снова без доступа.
    revoked = await client.get(f"/api/media/{asset.id}", headers=member_headers)
    assert revoked.status_code == 403


async def test_delete_item_cascades_media_links(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)

    asset = await _make_asset(session, admin.id)
    item = await _create_item(
        client, admin_headers, title="Doomed", media_asset_ids=[asset.id]
    )

    deleted = await client.delete(f"/api/kb/items/{item['id']}", headers=admin_headers)
    assert deleted.status_code == 204

    gone = await client.get(f"/api/kb/items/{item['id']}", headers=admin_headers)
    assert gone.status_code == 404

    link_count = (
        await session.execute(
            select(func.count())
            .select_from(KbItemMedia)
            .where(KbItemMedia.kb_item_id == item["id"])
        )
    ).scalar_one()
    assert link_count == 0


async def test_attach_nonexistent_asset_404(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)

    item = await _create_item(client, admin_headers, title="A")
    resp = await client.post(
        f"/api/kb/items/{item['id']}/media",
        headers=admin_headers,
        json={"media_asset_ids": [999999]},
    )
    assert resp.status_code == 404


# ── Комментарии под материалом ──────────────────────────────────────────────


async def test_participant_can_comment_and_list(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    item = await _create_item(client, admin_headers, title="Pub", published=True)

    created = await client.post(
        f"/api/kb/items/{item['id']}/comments",
        headers=p_headers,
        json={"body": "Отличный материал"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["body"] == "Отличный материал"
    assert created.json()["author_id"] == participant.id

    listed = await client.get(
        f"/api/kb/items/{item['id']}/comments", headers=p_headers
    )
    assert listed.status_code == 200
    assert [c["body"] for c in listed.json()] == ["Отличный материал"]


async def test_comments_on_draft_hidden_from_participant(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    draft = await _create_item(client, admin_headers, title="Draft", published=False)

    # Черновик не виден участнику — и список, и создание комментария дают 404.
    assert (
        await client.get(f"/api/kb/items/{draft['id']}/comments", headers=p_headers)
    ).status_code == 404
    assert (
        await client.post(
            f"/api/kb/items/{draft['id']}/comments",
            headers=p_headers,
            json={"body": "hi"},
        )
    ).status_code == 404


# ── Позиция просмотра видео (ARG-118) ──────────────────────────────────────


def _progress_url(item_id: int, asset_id: int) -> str:
    return f"/api/kb/items/{item_id}/media/{asset_id}/progress"


async def test_video_progress_roundtrip(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    asset = await _make_asset(session, admin.id, kind="video")
    item = await _create_item(
        client, admin_headers, title="Video", published=True, media_asset_ids=[asset.id]
    )

    # Нет записи — позиция null.
    empty = await client.get(_progress_url(item["id"], asset.id), headers=p_headers)
    assert empty.status_code == 200
    assert empty.json()["position_seconds"] is None

    saved = await client.put(
        _progress_url(item["id"], asset.id),
        headers=p_headers,
        json={"position_seconds": 42},
    )
    assert saved.status_code == 200
    assert saved.json()["position_seconds"] == 42

    read_back = await client.get(_progress_url(item["id"], asset.id), headers=p_headers)
    assert read_back.json()["position_seconds"] == 42

    # Повторное сохранение обновляет, а не дублирует, запись.
    updated = await client.put(
        _progress_url(item["id"], asset.id),
        headers=p_headers,
        json={"position_seconds": 100},
    )
    assert updated.status_code == 200
    assert updated.json()["position_seconds"] == 100


async def test_video_progress_reset_on_ended(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    asset = await _make_asset(session, admin.id, kind="video")
    item = await _create_item(
        client, admin_headers, title="Video", published=True, media_asset_ids=[asset.id]
    )
    await client.put(
        _progress_url(item["id"], asset.id), headers=p_headers, json={"position_seconds": 90}
    )

    reset = await client.delete(_progress_url(item["id"], asset.id), headers=p_headers)
    assert reset.status_code == 204

    after = await client.get(_progress_url(item["id"], asset.id), headers=p_headers)
    assert after.json()["position_seconds"] is None


async def test_video_progress_isolated_per_user(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    alice = await make_user(role="participant")
    bob = await make_user(role="participant")
    alice_headers = await _headers(client, alice)
    bob_headers = await _headers(client, bob)

    asset = await _make_asset(session, admin.id, kind="video")
    item = await _create_item(
        client, admin_headers, title="Video", published=True, media_asset_ids=[asset.id]
    )
    await client.put(
        _progress_url(item["id"], asset.id), headers=alice_headers, json={"position_seconds": 30}
    )

    bob_view = await client.get(_progress_url(item["id"], asset.id), headers=bob_headers)
    assert bob_view.json()["position_seconds"] is None
    alice_view = await client.get(_progress_url(item["id"], asset.id), headers=alice_headers)
    assert alice_view.json()["position_seconds"] == 30


async def test_video_progress_hidden_for_inaccessible_item(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    asset = await _make_asset(session, admin.id, kind="video")
    draft = await _create_item(
        client, admin_headers, title="Draft", published=False, media_asset_ids=[asset.id]
    )

    assert (
        await client.get(_progress_url(draft["id"], asset.id), headers=p_headers)
    ).status_code == 404
    assert (
        await client.put(
            _progress_url(draft["id"], asset.id),
            headers=p_headers,
            json={"position_seconds": 5},
        )
    ).status_code == 404


async def test_video_progress_404_for_non_video_asset(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    image = await _make_asset(session, admin.id, kind="image")
    item = await _create_item(
        client, admin_headers, title="Article", published=True, media_asset_ids=[image.id]
    )

    resp = await client.get(_progress_url(item["id"], image.id), headers=p_headers)
    assert resp.status_code == 404


async def test_video_progress_deleted_with_item(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    participant = await make_user(role="participant")
    p_headers = await _headers(client, participant)

    asset = await _make_asset(session, admin.id, kind="video")
    item = await _create_item(
        client, admin_headers, title="Video", published=True, media_asset_ids=[asset.id]
    )
    await client.put(
        _progress_url(item["id"], asset.id), headers=p_headers, json={"position_seconds": 15}
    )

    deleted = await client.delete(f"/api/kb/items/{item['id']}", headers=admin_headers)
    assert deleted.status_code == 204

    from app.models.kb import KbVideoProgress

    remaining = (
        await session.execute(
            select(func.count())
            .select_from(KbVideoProgress)
            .where(KbVideoProgress.kb_item_id == item["id"])
        )
    ).scalar_one()
    assert remaining == 0


async def test_empty_comment_rejected(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    item = await _create_item(client, admin_headers, title="P", published=True)
    resp = await client.post(
        f"/api/kb/items/{item['id']}/comments",
        headers=admin_headers,
        json={"body": "   "},
    )
    # min_length=1 после пустой строки — но пробелы пройдут валидацию pydantic;
    # проверяем, что хотя бы пустая строка отклоняется.
    empty = await client.post(
        f"/api/kb/items/{item['id']}/comments",
        headers=admin_headers,
        json={"body": ""},
    )
    assert empty.status_code == 422
    assert resp.status_code == 201  # пробелы допустимы (не триммим на бэке)


async def test_author_and_admin_can_delete_but_not_others(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    alice = await make_user(role="participant")
    a_headers = await _headers(client, alice)
    bob = await make_user(role="participant")
    b_headers = await _headers(client, bob)

    item = await _create_item(client, admin_headers, title="P", published=True)

    # Alice оставляет комментарий.
    cid = (
        await client.post(
            f"/api/kb/items/{item['id']}/comments",
            headers=a_headers,
            json={"body": "мой коммент"},
        )
    ).json()["id"]

    # Bob (не автор, не admin) удалить не может.
    assert (
        await client.delete(f"/api/kb/comments/{cid}", headers=b_headers)
    ).status_code == 403

    # Автор может.
    assert (
        await client.delete(f"/api/kb/comments/{cid}", headers=a_headers)
    ).status_code == 204

    # После мягкого удаления — не виден в списке и повторное удаление даёт 404.
    listed = await client.get(
        f"/api/kb/items/{item['id']}/comments", headers=a_headers
    )
    assert listed.json() == []
    assert (
        await client.delete(f"/api/kb/comments/{cid}", headers=admin_headers)
    ).status_code == 404


# ── Категории (плоские) ─────────────────────────────────────────────────────


async def test_category_crud_admin_only(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)
    member = await make_user()
    member_headers = await _headers(client, member)

    # Создать может только admin.
    created = await client.post(
        "/api/kb/categories", headers=admin_headers, json={"title": "Теория"}
    )
    assert created.status_code == 201, created.text
    cat = created.json()
    assert cat["title"] == "Теория"
    assert cat["sort_order"] == 0

    assert (
        await client.post(
            "/api/kb/categories", headers=member_headers, json={"title": "x"}
        )
    ).status_code == 403

    # Список видит любой участник.
    listed = await client.get("/api/kb/categories", headers=member_headers)
    assert listed.status_code == 200
    assert cat["id"] in {c["id"] for c in listed.json()}

    # Патч — admin.
    patched = await client.patch(
        f"/api/kb/categories/{cat['id']}",
        headers=admin_headers,
        json={"title": "Практика", "sort_order": 5},
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Практика"
    assert patched.json()["sort_order"] == 5
    assert (
        await client.patch(
            f"/api/kb/categories/{cat['id']}",
            headers=member_headers,
            json={"title": "z"},
        )
    ).status_code == 403


async def test_item_assigned_to_category(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)

    cat = (
        await client.post(
            "/api/kb/categories", headers=admin_headers, json={"title": "Раздел"}
        )
    ).json()

    # Назначение при создании.
    item = await _create_item(
        client, admin_headers, title="A", category_id=cat["id"]
    )
    assert item["category_id"] == cat["id"]

    # Смена категории на NULL через PATCH.
    patched = await client.patch(
        f"/api/kb/items/{item['id']}",
        headers=admin_headers,
        json={"category_id": None},
    )
    assert patched.status_code == 200
    assert patched.json()["category_id"] is None


async def test_item_with_unknown_category_404(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)

    resp = await client.post(
        "/api/kb/items",
        headers=admin_headers,
        json={"title": "A", "category_id": 999999},
    )
    assert resp.status_code == 404

    item = await _create_item(client, admin_headers, title="B")
    patched = await client.patch(
        f"/api/kb/items/{item['id']}",
        headers=admin_headers,
        json={"category_id": 999999},
    )
    assert patched.status_code == 404


async def test_delete_category_nulls_items(
    client: AsyncClient,
    make_user: MakeUser,
) -> None:
    admin = await make_user(role="admin")
    admin_headers = await _headers(client, admin)

    cat = (
        await client.post(
            "/api/kb/categories", headers=admin_headers, json={"title": "Tmp"}
        )
    ).json()
    item = await _create_item(
        client, admin_headers, title="A", category_id=cat["id"]
    )

    deleted = await client.delete(
        f"/api/kb/categories/{cat['id']}", headers=admin_headers
    )
    assert deleted.status_code == 204

    # Материал остался, но без категории.
    one = await client.get(f"/api/kb/items/{item['id']}", headers=admin_headers)
    assert one.status_code == 200
    assert one.json()["category_id"] is None
