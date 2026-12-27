"""Тесты раздела «Задачи»: admin-only CRUD, видимость common/individual (анти-IDOR),
жизненный цикл сдачи, флаг late, прогресс X/Y, «требует внимания», авто-событие
календаря с адресной видимостью, доступ к медиа сдачи.

Доступ проверяется на сервере на каждом запросе (CLAUDE.md п.1). MediaAsset сидим
прямо через session (MinIO не нужен — presigned_get_url подписывает URL локально).
"""
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.media import MediaAsset
from app.models.user import User
from app.services import push as push_service

from .conftest import MakeUser, auth_headers, login


async def _headers(client: AsyncClient, user: User) -> dict[str, str]:
    tokens = await login(client, user.username, "initpass123")
    return auth_headers(tokens["access_token"])


async def _make_asset(session: AsyncSession, owner_id: int) -> MediaAsset:
    asset = MediaAsset(
        bucket="chat-media",
        storage_key="2026/07/x.png",
        kind="image",
        mime_type="image/png",
        size=10,
        created_by=owner_id,
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


async def _create_task(
    client: AsyncClient, headers: dict[str, str], **body: object
) -> dict:
    resp = await client.post("/api/tasks", headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- admin-only CRUD --------------------------------------------------------


async def test_participant_cannot_create_edit_delete(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_h = await _headers(client, admin)
    member_h = await _headers(client, member)

    task = await _create_task(client, admin_h, type="common", title="A")

    assert (
        await client.post(
            "/api/tasks", headers=member_h, json={"type": "common", "title": "x"}
        )
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/tasks/{task['id']}", headers=member_h, json={"title": "y"}
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/tasks/{task['id']}", headers=member_h)
    ).status_code == 403


async def test_common_task_card_agrees_across_create_list_and_detail(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_h = await _headers(client, admin)
    member_h = await _headers(client, member)
    task = await _create_task(client, admin_h, type="common", title="Shared", body="Instructions")

    listing = await client.get("/api/tasks", headers=member_h)
    detail = await client.get(f"/api/tasks/{task['id']}", headers=member_h)
    assert listing.status_code == detail.status_code == 200
    card = next(item for item in listing.json()["items"] if item["id"] == task["id"])
    assert card == detail.json()
    assert {field: card[field] for field in task} == task


async def test_individual_requires_assignees(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)

    # Пустой список адресатов → 422.
    resp = await client.post(
        "/api/tasks",
        headers=admin_h,
        json={"type": "individual", "title": "no one"},
    )
    assert resp.status_code == 422

    # Несуществующий адресат → 422.
    resp = await client.post(
        "/api/tasks",
        headers=admin_h,
        json={"type": "individual", "title": "ghost", "assignee_ids": [999999]},
    )
    assert resp.status_code == 422


async def test_update_and_delete(client: AsyncClient, make_user: MakeUser) -> None:
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)

    task = await _create_task(client, admin_h, type="common", title="old")
    patched = await client.patch(
        f"/api/tasks/{task['id']}", headers=admin_h, json={"title": "new"}
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "new"

    deleted = await client.delete(f"/api/tasks/{task['id']}", headers=admin_h)
    assert deleted.status_code == 204
    gone = await client.get(f"/api/tasks/{task['id']}", headers=admin_h)
    assert gone.status_code == 404


# --- видимость / IDOR -------------------------------------------------------


async def test_individual_visibility_and_idor(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    assignee = await make_user()
    outsider = await make_user()
    admin_h = await _headers(client, admin)
    assignee_h = await _headers(client, assignee)
    outsider_h = await _headers(client, outsider)

    task = await _create_task(
        client,
        admin_h,
        type="individual",
        title="Private",
        assignee_ids=[assignee.id],
    )
    tid = task["id"]

    # Адресат и админ видят задачу; посторонний — 403 (перебор id = IDOR).
    assert (await client.get(f"/api/tasks/{tid}", headers=assignee_h)).status_code == 200
    assert (await client.get(f"/api/tasks/{tid}", headers=admin_h)).status_code == 200
    assert (await client.get(f"/api/tasks/{tid}", headers=outsider_h)).status_code == 403
    # Список постороннего не содержит чужую индивидуальную задачу.
    listed = await client.get("/api/tasks", headers=outsider_h)
    assert tid not in {t["id"] for t in listed.json()["items"]}
    # Адресат ВИДИТ выданную ему индивидуальную задачу в своём списке.
    assignee_listed = await client.get("/api/tasks", headers=assignee_h)
    assert tid in {t["id"] for t in assignee_listed.json()["items"]}
    # Админ (автор, не адресат) тоже видит её в списке — иначе не оценить прогресс.
    admin_listed = await client.get("/api/tasks", headers=admin_h)
    assert tid in {t["id"] for t in admin_listed.json()["items"]}
    # Сдачи чужой задачи посторонний тоже не видит.
    assert (
        await client.get(f"/api/tasks/{tid}/submissions", headers=outsider_h)
    ).status_code == 403


async def test_common_submissions_public_individual_private(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    a = await make_user()
    b = await make_user()
    admin_h = await _headers(client, admin)
    a_h = await _headers(client, a)
    b_h = await _headers(client, b)

    common = await _create_task(client, admin_h, type="common", title="Common")
    # a сдаёт общую задачу.
    resp = await client.post(
        f"/api/tasks/{common['id']}/submissions", headers=a_h, json={"body": "done"}
    )
    assert resp.status_code == 201
    # b видит трек a (общие сдачи публичны).
    tracks = await client.get(f"/api/tasks/{common['id']}/submissions", headers=b_h)
    assert tracks.status_code == 200
    assert any(t["user_id"] == a.id for t in tracks.json())

    # Индивидуальная: участник видит только свой трек, админ — все.
    indiv = await _create_task(
        client,
        admin_h,
        type="individual",
        title="Indiv",
        assignee_ids=[a.id, b.id],
    )
    await client.post(
        f"/api/tasks/{indiv['id']}/submissions", headers=a_h, json={"body": "mine"}
    )
    a_tracks = (
        await client.get(f"/api/tasks/{indiv['id']}/submissions", headers=a_h)
    ).json()
    assert {t["user_id"] for t in a_tracks} == {a.id}
    admin_tracks = (
        await client.get(f"/api/tasks/{indiv['id']}/submissions", headers=admin_h)
    ).json()
    assert {a.id, b.id} <= {t["user_id"] for t in admin_tracks}


# --- жизненный цикл сдачи ----------------------------------------------------


async def test_review_rejects_accept_without_submission(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """ARG-144: accept без единой сдачи раньше проходил и вешал assignment в
    'accepted' навсегда — та же проверка, что уже была у return."""
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)

    task = await _create_task(
        client, admin_h, type="individual", title="Пусто", assignee_ids=[user.id]
    )
    tracks = (
        await client.get(f"/api/tasks/{task['id']}/submissions", headers=admin_h)
    ).json()
    assignment_id = tracks[0]["assignment_id"]
    assert tracks[0]["submissions"] == []

    resp = await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    assert resp.status_code == 400, resp.text


async def test_submission_lifecycle(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)

    task = await _create_task(
        client, admin_h, type="individual", title="Cycle", assignee_ids=[user.id]
    )
    tid = task["id"]

    # assigned → submitted
    assert (await client.get(f"/api/tasks/{tid}", headers=user_h)).json()[
        "my_status"
    ] == "assigned"
    await client.post(f"/api/tasks/{tid}/submissions", headers=user_h, json={"body": "v1"})
    assert (await client.get(f"/api/tasks/{tid}", headers=user_h)).json()[
        "my_status"
    ] == "submitted"

    # admin возвращает без комментария — комментарий необязателен, comment-запись не создаётся
    tracks = (
        await client.get(f"/api/tasks/{tid}/submissions", headers=admin_h)
    ).json()
    assignment_id = tracks[0]["assignment_id"]
    submission_id = tracks[0]["submissions"][-1]["id"]
    no_comment = await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "return"},
    )
    assert no_comment.status_code == 200
    assert no_comment.json()["status"] == "returned"
    comments = (
        await client.get(
            f"/api/tasks/submissions/{submission_id}/comments", headers=user_h
        )
    ).json()
    assert comments == []

    # повторная сдача (v1.5) и возврат с комментарием → комментарий появляется
    await client.post(f"/api/tasks/{tid}/submissions", headers=user_h, json={"body": "v1.5"})
    tracks = (
        await client.get(f"/api/tasks/{tid}/submissions", headers=admin_h)
    ).json()
    submission_id = tracks[0]["submissions"][-1]["id"]
    ret = await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "return", "comment": "переделать"},
    )
    assert ret.status_code == 200
    assert ret.json()["status"] == "returned"
    comments = (
        await client.get(
            f"/api/tasks/submissions/{submission_id}/comments", headers=user_h
        )
    ).json()
    assert any(c["body"] == "переделать" for c in comments)

    # returned → submitted (повторная сдача) → accepted
    await client.post(f"/api/tasks/{tid}/submissions", headers=user_h, json={"body": "v2"})
    assert (await client.get(f"/api/tasks/{tid}", headers=user_h)).json()[
        "my_status"
    ] == "submitted"
    acc = await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    assert acc.status_code == 200
    assert acc.json()["status"] == "accepted"


async def test_return_notifies_submitter(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """Возврат сдачи на доработку кладёт task_returned в ленту уведомлений
    получателя (клик ведёт на задачу через task_id) — accept ничего не шлёт."""
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)

    task = await _create_task(
        client, admin_h, type="individual", title="Notify me", assignee_ids=[user.id]
    )
    tid = task["id"]
    await client.post(f"/api/tasks/{tid}/submissions", headers=user_h, json={"body": "v1"})
    tracks = (
        await client.get(f"/api/tasks/{tid}/submissions", headers=admin_h)
    ).json()
    assignment_id = tracks[0]["assignment_id"]

    ret = await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "return"},
    )
    assert ret.status_code == 200

    notifications = (
        await client.get("/api/notifications", headers=user_h)
    ).json()["items"]
    returned = [n for n in notifications if n["kind"] == "task_returned"]
    assert len(returned) == 1
    assert returned[0]["task_id"] == tid
    assert returned[0]["room_id"] is None
    assert returned[0]["actor_id"] is None

    # accept не создаёт task_returned повторно.
    await client.post(f"/api/tasks/{tid}/submissions", headers=user_h, json={"body": "v2"})
    await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    notifications = (
        await client.get("/api/notifications", headers=user_h)
    ).json()["items"]
    assert len([n for n in notifications if n["kind"] == "task_returned"]) == 1


