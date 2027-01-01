"""Тесты заведения юзеров админом и обязательной смены временного пароля."""
import re
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app

from .conftest import AddMembership, MakeRoom, MakeUser, auth_headers, login


# Снимок маршрутов админки до переноса: метод, путь, имя операции и статус успеха.
_ADMIN_OPERATIONS = (
    ("get", "/intakes", "list_intakes", "200"),
    ("post", "/intakes", "create_intake", "201"),
    ("patch", "/intakes/{intake_id}", "update_intake", "200"),
    ("patch", "/intakes/{intake_id}/torch", "update_intake_torch", "200"),
    ("get", "/intakes/{intake_id}/stages", "get_intake_stages", "200"),
    ("put", "/intakes/{intake_id}/stages", "set_intake_stages", "200"),
    ("get", "/expedition-context", "get_context", "200"),
    ("put", "/expedition-context", "switch_context", "200"),
    ("get", "/expedition/locks/{element}", "list_expedition_locks", "200"),
    ("get", "/plans", "list_plans", "200"),
    ("post", "/plans", "create_plan", "201"),
    ("patch", "/plans/{plan_id}", "update_plan", "200"),
    ("delete", "/plans/{plan_id}", "delete_plan", "204"),
    ("get", "/users", "list_users", "200"),
    ("post", "/users", "create_user", "201"),
    ("patch", "/users/{user_id}", "update_user", "200"),
    ("post", "/users/{user_id}/limbo", "send_to_limbo", "200"),
    ("delete", "/users/{user_id}", "delete_user", "204"),
    ("get", "/dynamics", "admin_dynamics", "200"),
    ("get", "/review-queue", "review_queue", "200"),
    ("get", "/tasks", "list_task_library", "200"),
    ("post", "/tasks/{task_id}/republish", "republish_task", "201"),
    ("get", "/dynamics/{user_id}/days", "admin_dynamics_user_days", "200"),
    ("post", "/dynamics/credit", "admin_credit_day", "200"),
    ("get", "/journal/programs", "admin_list_programs", "200"),
    ("post", "/journal/programs", "admin_create_program", "201"),
    ("patch", "/journal/programs/{program_id}", "admin_update_program", "200"),
    ("delete", "/journal/programs/{program_id}", "admin_delete_program", "204"),
    ("get", "/feedback", "list_feedback", "200"),
    ("patch", "/feedback/{feedback_id}", "resolve_feedback", "204"),
    ("post", "/notifications/broadcast", "broadcast_notification", "202"),
    ("get", "/notifications/prefs", "notification_prefs_overview", "200"),
    ("get", "/survey", "survey_overview", "200"),
    ("post", "/survey/invite", "invite_to_survey", "204"),
    ("delete", "/survey/invite/{user_id}", "cancel_survey_invite", "204"),
    ("patch", "/survey/gift/{user_id}", "set_survey_gift", "204"),
    ("get", "/torch", "torch_overview", "200"),
    ("post", "/torch/grant", "grant_torch", "204"),
    ("delete", "/torch/grant/{user_id}", "revoke_torch", "204"),
    ("patch", "/torch/stub", "update_torch_stub", "204"),
    ("patch", "/torch/admin", "update_torch_admin", "204"),
)


_SCOPED_ADMIN_OPERATIONS = (
    ("get", "/enrollment", "enrollment_options", "200"),
    ("post", "/enrollment", "enroll_user", "200"),
    ("get", "/expeditions/{expedition_id}/plans", "list_expedition_plans", "200"),
    ("post", "/expeditions/{expedition_id}/plans", "create_expedition_plan", "201"),
    ("patch", "/expeditions/{expedition_id}/plans/{plan_id}", "update_expedition_plan", "200"),
    ("delete", "/expeditions/{expedition_id}/plans/{plan_id}", "delete_expedition_plan", "204"),
)


def test_admin_openapi_operations() -> None:
    paths = app.openapi()["paths"]
    registered = _ADMIN_OPERATIONS + _SCOPED_ADMIN_OPERATIONS
    expected = {(method, "/api/admin" + path) for method, path, _, _ in registered}
    actual = {
        (method, path)
        for path, operations in paths.items()
        if path.startswith("/api/admin/") and not path.startswith("/api/admin/applications")
        for method in operations
    }
    assert actual == expected
    for method, path, name, status_code in registered:
        full_path = "/api/admin" + path
        operation = paths[full_path][method]
        path_suffix = re.sub(r"\W", "_", full_path)
        assert operation["operationId"] == f"{name}{path_suffix}_{method}"
        assert operation["tags"] == ["admin"]
        assert status_code in operation["responses"]


