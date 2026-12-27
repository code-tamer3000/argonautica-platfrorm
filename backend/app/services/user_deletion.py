"""Атомарная очистка личного следа пользователя в транзакции вызывающего кода."""
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, exists, or_, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CompoundSelect

from app.models.calendar import CalendarEvent
from app.models.kb import KbItem, KbItemMedia
from app.models.media import MediaAsset
from app.models.message import Message, MessageAttachment, PinnedMessage
from app.models.room import Room, RoomMember
from app.models.sticker import Sticker, Stickerpack
from app.models.task import TaskAssignment, TaskComment, TaskSubmission, TaskSubmissionMedia
from app.models.user import User


async def delete_user(session: AsyncSession, user_id: int, *, actor_id: int) -> None:
    """Полностью удалить пользователя и его личный след.

    Отказываемся удалять, если юзер владеет ДОЛГОИГРАЮЩИМ/ОБЩИМ контентом (статьи БЗ,
    стикерпаки, события календаря, группы/каналы) — такое нельзя молча стереть, оно
    видно другим. Личный след (членства, состояние прочтения, закрепы, свои сообщения,
    личный канал, DM с любым собеседником) удаляем каскадно в одной транзакции — DM
    двусторонний и без одного из двух участников теряет смысл, поэтому блокером не
    считается.

    Рассчитано на удаление служебных/тестовых учёток.
    """
    if user_id == actor_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Нельзя удалить самого себя")

    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    await _check_shared_content(session, user_id)
    await _delete_messages_and_rooms(session, user_id)
    await _delete_task_activity(session, user_id)
    await _delete_media(session, user)
    await session.delete(user)
    await session.flush()


async def _check_shared_content(session: AsyncSession, user_id: int) -> None:
    # Долгоиграющий контент блокирует удаление — иначе он «повиснет» или исчезнет у всех.
    blockers: list[str] = []
    if await session.scalar(select(exists().where(KbItem.created_by == user_id))):
        blockers.append("статьи базы знаний")
    if await session.scalar(select(exists().where(Stickerpack.created_by == user_id))):
        blockers.append("стикерпаки")
    if await session.scalar(select(exists().where(CalendarEvent.created_by == user_id))):
        blockers.append("события календаря")
    # Группы/каналы, созданные юзером (не личный канал и не dm — те удалим вместе с ним).
    shared_rooms = await session.scalar(
        select(
            exists().where(
                Room.created_by == user_id,
                Room.is_personal.is_(False),
                Room.type != "dm",
            )
        )
    )
    if shared_rooms:
        blockers.append("группы/каналы")
    if blockers:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Нельзя удалить: пользователь владеет контентом ({', '.join(blockers)}). "
            "Сначала переназначьте или удалите его.",
        )