async def test_sets_display_name_task_renames_on_submit(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    """Провижининг-флаг (не в TaskCreate — только прямой INSERT, см. provision_second_intake.py):
    сдача такого задания переписывает users.display_name текстом сдачи."""
    from app.models.task import Task, TaskAssignment

    admin = await make_user(role="admin")
    user = await make_user()
    user_h = await _headers(client, user)

    task = Task(
        type="individual", title="Придумай себе имя аргонавта",
        created_by=admin.id, sets_display_name=True,
    )
    session.add(task)
    await session.flush()
    session.add(TaskAssignment(task_id=task.id, user_id=user.id))
    await session.commit()

    resp = await client.post(
        f"/api/tasks/{task.id}/submissions", headers=user_h, json={"body": "  Капитан Крюк  "}
    )
    assert resp.status_code == 201, resp.text

    await session.refresh(user)
    assert user.display_name == "Капитан Крюк"


async def test_regular_task_does_not_touch_display_name(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)

    task = await _create_task(
        client, admin_h, type="individual", title="Обычное", assignee_ids=[user.id],
    )
    await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=user_h, json={"body": "Новое имя"}
    )

    me = await client.get("/api/auth/me", headers=user_h)
    assert me.json()["display_name"] == user.display_name


async def test_submission_must_carry_content(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)
    task = await _create_task(client, admin_h, type="common", title="C")
    empty = await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=user_h, json={}
    )
    assert empty.status_code == 422


