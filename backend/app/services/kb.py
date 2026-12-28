"""Доступ к материалам базы знаний и операции автора.

Авторизация на КАЖДОМ запросе (CLAUDE.md п.1). Чтение материалов: участник видит
только опубликованные; admin видит любые (в т.ч. черновики). Существование черновика
наружу не раскрываем — для не-admin он 404, а не 403.
"""
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import delete as sa_delete
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import Intake
from app.models.kb import KbCategory, KbItem, KbItemMedia, KbItemPlan, KbVideoProgress
from app.models.media import MediaAsset
from app.models.plan import Plan
from app.models.user import User
from app.schemas.kb import KbItemCreate, KbItemUpdate
from app.services.expedition_scope import selected_intake
from app.services.media import load_attachable_playlist
from app.services.visibility import kb_intake_ids, plan_visibility_clause, plan_visible

_PATCHABLE_FIELDS = {"title", "body", "published", "category_id", "sort_order", "intake_id"}


async def assert_category_exists(
    session: AsyncSession, category_id: int | None
) -> None:
    """Категория (если задана) должна существовать, иначе 404. NULL — валиден."""
    if category_id is None:
        return
    if await session.get(KbCategory, category_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB category not found")


async def load_kb_item(session: AsyncSession, item_id: int) -> KbItem:
    """Материал существует, иначе 404."""
    item = await session.get(KbItem, item_id)
    intake = selected_intake(session)
    if item is None or (intake is not None and item.intake_id not in (None, intake)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB item not found")
    return item


async def assert_kb_item_visible(
    session: AsyncSession, item: KbItem, user: User
) -> None:
    """Не-admin видит только опубликованное; черновик — 404 (не раскрываем).

    Двойной фильтр поток+тариф (ARG-96): материал чужого потока/тарифа — тоже 404,
    тем же принципом «не раскрываем существование».
    """
    if user.role == "admin":
        return
    if not item.published:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB item not found")
    if item.intake_id is not None and item.intake_id not in await kb_intake_ids(
        session, user
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB item not found")
    if not await plan_visible(
        session, KbItemPlan.plan_id, KbItemPlan.kb_item_id, item.id, user.plan_id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB item not found")


async def attached_media_ids(
    session: AsyncSession, item_ids: list[int]
) -> dict[int, list[int]]:
    """kb_item_id -> [media_asset_id, ...] одним запросом (без N+1)."""
    if not item_ids:
        return {}
    rows = await session.execute(
        select(KbItemMedia.kb_item_id, KbItemMedia.media_asset_id)
        .where(KbItemMedia.kb_item_id.in_(item_ids))
        .order_by(KbItemMedia.media_asset_id)
    )
    result: dict[int, list[int]] = {}
    for kb_item_id, media_asset_id in rows.all():
        result.setdefault(kb_item_id, []).append(media_asset_id)
    return result


async def attached_plan_ids(
    session: AsyncSession, item_ids: list[int]
) -> dict[int, list[int]]:
    """kb_item_id -> [plan_id, ...] одним запросом (без N+1). Зеркало attached_media_ids."""
    if not item_ids:
        return {}
    rows = await session.execute(
        select(KbItemPlan.kb_item_id, KbItemPlan.plan_id)
        .where(KbItemPlan.kb_item_id.in_(item_ids))
        .order_by(KbItemPlan.plan_id)
    )
    result: dict[int, list[int]] = {}
    for kb_item_id, plan_id in rows.all():
        result.setdefault(kb_item_id, []).append(plan_id)
    return result


async def _assert_assets_exist(session: AsyncSession, asset_ids: list[int]) -> None:
    """Все переданные media_asset_id должны существовать, иначе 404."""
    if not asset_ids:
        return
    found = await session.execute(
        select(MediaAsset.id).where(MediaAsset.id.in_(asset_ids))
    )
    if set(found.scalars().all()) != set(asset_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")


async def _assert_intake_exists(session: AsyncSession, intake_id: int | None) -> None:
    if intake_id is None:
        return
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Intake not found")


async def _assert_plans_exist(session: AsyncSession, plan_ids: list[int]) -> None:
    if not plan_ids:
        return
    found = await session.execute(select(Plan.id).where(Plan.id.in_(plan_ids)))
    if set(found.scalars().all()) != set(plan_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan not found")


async def _set_item_plans(session: AsyncSession, item_id: int, plan_ids: list[int]) -> None:
    """Полностью заменить набор тарифов материала."""
    await session.execute(sa_delete(KbItemPlan).where(KbItemPlan.kb_item_id == item_id))
    for plan_id in dict.fromkeys(plan_ids):
        session.add(KbItemPlan(kb_item_id=item_id, plan_id=plan_id))


async def list_visible_kb_items(session: AsyncSession, user: User) -> list[KbItem]:
    """Участник видит опубликованные материалы своего потока и тарифа, admin — все."""
    stmt = select(KbItem).order_by(KbItem.sort_order, KbItem.created_at)
    intake = selected_intake(session)
    if intake is not None:
        stmt = stmt.where(or_(KbItem.intake_id.is_(None), KbItem.intake_id == intake))
    if user.role != "admin":
        stmt = stmt.where(
            KbItem.published.is_(True),
            or_(
                KbItem.intake_id.is_(None),
                KbItem.intake_id.in_(await kb_intake_ids(session, user)),
            ),
            plan_visibility_clause(
                KbItemPlan.plan_id, KbItemPlan.kb_item_id, KbItem.id, user.plan_id
            ),
        )

    return list((await session.execute(stmt)).scalars().all())


async def create_kb_item(session: AsyncSession, body: KbItemCreate, author: User) -> KbItem:
    """Создать материал и привязать медиа, тарифы и плейлист."""
    await _assert_assets_exist(session, body.media_asset_ids)
    await assert_category_exists(session, body.category_id)
    await _assert_intake_exists(session, body.intake_id)
    await _assert_plans_exist(session, body.plan_ids)
    if body.playlist_id is not None:
        # Свой плейлист или уже доступный админу (пикер «выбрать существующий»).
        await load_attachable_playlist(session, body.playlist_id, author)

    item = KbItem(
        title=body.title,
        body=body.body,
        published=body.published,
        category_id=body.category_id,
        created_by=author.id,
        intake_id=body.intake_id,
        playlist_id=body.playlist_id,
    )
    session.add(item)
    await session.flush()

    for asset_id in dict.fromkeys(body.media_asset_ids):  # без дублей
        session.add(KbItemMedia(kb_item_id=item.id, media_asset_id=asset_id))
    await _set_item_plans(session, item.id, body.plan_ids)
    await session.flush()
    await session.refresh(item)
    return item


async def update_kb_item(
    session: AsyncSession, item_id: int, body: KbItemUpdate, author: User
) -> KbItem:
    """Применить переданные поля и изменения связей материала."""
    item = await load_kb_item(session, item_id)

    changes = body.model_dump(exclude_unset=True)
    # playlist_id: не передан — не трогаем; id — прикрепить/заменить (та же
    # проверка владения, что при создании); явный null — отцепить.
    if "playlist_id" in changes:
        new_playlist_id = changes["playlist_id"]
        if new_playlist_id is not None:
            await load_attachable_playlist(session, new_playlist_id, author)
        item.playlist_id = new_playlist_id
    if "category_id" in changes:
        await assert_category_exists(session, changes["category_id"])
    if "intake_id" in changes:
        await _assert_intake_exists(session, changes["intake_id"])
    if "plan_ids" in changes and changes["plan_ids"] is not None:
        await _assert_plans_exist(session, changes["plan_ids"])
        await _set_item_plans(session, item.id, changes["plan_ids"])
    for field, value in changes.items():
        if field in _PATCHABLE_FIELDS:
            setattr(item, field, value)
    if changes:
        item.updated_at = datetime.now(UTC)
    await session.flush()
    return item


async def delete_kb_item(session: AsyncSession, item_id: int) -> None:
    """Физически удалить материал, его связи и позиции просмотра."""
    item = await load_kb_item(session, item_id)

    # Сначала дочерние связи (явный bulk-DELETE), затем сам материал — иначе FK.
    await session.execute(
        sa_delete(KbItemMedia).where(KbItemMedia.kb_item_id == item_id)
    )
    await session.execute(
        sa_delete(KbItemPlan).where(KbItemPlan.kb_item_id == item_id)
    )
    await session.execute(
        sa_delete(KbVideoProgress).where(KbVideoProgress.kb_item_id == item_id)
    )
    await session.delete(item)
    await session.flush()


async def attach_kb_media(
    session: AsyncSession, item_id: int, asset_ids: list[int]
) -> KbItem:
    """Идемпотентно привязать существующие медиа к материалу."""
    item = await load_kb_item(session, item_id)
    await _assert_assets_exist(session, asset_ids)

    for asset_id in dict.fromkeys(asset_ids):
        if await session.get(KbItemMedia, (item_id, asset_id)) is None:
            session.add(KbItemMedia(kb_item_id=item_id, media_asset_id=asset_id))
    await session.flush()
    return item


async def detach_kb_media(session: AsyncSession, item_id: int, media_asset_id: int) -> None:
    """Удалить связь материала с медиа и соответствующие позиции просмотра."""
    await load_kb_item(session, item_id)

    link = await session.get(KbItemMedia, (item_id, media_asset_id))
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media not attached to this item")
    await session.delete(link)
    await session.execute(
        sa_delete(KbVideoProgress).where(
            KbVideoProgress.kb_item_id == item_id,
            KbVideoProgress.media_asset_id == media_asset_id,
        )
    )
    await session.flush()