async def _delete_messages_and_rooms(session: AsyncSession, user_id: int) -> None:
    # Личный канал юзера (is_personal) удаляем вместе с ним; собираем его id.
    personal_room_ids = list(
        (
            await session.execute(
                select(Room.id).where(
                    Room.created_by == user_id, Room.is_personal.is_(True)
                )
            )
        )
        .scalars()
        .all()
    )
    # DM юзера — по членству, а не created_by (собеседник мог быть создателем).
    dm_room_ids = list(
        (
            await session.execute(
                select(Room.id)
                .join(RoomMember, RoomMember.room_id == Room.id)
                .where(Room.type == "dm", RoomMember.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    room_ids_to_drop = personal_room_ids + dm_room_ids

    # id сообщений юзера — нужны, чтобы снять ссылки на них перед удалением.
    msg_ids = list(
        (await session.execute(select(Message.id).where(Message.sender_id == user_id)))
        .scalars()
        .all()
    )

    # Снять FK-ссылки на сообщения удаляемого юзера (закрепы, last_read, вложения, треды).
    if msg_ids:
        await session.execute(
            delete(PinnedMessage).where(PinnedMessage.message_id.in_(msg_ids))
        )
        await session.execute(
            delete(MessageAttachment).where(MessageAttachment.message_id.in_(msg_ids))
        )
        await session.execute(
            update(RoomMember)
            .where(RoomMember.last_read_message_id.in_(msg_ids))
            .values(last_read_message_id=None)
        )
        # Ответы в тредах на корни этого юзера — «отвязываем» (правило плоскости тредов).
        await session.execute(
            update(Message)
            .where(Message.thread_root_id.in_(msg_ids))
            .values(thread_root_id=None)
        )
        await session.execute(delete(Message).where(Message.sender_id == user_id))

    # Закрепы, сделанные юзером, и его членства/состояние чтения.
    await session.execute(delete(PinnedMessage).where(PinnedMessage.pinned_by == user_id))
    await session.execute(delete(RoomMember).where(RoomMember.user_id == user_id))

    # Личный канал и dm юзера: их сообщения, закрепы, членства и сами комнаты.
    if room_ids_to_drop:
        room_msg_ids = list(
            (
                await session.execute(
                    select(Message.id).where(Message.room_id.in_(room_ids_to_drop))
                )
            )
            .scalars()
            .all()
        )
        if room_msg_ids:
            await session.execute(
                delete(MessageAttachment).where(
                    MessageAttachment.message_id.in_(room_msg_ids)
                )
            )
            await session.execute(
                delete(PinnedMessage).where(PinnedMessage.message_id.in_(room_msg_ids))
            )
        await session.execute(
            delete(PinnedMessage).where(PinnedMessage.room_id.in_(room_ids_to_drop))
        )
        await session.execute(
            delete(RoomMember).where(RoomMember.room_id.in_(room_ids_to_drop))
        )
        await session.execute(
            delete(Message).where(Message.room_id.in_(room_ids_to_drop))
        )
        await session.execute(delete(Room).where(Room.id.in_(room_ids_to_drop)))


async def _delete_task_activity(session: AsyncSession, user_id: int) -> None:
    # Задачи: свои назначения/сдачи — личный след, как и сообщения выше (не блокер:
    # ARG-92 intake-бот теперь назначает individual-задания автоматически при
    # регистрации, поэтому у любого свежесозданного юзера уже есть task_assignments
    # к моменту, когда /reset может его удалить — без этой чистки FK на
    # task_assignments/task_submissions роняет транзакцию). Комментарии под сдачей
    # могли оставить и другие (ревью админа) — снимаем их тоже, иначе повиснет FK
    # на уже удаляемую сдачу; свои комментарии под ЧУЖИМИ сдачами удаляем отдельно.
    own_assignment_ids = list(
        (
            await session.execute(
                select(TaskAssignment.id).where(TaskAssignment.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    own_submission_ids = (
        list(
            (
                await session.execute(
                    select(TaskSubmission.id).where(
                        TaskSubmission.assignment_id.in_(own_assignment_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        if own_assignment_ids
        else []
    )
    await session.execute(
        delete(TaskComment).where(
            or_(
                TaskComment.author_id == user_id,
                TaskComment.submission_id.in_(own_submission_ids),
            )
        )
    )
    if own_submission_ids:
        await session.execute(
            delete(TaskSubmissionMedia).where(
                TaskSubmissionMedia.submission_id.in_(own_submission_ids)
            )
        )
        await session.execute(
            delete(TaskSubmission).where(TaskSubmission.id.in_(own_submission_ids))
        )
    await session.execute(delete(TaskAssignment).where(TaskAssignment.user_id == user_id))


async def _delete_media(session: AsyncSession, user: User) -> None:
    # Медиа, загруженные юзером. Снимаем его аватар (media_assets.created_by NOT NULL,
    # обнулить нельзя — только удалить актив). Удаляем лишь те активы, что больше
    # НИКЕМ не используются: оставшиеся FK-ссылки (чужие сообщения/БЗ/стикеры) —
    # защитная сеть, которая корректно откатит транзакцию, если что-то ещё висит.
    user.avatar_media_id = None
    await session.flush()
    referenced: CompoundSelect[tuple[Any]] = union(
        select(MessageAttachment.media_asset_id),
        select(KbItemMedia.media_asset_id),
        select(Sticker.image_media_id).where(Sticker.image_media_id.isnot(None)),
        select(User.avatar_media_id).where(User.avatar_media_id.isnot(None)),
    )
    await session.execute(
        delete(MediaAsset).where(
            MediaAsset.created_by == user.id,
            MediaAsset.id.notin_(referenced.scalar_subquery()),
        )
    )