async def test_late_flag_when_deadline_passed(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)

    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    task = await _create_task(
        client,
        admin_h,
        type="individual",
        title="Overdue",
        assignee_ids=[user.id],
        deadline_at=past,
    )
    await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=user_h, json={"body": "late"}
    )
    got = (await client.get(f"/api/tasks/{task['id']}", headers=user_h)).json()
    assert got["late"] is True


# --- ростер + персональный дедлайн (ARG-133) ---------------------------------


async def test_common_roster_includes_non_submitters(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    submitter = await make_user(display_name="Сдал")
    silent = await make_user(display_name="Молчит")
    admin_h = await _headers(client, admin)
    submitter_h = await _headers(client, submitter)

    task = await _create_task(client, admin_h, type="common", title="Общая")
    await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=submitter_h, json={"body": "hi"}
    )

    rows = (
        await client.get(f"/api/tasks/{task['id']}/assignments", headers=admin_h)
    ).json()
    by_user = {r["user_id"]: r for r in rows}
    assert submitter.id in by_user
    assert by_user[submitter.id]["assignment_id"] is not None
    assert by_user[submitter.id]["status"] == "submitted"
    # Не сдавал — но всё равно в ростере, с пустым статусом и без строки назначения.
    assert silent.id in by_user
    assert by_user[silent.id]["assignment_id"] is None
    assert by_user[silent.id]["status"] is None
    assert by_user[silent.id]["display_name"] == "Молчит"