async def test_all_admin_operations_require_admin(client: AsyncClient, make_user: MakeUser) -> None:
    user = await make_user(role="participant")
    tokens = await login(client, user.username, "initpass123")
    headers = auth_headers(tokens["access_token"])

    for method, path, _, _ in _ADMIN_OPERATIONS:
        url = "/api/admin" + re.sub(r"\{[^}]+\}", "1", path)
        response = await client.request(method.upper(), url, headers=headers)
        assert response.status_code == 403, (method, url, response.text)
        assert response.json()["detail"] == "Admin role required"


async def test_non_admin_cannot_create_user(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user(role="participant", password="initpass123")
    tokens = await login(client, user.username, "initpass123")
    resp = await client.post(
        "/api/admin/users",
        headers=auth_headers(tokens["access_token"]),
        json={
            "username": "newbie",
            "display_name": "Newbie",
            "intake_id": user.intake_id,
        },
    )
    assert resp.status_code == 403


async def test_admin_create_user_and_forced_password_change(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin", password="adminpass123")
    admin_tokens = await login(client, admin.username, "adminpass123")

    # Админ заводит юзера — сервер возвращает одноразовый пароль ОДИН раз.
    new_username = f"tg_{uuid.uuid4().hex[:8]}"
    created = await client.post(
        "/api/admin/users",
        headers=auth_headers(admin_tokens["access_token"]),
        json={
            "username": new_username,
            "display_name": "TG User",
            "intake_id": admin.intake_id,
        },
    )
    assert created.status_code == 201
    body = created.json()
    temp_password = body["one_time_password"]
    assert temp_password and body["username"] == new_username

    # Новый юзер логинится по временному паролю...
    user_tokens = await login(client, new_username, temp_password)

    # /me доступен при must_change_password — фронт должен видеть флаг для редиректа.
    me_early = await client.get(
        "/api/auth/me", headers=auth_headers(user_tokens["access_token"])
    )
    assert me_early.status_code == 200
    assert me_early.json()["must_change_password"] is True

    # Остальные защищённые эндпоинты закрыты до смены пароля.
    blocked = await client.get(
        "/api/users", headers=auth_headers(user_tokens["access_token"])
    )
    assert blocked.status_code == 403

    # Смена пароля требует текущий и снимает флаг.
    changed = await client.post(
        "/api/auth/change-password",
        headers=auth_headers(user_tokens["access_token"]),
        json={"current_password": temp_password, "new_password": "brandNew123"},
    )
    assert changed.status_code == 204

    # Теперь /me доступен, флаг снят, и вход идёт по новому паролю.
    fresh = await login(client, new_username, "brandNew123")
    me = await client.get("/api/auth/me", headers=auth_headers(fresh["access_token"]))
    assert me.status_code == 200
    assert me.json()["must_change_password"] is False


async def test_change_password_wrong_current(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user(must_change=True, password="initpass123")
    tokens = await login(client, user.username, "initpass123")
    resp = await client.post(
        "/api/auth/change-password",
        headers=auth_headers(tokens["access_token"]),
        json={"current_password": "WRONG", "new_password": "brandNew123"},
    )
    assert resp.status_code == 400


async def test_duplicate_username_conflict(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin", password="adminpass123")
    tokens = await login(client, admin.username, "adminpass123")
    existing = await make_user(role="participant")
    resp = await client.post(
        "/api/admin/users",
        headers=auth_headers(tokens["access_token"]),
        json={
            "username": existing.username,
            "display_name": "Dup",
            "intake_id": admin.intake_id,
        },
    )
    assert resp.status_code == 409


async def test_admin_list_users_includes_can_create_groups(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """GET /api/admin/users возвращает can_create_groups для каждого пользователя."""
    admin = await make_user(role="admin", password="adminpass123")
    participant = await make_user(role="participant", can_create_groups=False)
    tokens = await login(client, admin.username, "adminpass123")

    resp = await client.get(
        "/api/admin/users",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list)

    # Каждый элемент содержит обязательные admin-поля
    for item in body:
        assert "can_create_groups" in item
        assert "email" in item
        assert "role" in item
        assert "created_at" in item

    # Конкретный участник с can_create_groups=False возвращается с правильным значением
    participant_data = next((u for u in body if u["id"] == participant.id), None)
    assert participant_data is not None
    assert participant_data["can_create_groups"] is False

    # Админ по умолчанию имеет can_create_groups=True
    admin_data = next((u for u in body if u["id"] == admin.id), None)
    assert admin_data is not None
    assert admin_data["can_create_groups"] is True


async def test_non_admin_cannot_list_users(
    client: AsyncClient, make_user: MakeUser
) -> None:
    """GET /api/admin/users возвращает 403 для не-администратора."""
    user = await make_user(role="participant", password="initpass123")
    tokens = await login(client, user.username, "initpass123")
    resp = await client.get(
        "/api/admin/users",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 403


async def test_admin_delete_user_removes_personal_footprint(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    """DELETE /api/admin/users/{id} удаляет юзера, его сообщения, членства и личный канал."""
    from sqlalchemy import select

    from app.models.message import Message
    from app.models.room import Room, RoomMember
    from app.models.user import User

    admin = await make_user(role="admin", password="adminpass123")
    victim = await make_user(role="participant")

    # Личный канал жертвы + групповая комната (создал админ), где жертва — участник.
    personal = await make_room(created_by=victim.id, type="channel", name="Victim")
    personal.is_personal = True
    group = await make_room(created_by=admin.id, type="group")
    await add_membership(group.id, victim.id, "member")
    # Сообщение жертвы в группе.
    session.add(Message(room_id=group.id, sender_id=victim.id, content="hi"))
    await session.commit()

    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{victim.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 204

    # Эндпоинт коммитил в своей сессии. Читаем свежими select-запросами (а не
    # session.get, который вернул бы закешированные в identity-map объекты).
    assert (
        await session.scalar(select(User.id).where(User.id == victim.id))
    ) is None
    assert (
        await session.scalar(select(Room.id).where(Room.id == personal.id))
    ) is None
    assert (
        await session.scalar(
            select(RoomMember).where(RoomMember.user_id == victim.id)
        )
    ) is None
    assert (
        await session.scalar(
            select(Message).where(Message.sender_id == victim.id)
        )
    ) is None


async def test_admin_delete_user_removes_task_assignments(
    client: AsyncClient, make_user: MakeUser, session: AsyncSession
) -> None:
    """DELETE /api/admin/users/{id} не должен падать на FK task_assignments (ARG-92
    intake-бот теперь назначает individual-задания автоматически при регистрации —
    без этой чистки удаление свежего участника роняло транзакцию)."""
    from sqlalchemy import select

    from app.models.task import Task, TaskAssignment, TaskComment, TaskSubmission
    from app.models.user import User

    admin = await make_user(role="admin", password="adminpass123")
    victim = await make_user(role="participant")
    reviewer = await make_user(role="participant")

    task = Task(type="individual", title="T", created_by=admin.id)
    session.add(task)
    await session.flush()
    assignment = TaskAssignment(task_id=task.id, user_id=victim.id)
    session.add(assignment)
    await session.flush()
    submission = TaskSubmission(assignment_id=assignment.id, body="done")
    session.add(submission)
    await session.flush()
    # Комментарий под сдачей жертвы, оставленный ДРУГИМ юзером (ревью админа) —
    # должен уйти вместе со сдачей, а не заблокировать её удаление своим FK.
    session.add(TaskComment(submission_id=submission.id, author_id=reviewer.id, body="ok"))
    await session.commit()

    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{victim.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 204

    assert (await session.scalar(select(User.id).where(User.id == victim.id))) is None
    assert (
        await session.scalar(
            select(TaskAssignment).where(TaskAssignment.user_id == victim.id)
        )
    ) is None
    assert (
        await session.scalar(
            select(TaskSubmission).where(TaskSubmission.id == submission.id)
        )
    ) is None
    assert (
        await session.scalar(
            select(TaskComment).where(TaskComment.submission_id == submission.id)
        )
    ) is None


async def test_admin_cannot_delete_self(
    client: AsyncClient, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin", password="adminpass123")
    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{admin.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 400


async def test_admin_delete_user_blocked_by_owned_content(
    client: AsyncClient,
    make_user: MakeUser,
    session: AsyncSession,
) -> None:
    """Удаление отклоняется 409, если юзер владеет долгоиграющим контентом (статья БЗ)."""
    from app.models.kb import KbItem

    admin = await make_user(role="admin", password="adminpass123")
    author = await make_user(role="participant")
    session.add(KbItem(title="Article", created_by=author.id))
    await session.commit()

    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{author.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 409


async def test_admin_delete_user_not_blocked_by_dm(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    """DM не блокирует удаление — двусторонний, теряет смысл без одного из двоих."""
    from sqlalchemy import select

    from app.models.message import Message
    from app.models.room import Room

    admin = await make_user(role="admin", password="adminpass123")
    victim = await make_user(role="participant")
    peer = await make_user(role="participant")

    dm = await make_room(created_by=victim.id, type="dm", name=None)
    await add_membership(dm.id, victim.id, "member")
    await add_membership(dm.id, peer.id, "member")
    session.add(Message(room_id=dm.id, sender_id=victim.id, content="hi"))
    session.add(Message(room_id=dm.id, sender_id=peer.id, content="hello back"))
    await session.commit()

    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{victim.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 204

    # DM целиком удалён, включая сообщение собеседника (не только жертвы).
    assert (await session.scalar(select(Room.id).where(Room.id == dm.id))) is None
    assert (
        await session.scalar(select(Message).where(Message.room_id == dm.id))
    ) is None


async def test_admin_delete_user_dm_created_by_peer_also_removed(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    """DM найден по членству, а не created_by — удаляется, даже если создал собеседник."""
    from sqlalchemy import select

    from app.models.room import Room

    admin = await make_user(role="admin", password="adminpass123")
    victim = await make_user(role="participant")
    peer = await make_user(role="participant")

    dm = await make_room(created_by=peer.id, type="dm", name=None)
    await add_membership(dm.id, victim.id, "member")
    await add_membership(dm.id, peer.id, "member")
    await session.commit()

    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{victim.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 204
    assert (await session.scalar(select(Room.id).where(Room.id == dm.id))) is None


async def test_admin_delete_user_still_blocked_by_group(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Группы/каналы по-прежнему блокируют — только dm разблокирован."""
    admin = await make_user(role="admin", password="adminpass123")
    owner = await make_user(role="participant")
    room = await make_room(created_by=owner.id, type="group")
    await add_membership(room.id, owner.id, "owner")

    tokens = await login(client, admin.username, "adminpass123")
    resp = await client.delete(
        f"/api/admin/users/{owner.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 409


async def test_non_admin_cannot_delete_user(
    client: AsyncClient, make_user: MakeUser
) -> None:
    user = await make_user(role="participant", password="initpass123")
    victim = await make_user(role="participant")
    tokens = await login(client, user.username, "initpass123")
    resp = await client.delete(
        f"/api/admin/users/{victim.id}",
        headers=auth_headers(tokens["access_token"]),
    )
    assert resp.status_code == 403


async def test_admin_delete_user_rolls_back_cleanup_on_foreign_key_failure(
    client: AsyncClient, make_user: MakeUser, make_room: MakeRoom, session: AsyncSession
) -> None:
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from app.models.message import Message
    from app.models.room import Room
    from app.models.task import Task
    from app.models.user import User

    admin = await make_user(role="admin", password="adminpass123")
    victim = await make_user()
    personal = await make_room(created_by=victim.id, type="channel")
    personal.is_personal = True
    message = Message(room_id=personal.id, sender_id=victim.id, content="must survive")
    # Связь с автором задания обнаружится при удалении users, уже после очистки.
    task = Task(
        type="common",
        title="Blocks user deletion via FK",
        created_by=victim.id,
        intake_id=victim.intake_id,
        is_draft=True,
    )
    session.add_all([message, task])
    await session.commit()

    tokens = await login(client, admin.username, "adminpass123")
    with pytest.raises(IntegrityError):
        await client.delete(
            f"/api/admin/users/{victim.id}",
            headers=auth_headers(tokens["access_token"]),
        )

    assert await session.scalar(select(User.id).where(User.id == victim.id)) == victim.id
    assert await session.scalar(select(Room.id).where(Room.id == personal.id)) == personal.id
    assert await session.scalar(select(Message.id).where(Message.id == message.id)) == message.id
    await session.delete(task)
    await session.commit()
