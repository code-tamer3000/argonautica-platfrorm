"""Загрузка связей и сборка ответов с материалами базы знаний."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kb import KbItem
from app.schemas.kb import KbItemOut
from app.schemas.media import PlaylistOut
from app.services.kb import attached_media_ids, attached_plan_ids
from app.services.media import resolve_playlists


def _to_out(
    item: KbItem,
    media_ids: list[int],
    plan_ids: list[int],
    playlist: PlaylistOut | None,
) -> KbItemOut:
    out = KbItemOut.model_validate(item)
    out.media_asset_ids = media_ids
    out.plan_ids = plan_ids
    out.playlist = playlist
    return out


async def load_kb_item_output(
    session: AsyncSession, item: KbItem, *, plan_ids: list[int] | None = None
) -> KbItemOut:
    """При создании ответ возвращает тарифы в том виде, в каком они переданы."""
    item_ids = [item.id]
    media = await attached_media_ids(session, item_ids)
    if plan_ids is None:
        plans = await attached_plan_ids(session, item_ids)
        plan_ids = plans.get(item.id, [])
    playlist = None
    if item.playlist_id is not None:
        playlists = await resolve_playlists(session, [item.playlist_id])
        playlist = playlists.get(item.playlist_id)
    return _to_out(item, media.get(item.id, []), plan_ids, playlist)


async def load_kb_item_outputs(session: AsyncSession, items: list[KbItem]) -> list[KbItemOut]:
    """Загрузить связи для всей выдачи перед сборкой ответов."""
    item_ids = [item.id for item in items]
    media = await attached_media_ids(session, item_ids)
    plans = await attached_plan_ids(session, item_ids)
    playlist_ids = [item.playlist_id for item in items if item.playlist_id is not None]
    playlists = await resolve_playlists(session, playlist_ids)
    return [
        _to_out(
            item,
            media.get(item.id, []),
            plans.get(item.id, []),
            playlists.get(item.playlist_id) if item.playlist_id else None,
        )
        for item in items
    ]