async def test_extend_deadline_for_one_participant_only(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    slow = await make_user(display_name="Опаздывает")
    other = await make_user(display_name="Другой")
    admin_h = await _headers(client, admin)
    slow_h = await _headers(client, slow)

    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    future = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    task = await _create_task(
        client, admin_h, type="common", title="С дедлайном", deadline_at=past
    )

    # Продлеваем срок только "slow" — до будущей даты.
    updated = await client.patch(
        f"/api/tasks/{task['id']}/assignments/{slow.id}/deadline",
        headers=admin_h,
        json={"deadline_at": future},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["deadline_at"] is not None

    rows = {
        r["user_id"]: r
        for r in (
            await client.get(f"/api/tasks/{task['id']}/assignments", headers=admin_h)
        ).json()
    }
    # У другого участника дедлайн общий (задачный), не тронут продлением.
    assert rows[other.id]["deadline_at"] == task["deadline_at"]
    assert rows[other.id]["deadline_at"] != rows[slow.id]["deadline_at"]

    # Сдача "slow" после ИЗНАЧАЛЬНОГО (прошедшего) дедлайна, но до продлённого —
    # не считается поздней, потому что эффективный дедлайн для него сдвинут.
    submitted = await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=slow_h, json={"body": "вовремя"}
    )
    assert submitted.status_code == 201, submitted.text
    got = (await client.get(f"/api/tasks/{task['id']}", headers=slow_h)).json()
    assert got["late"] is False


async def test_extend_deadline_rejected_for_non_common(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)

    task = await _create_task(
        client, admin_h, type="individual", title="Инд", assignee_ids=[user.id]
    )
    resp = await client.patch(
        f"/api/tasks/{task['id']}/assignments/{user.id}/deadline",
        headers=admin_h,
        json={"deadline_at": None},
    )
    assert resp.status_code == 400


async def test_extend_deadline_requires_admin(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user()
    other = await make_user()
    user_h = await _headers(client, user)
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)

    task = await _create_task(client, admin_h, type="common", title="Общая")
    resp = await client.patch(
        f"/api/tasks/{task['id']}/assignments/{other.id}/deadline",
        headers=user_h,
        json={"deadline_at": None},
    )
    assert resp.status_code == 403


# --- очередь ревью (ARG-134) --------------------------------------------------


async def test_review_queue_lists_pending_submissions_across_tasks(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    plan = (
        await client.post(
            "/api/admin/plans",
            headers=admin_h,
            json={"name": "Огонь", "price": 9000, "description": ""},
        )
    ).json()
    a = await make_user(display_name="Первый", plan_id=plan["id"])
    b = await make_user(display_name="Второй")  # без тарифа
    a_h = await _headers(client, a)
    b_h = await _headers(client, b)

    task1 = await _create_task(client, admin_h, type="common", title="Задача 1")
    task2 = await _create_task(
        client, admin_h, type="individual", title="Задача 2", assignee_ids=[b.id]
    )

    await client.post(f"/api/tasks/{task1['id']}/submissions", headers=a_h, json={"body": "x"})
    await client.post(f"/api/tasks/{task2['id']}/submissions", headers=b_h, json={"body": "y"})

    queue = (await client.get("/api/admin/review-queue", headers=admin_h)).json()
    ids = {(q["task_id"], q["user_id"]) for q in queue}
    assert (task1["id"], a.id) in ids
    assert (task2["id"], b.id) in ids

    # Тариф сдавшего — для группировки очереди на фронте; без тарифа — null.
    row_a = next(q for q in queue if q["user_id"] == a.id)
    row_b = next(q for q in queue if q["user_id"] == b.id)
    assert row_a["plan_id"] == plan["id"]
    assert row_a["plan_name"] == "Огонь"
    assert row_b["plan_id"] is None
    assert row_b["plan_name"] is None

    # Приняли одну — из очереди она пропадает.
    row = next(q for q in queue if q["task_id"] == task1["id"])
    await client.post(
        f"/api/tasks/assignments/{row['assignment_id']}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    queue_after = (await client.get("/api/admin/review-queue", headers=admin_h)).json()
    assert task1["id"] not in {q["task_id"] for q in queue_after}
    assert task2["id"] in {q["task_id"] for q in queue_after}


async def test_review_queue_requires_admin(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user()
    user_h = await _headers(client, user)
    resp = await client.get("/api/admin/review-queue", headers=user_h)
    assert resp.status_code == 403


# --- прогресс / внимание -----------------------------------------------------


async def test_progress_and_attention(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)

    # Базовый прогресс (БД тестов общая — common-задачи из других тестов копятся,
    # поэтому меряем прирост, а не абсолют).
    base = (await client.get("/api/tasks", headers=user_h)).json()["progress"]

    # 1 общая + 1 индивидуальная задача юзеру → total прирастает на 2.
    common = await _create_task(client, admin_h, type="common", title="C")
    indiv = await _create_task(
        client, admin_h, type="individual", title="I", assignee_ids=[user.id]
    )

    listed = (await client.get("/api/tasks", headers=user_h)).json()
    assert listed["progress"]["total"] == base["total"] + 2
    assert listed["progress"]["done"] == base["done"]
    # Непочатая общая задача попадает в «требует внимания».
    assert listed["attention_count"] >= 1

    # Сдаём и принимаем индивидуальную → done растёт.
    tracks = (
        await client.get(f"/api/tasks/{indiv['id']}/submissions", headers=admin_h)
    )
    await client.post(
        f"/api/tasks/{indiv['id']}/submissions", headers=user_h, json={"body": "x"}
    )
    tracks = (
        await client.get(f"/api/tasks/{indiv['id']}/submissions", headers=admin_h)
    ).json()
    assignment_id = tracks[0]["assignment_id"]
    await client.post(
        f"/api/tasks/assignments/{assignment_id}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    listed2 = (await client.get("/api/tasks", headers=user_h)).json()
    assert listed2["progress"]["done"] == base["done"] + 1

    # Возврат общей задачи → attention отражает returned.
    await client.post(
        f"/api/tasks/{common['id']}/submissions", headers=user_h, json={"body": "c1"}
    )
    ctracks = (
        await client.get(f"/api/tasks/{common['id']}/submissions", headers=admin_h)
    ).json()
    caid = ctracks[0]["assignment_id"]
    await client.post(
        f"/api/tasks/assignments/{caid}/review",
        headers=admin_h,
        json={"action": "return", "comment": "again"},
    )
    listed3 = (await client.get("/api/tasks", headers=user_h)).json()
    assert listed3["attention_count"] >= 1


async def test_attention_count_tracks_assignments(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """Бейдж = число незакрытых назначений юзера; приём уменьшает, выдача — растит."""
    admin = await make_user(role="admin")
    user = await make_user()
    admin_h = await _headers(client, admin)
    user_h = await _headers(client, user)

    # БД тестов общая (common-задачи копятся) — меряем прирост от базового.
    base = (await client.get("/api/tasks", headers=user_h)).json()["attention_count"]

    # Выдача индивидуальной задачи ('assigned') сразу учитывается.
    indiv = await _create_task(
        client, admin_h, type="individual", title="A", assignee_ids=[user.id]
    )
    after_assign = (await client.get("/api/tasks", headers=user_h)).json()[
        "attention_count"
    ]
    assert after_assign == base + 1

    # Сдача ('submitted') не спадает — задача всё ещё «в работе» до приёма.
    await client.post(
        f"/api/tasks/{indiv['id']}/submissions", headers=user_h, json={"body": "x"}
    )
    after_submit = (await client.get("/api/tasks", headers=user_h)).json()[
        "attention_count"
    ]
    assert after_submit == base + 1

    # Приём ('accepted') → счётчик уменьшается обратно к базовому.
    tracks = (
        await client.get(f"/api/tasks/{indiv['id']}/submissions", headers=admin_h)
    ).json()
    await client.post(
        f"/api/tasks/assignments/{tracks[0]['assignment_id']}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    after_accept = (await client.get("/api/tasks", headers=user_h)).json()[
        "attention_count"
    ]
    assert after_accept == base


# --- календарь: авто-событие дедлайна с адресной видимостью ------------------


async def test_deadline_calendar_event_visibility(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    assignee = await make_user()
    outsider = await make_user()
    admin_h = await _headers(client, admin)
    assignee_h = await _headers(client, assignee)
    outsider_h = await _headers(client, outsider)

    deadline = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    task = await _create_task(
        client,
        admin_h,
        type="individual",
        title="WithDeadline",
        assignee_ids=[assignee.id],
        deadline_at=deadline,
    )

    def _task_event_ids(events: list[dict]) -> set[int]:
        return {e["id"] for e in events if e.get("task_id") == task["id"]}

    # Адресат и админ видят дедлайн-событие; посторонний — нет.
    assignee_events = (
        await client.get("/api/calendar/events", headers=assignee_h)
    ).json()
    admin_events = (await client.get("/api/calendar/events", headers=admin_h)).json()
    outsider_events = (
        await client.get("/api/calendar/events", headers=outsider_h)
    ).json()
    assert _task_event_ids(assignee_events)
    assert _task_event_ids(admin_events)
    assert not _task_event_ids(outsider_events)

    # Поштучно посторонний тоже получает 403.
    ev_id = next(iter(_task_event_ids(assignee_events)))
    assert (
        await client.get(f"/api/calendar/events/{ev_id}", headers=outsider_h)
    ).status_code == 403

    # Снятие дедлайна удаляет событие.
    await client.patch(
        f"/api/tasks/{task['id']}", headers=admin_h, json={"deadline_at": None}
    )
    after = (await client.get("/api/calendar/events", headers=assignee_h)).json()
    assert not _task_event_ids(after)


async def test_common_deadline_event_visible_to_all(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    member = await make_user()
    admin_h = await _headers(client, admin)
    member_h = await _headers(client, member)

    deadline = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    task = await _create_task(
        client, admin_h, type="common", title="CommonDL", deadline_at=deadline
    )
    events = (await client.get("/api/calendar/events", headers=member_h)).json()
    assert any(e.get("task_id") == task["id"] for e in events)


# --- агрегаты для админа (список задач + календарь) --------------------------


async def test_admin_list_counts(client: AsyncClient, make_user: MakeUser) -> None:
    """Список задач у админа несёт submitted/unreviewed/total_recipients.

    unreviewed = сдано и ещё не отревьюено; total_recipients = число адресатов
    (individual) или число участников (common).
    """
    admin = await make_user(role="admin")
    a = await make_user()
    b = await make_user()
    admin_h = await _headers(client, admin)
    a_h = await _headers(client, a)

    task = await _create_task(
        client,
        admin_h,
        type="individual",
        title="Counts",
        assignee_ids=[a.id, b.id],
    )
    # Один из двух адресатов сдал → submitted=1, unreviewed=1, total=2.
    await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=a_h, json={"body": "x"}
    )

    items = (await client.get("/api/tasks", headers=admin_h)).json()["items"]
    row = next(t for t in items if t["id"] == task["id"])
    assert row["submitted_count"] == 1
    assert row["unreviewed_count"] == 1
    assert row["total_recipients"] == 2

    # Приняли → уже не «на проверке»: unreviewed падает до 0, submitted остаётся.
    tracks = (
        await client.get(f"/api/tasks/{task['id']}/submissions", headers=admin_h)
    ).json()
    aid = next(t["assignment_id"] for t in tracks if t["user_id"] == a.id)
    await client.post(
        f"/api/tasks/assignments/{aid}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    items2 = (await client.get("/api/tasks", headers=admin_h)).json()["items"]
    row2 = next(t for t in items2 if t["id"] == task["id"])
    assert row2["submitted_count"] == 1
    assert row2["unreviewed_count"] == 0


async def test_calendar_deadline_event_enrichment(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """Дедлайн-события обогащены: участник видит task_done, админ — прогресс сдачи."""
    admin = await make_user(role="admin")
    assignee = await make_user()
    admin_h = await _headers(client, admin)
    assignee_h = await _headers(client, assignee)

    deadline = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    task = await _create_task(
        client,
        admin_h,
        type="individual",
        title="Enriched",
        assignee_ids=[assignee.id],
        deadline_at=deadline,
    )

    def _ev(events: list[dict]) -> dict:
        return next(e for e in events if e.get("task_id") == task["id"])

    # До сдачи: у участника task_done=False; у админа прогресс 0 из 1.
    assignee_ev = _ev(
        (await client.get("/api/calendar/events", headers=assignee_h)).json()
    )
    admin_ev = _ev((await client.get("/api/calendar/events", headers=admin_h)).json())
    assert assignee_ev["task_done"] is False
    assert assignee_ev["task_submitted_count"] is None  # чужой прогресс не раскрываем
    assert admin_ev["task_submitted_count"] == 0
    assert admin_ev["task_total_count"] == 1

    # Сдал и принят → у участника task_done=True; у админа сдали 1 из 1.
    await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=assignee_h, json={"body": "x"}
    )
    tracks = (
        await client.get(f"/api/tasks/{task['id']}/submissions", headers=admin_h)
    ).json()
    await client.post(
        f"/api/tasks/assignments/{tracks[0]['assignment_id']}/review",
        headers=admin_h,
        json={"action": "accept"},
    )
    assignee_ev2 = _ev(
        (await client.get("/api/calendar/events", headers=assignee_h)).json()
    )
    admin_ev2 = _ev((await client.get("/api/calendar/events", headers=admin_h)).json())
    assert assignee_ev2["task_done"] is True
    assert admin_ev2["task_submitted_count"] == 1
    assert admin_ev2["task_total_count"] == 1

    dashboard = await client.get("/api/dashboard", headers=assignee_h)
    assert dashboard.status_code == 200, dashboard.text
    assert _ev(dashboard.json()["upcoming_events"]) == assignee_ev2

    # Деталь сохраняет значения по умолчанию даже для принятого задания.
    for headers in (assignee_h, admin_h):
        detail = await client.get(f"/api/calendar/events/{assignee_ev2['id']}", headers=headers)
        assert detail.status_code == 200, detail.text
        assert detail.json()["task_done"] is False
        assert detail.json()["task_submitted_count"] is None
        assert detail.json()["task_total_count"] is None


# --- доступ к медиа сдачи ----------------------------------------------------


async def test_submission_media_access(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    owner = await make_user()
    outsider = await make_user()
    admin_h = await _headers(client, admin)
    owner_h = await _headers(client, owner)
    outsider_h = await _headers(client, outsider)

    # individual: медиа сдачи доступно владельцу и админу, но не постороннему.
    indiv = await _create_task(
        client, admin_h, type="individual", title="M", assignee_ids=[owner.id]
    )
    asset = await _make_asset(session, owner.id)
    resp = await client.post(
        f"/api/tasks/{indiv['id']}/submissions",
        headers=owner_h,
        json={"body": "with file", "attachment_ids": [asset.id]},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["attachments"], "attachments должны резолвиться"

    assert (
        await client.get(f"/api/media/{asset.id}", headers=owner_h)
    ).status_code == 200
    assert (
        await client.get(f"/api/media/{asset.id}", headers=admin_h)
    ).status_code == 200
    assert (
        await client.get(f"/api/media/{asset.id}", headers=outsider_h)
    ).status_code == 403

    # common: медиа сдачи доступно любому участнику.
    common = await _create_task(client, admin_h, type="common", title="CM")
    casset = await _make_asset(session, owner.id)
    await client.post(
        f"/api/tasks/{common['id']}/submissions",
        headers=owner_h,
        json={"attachment_ids": [casset.id]},
    )
    assert (
        await client.get(f"/api/media/{casset.id}", headers=outsider_h)
    ).status_code == 200


async def test_attach_foreign_asset_rejected(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    owner = await make_user()
    other = await make_user()
    admin_h = await _headers(client, admin)
    other_h = await _headers(client, other)

    common = await _create_task(client, admin_h, type="common", title="X")
    asset = await _make_asset(session, owner.id)  # принадлежит owner, не other
    resp = await client.post(
        f"/api/tasks/{common['id']}/submissions",
        headers=other_h,
        json={"body": "steal", "attachment_ids": [asset.id]},
    )
    assert resp.status_code == 404


async def test_admin_intake_filter_covers_individual_tasks(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """ARG-168: GET /api/tasks?intake_id= режет и индивидуальные задачи (intake_id=NULL
    на самой задаче) — по потоку исполнителей; без параметра админ видит всё."""
    admin = await make_user(role="admin")
    in_a = await make_user()
    in_b = await make_user(intake_starts_on=date.today() - timedelta(days=137))
    assert in_a.intake_id != in_b.intake_id
    admin_h = await _headers(client, admin)

    task_a = await _create_task(
        client, admin_h, type="individual", title="A-only", assignee_ids=[in_a.id]
    )
    task_b = await _create_task(
        client, admin_h, type="individual", title="B-only", assignee_ids=[in_b.id]
    )

    async def ids(**params: object) -> set[int]:
        resp = await client.get("/api/tasks", headers=admin_h, params=params)
        assert resp.status_code == 200, resp.text
        return {t["id"] for t in resp.json()["items"]}

    assert {task_a["id"], task_b["id"]} <= await ids()
    only_a = await ids(intake_id=in_a.intake_id)
    assert task_a["id"] in only_a and task_b["id"] not in only_a
    only_b = await ids(intake_id=in_b.intake_id)
    assert task_b["id"] in only_b and task_a["id"] not in only_b


@pytest.mark.parametrize("scenario", ["admin", "muted", "participant", "self", "forbidden"])
async def test_admin_task_comment_notification(
    client: AsyncClient,
    make_user: MakeUser,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    admin = await make_user(role="admin")
    owner = admin if scenario == "self" else await make_user()
    outsider = await make_user()
    admin_h = await _headers(client, admin)
    owner_h = await _headers(client, owner)
    task = await _create_task(
        client, admin_h, type="individual", title="Feedback", assignee_ids=[owner.id]
    )
    submission = await client.post(
        f"/api/tasks/{task['id']}/submissions", headers=owner_h, json={"body": "Done"}
    )
    assert submission.status_code == 201, submission.text
    if scenario == "muted":
        owner.settings = {"notifications": {"push_enabled": False}}
        await session.commit()

    calls: list[tuple[int, dict]] = []
    monkeypatch.setattr(
        push_service, "enqueue_push", lambda uid, payload: calls.append((uid, payload))
    )
    author_h = owner_h if scenario == "participant" else admin_h
    if scenario == "forbidden":
        author_h = await _headers(client, outsider)
    response = await client.post(
        f"/api/tasks/submissions/{submission.json()['id']}/comments",
        headers=author_h,
        json={"body": "Посмотрите ещё раз"},
    )
    if scenario == "forbidden":
        assert response.status_code == 403, response.text
    else:
        assert response.status_code == 201, response.text

    feed = await client.get("/api/notifications", headers=owner_h)
    assert feed.status_code == 200, feed.text
    comments = [n for n in feed.json()["items"] if n["kind"] == "task_comment"]
    if scenario in ("admin", "muted"):
        assert len(comments) == 1
        assert comments[0]["task_id"] == task["id"]
        assert comments[0]["read_at"] is None
    else:
        assert comments == []
    if scenario == "admin":
        assert len(calls) == 1
        uid, payload = calls[0]
        assert uid == owner.id
        assert payload["url"] == f"/tasks/{task['id']}"
        assert payload["body"] == task["title"]
    else:
        assert calls == []
    if owner.id != admin.id:
        admin_feed = await client.get("/api/notifications", headers=admin_h)
        assert not any(n["kind"] == "task_comment" for n in admin_feed.json()["items"])
