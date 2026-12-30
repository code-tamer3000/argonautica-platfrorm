"""Populate global assignments from the stable account IDs approved for the migration."""

import argparse
import asyncio
from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal
from app.models.platform_admin import PlatformAdmin


async def backfill_platform_admins(session: AsyncSession, user_ids: Sequence[int]) -> None:
    if not user_ids:
        return
    await session.execute(
        insert(PlatformAdmin).on_conflict_do_nothing(index_elements=["user_id"]),
        [{"user_id": user_id} for user_id in sorted(set(user_ids))],
    )


async def run(user_ids: Sequence[int]) -> None:
    async with SessionLocal.begin() as session:
        await backfill_platform_admins(session, user_ids)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, action="append", required=True)
    asyncio.run(run(parser.parse_args().user_id))
