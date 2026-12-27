"""Маршруты плейлистов."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.media import MediaAsset
from app.models.playlist import Playlist
from app.models.user import User
from app.schemas.media import (
    PlaylistCreateRequest,
    PlaylistListOut,
    PlaylistOut,
    PlaylistUpdateRequest,
)
from app.services.media import (
    assert_media_access,
    assert_playlist_editor,
    build_playlist_out,
    create_playlist,
    remove_playlist_track,
    rename_playlist,
    set_playlist_cover,
)

router = APIRouter(prefix="/api/media")


@router.post("/playlists", response_model=PlaylistOut, status_code=201)
async def create_playlist_endpoint(
    body: PlaylistCreateRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PlaylistOut:
    """Создать плейлист из уже загруженных аудио-ассетов (docs/FILES.md «Плейлист»).

    Плейлист сам по себе ничему не прикреплён — следующий запрос (отправка
    сообщения / создание задачи или материала КБ с `playlist_id`) привязывает его
    к носителю, который и определяет права на чтение (см. `assert_media_access`).
    """
    playlist = await create_playlist(
        session,
        current_user,
        title=body.title,
        cover_media_id=body.cover_media_id,
        tracks=[
            (t.media_asset_id, t.title, t.artist, t.duration) for t in body.tracks
        ],
    )
    await session.commit()
    return await build_playlist_out(session, playlist)


@router.get("/playlists", response_model=PlaylistListOut)
async def list_playlists(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str | None, Query(description="Поиск по названию")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> PlaylistListOut:
    """Плейлисты, которые смотрящий может прикрепить повторно (пикер «выбрать
    существующий», docs/FILES.md «Плейлист»).

    Область видимости ровно та же, что у чтения одного плейлиста не-автором:
    свой плейлист — всегда, чужой — только если есть доступ к его трекам, то
    есть он прикреплён к носителю, который юзер и так видит (сообщение в его
    комнате, видимая задача, опубликованный материал). Считаем тем же
    `assert_media_access`, а не отдельным условием: одна точка истины, иначе
    пикер стал бы дырой в обход авторизации носителя (IDOR — угроза №1).

    Фильтрация поштучная (сначала кандидаты, потом проверка каждого) — на
    масштабе платформы в десятки плейлистов это дешевле, чем городить общий
    SQL по всем четырём типам носителей.
    """
    stmt = select(Playlist).order_by(Playlist.id.desc())
    if q:
        stmt = stmt.where(Playlist.title.ilike(f"%{q}%"))
    candidates = list((await session.execute(stmt)).scalars().all())

    items: list[PlaylistOut] = []
    for playlist in candidates:
        if len(items) >= limit:
            break
        out = await build_playlist_out(session, playlist)
        if playlist.created_by != current_user.id:
            if not out.tracks:
                continue
            asset = await session.get(MediaAsset, out.tracks[0].asset_id)
            if asset is None:
                continue
            try:
                await assert_media_access(session, asset, current_user)
            except HTTPException:
                continue
        items.append(out)
    return PlaylistListOut(items=items)


@router.get("/playlists/{playlist_id}", response_model=PlaylistOut)
async def get_playlist(
    playlist_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PlaylistOut:
    """Прочитать плейлист напрямую (например, перед прикреплением к следующему
    носителю — автор ещё не привязал его никуда, поэтому доступ разрешён создателю
    без проверки носителя; иначе — как обычно, через media asset первого трека)."""
    playlist = await session.get(Playlist, playlist_id)
    if playlist is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Playlist not found")
    if playlist.created_by != current_user.id:
        first_asset_id = None
        result = await build_playlist_out(session, playlist)
        if result.tracks:
            first_asset_id = result.tracks[0].asset_id
        if first_asset_id is not None:
            asset = await session.get(MediaAsset, first_asset_id)
            if asset is not None:
                await assert_media_access(session, asset, current_user)
        else:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this playlist")
        return result
    return await build_playlist_out(session, playlist)


@router.patch("/playlists/{playlist_id}", response_model=PlaylistOut)
async def update_playlist_endpoint(
    playlist_id: int,
    body: PlaylistUpdateRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PlaylistOut:
    """Переименовать и/или сменить обложку — автор или админ (ARG-139, «3 точки»
    в PlaylistCard). Поля применяются только если реально переданы (exclude_unset)."""
    playlist = await assert_playlist_editor(session, playlist_id, current_user)
    changes = body.model_dump(exclude_unset=True)
    if "title" in changes and changes["title"] is not None:
        await rename_playlist(session, playlist, changes["title"])
    if "cover_media_id" in changes:
        await set_playlist_cover(session, playlist, changes["cover_media_id"])
    await session.commit()
    return await build_playlist_out(session, playlist)


@router.delete("/playlists/{playlist_id}/tracks/{track_id}", response_model=PlaylistOut)
async def remove_playlist_track_endpoint(
    playlist_id: int,
    track_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PlaylistOut:
    """Убрать трек из плейлиста — автор или админ; минимум один трек должен
    остаться (ARG-139, «3 точки» в PlaylistCard)."""
    playlist = await assert_playlist_editor(session, playlist_id, current_user)
    await remove_playlist_track(session, playlist, track_id)
    await session.commit()
    return await build_playlist_out(session, playlist)
