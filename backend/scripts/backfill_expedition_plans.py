"""Copy the shared legacy tariff catalog and assign tariffs to existing participant profiles."""

import asyncio
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal


@dataclass(frozen=True)
class PlanBackfillResult:
    copied_plans: int
    updated_profiles: int
    profiles_without_plan: int


async def backfill_expedition_plans(session: AsyncSession) -> PlanBackfillResult:
    """Populate missing targets in the caller's transaction; retain existing prices and IDs."""
    # The target uses the same IDs as public.intakes during expansion. Guard the
    # sequence advance against concurrent inserts into the target table.
    await session.execute(text("LOCK TABLE expeditions.expeditions IN SHARE ROW EXCLUSIVE MODE"))
    await session.execute(text("""
        INSERT INTO expeditions.expeditions (
            id, name, starts_on, ends_on, welcome_message, graduation_popup_text, created_at
        )
        SELECT id, name, starts_on, ends_on, welcome_message, graduation_popup_text, created_at
        FROM public.intakes
        ON CONFLICT (id) DO NOTHING
    """))
    await session.execute(text("""
        SELECT setval(
            'expeditions.expeditions_id_seq',
            GREATEST(
                (SELECT max(id) FROM expeditions.expeditions),
                (SELECT last_value FROM expeditions.expeditions_id_seq)
            )
        )
    """))

    copied = await session.scalar(text("""
        WITH copied AS (
            INSERT INTO commerce.plans (
                expedition_id, legacy_plan_id, name, price, description, is_active,
                discipline_tracked, created_at, updated_at
            )
            SELECT i.id, p.id, p.name, p.price, p.description, p.is_active,
                   p.discipline_tracked, p.created_at, p.updated_at
            FROM public.intakes AS i
            CROSS JOIN public.plans AS p
            ORDER BY i.id, p.id
            ON CONFLICT ON CONSTRAINT uq_plans_expedition_legacy_plan DO NOTHING
            RETURNING id
        )
        SELECT count(*) FROM copied
    """))

    updated = await session.scalar(text("""
        WITH historical_plans AS (
            SELECT user_id, intake_id, min(plan_id) AS plan_id
            FROM public.intake_applications
            WHERE status = 'confirmed' AND user_id IS NOT NULL AND intake_id IS NOT NULL
            GROUP BY user_id, intake_id
            HAVING count(DISTINCT plan_id) = 1 AND count(*) = count(plan_id)
        ),
        profile_plans AS (
            SELECT p.membership_id, m.expedition_id,
                CASE WHEN u.intake_id = m.expedition_id AND u.role = 'participant'
                     THEN u.plan_id ELSE h.plan_id END AS legacy_plan_id
            FROM expeditions.participants AS p
            JOIN expeditions.memberships AS m ON m.id = p.membership_id
            JOIN public.users AS u ON u.id = m.user_id
            LEFT JOIN historical_plans AS h
                ON h.user_id = m.user_id AND h.intake_id = m.expedition_id
            WHERE p.plan_id IS NULL
        ),
        updated AS (
            UPDATE expeditions.participants AS p
            SET expedition_id = candidate.expedition_id, plan_id = plan.id
            FROM profile_plans AS candidate
            LEFT JOIN commerce.plans AS plan
                ON plan.expedition_id = candidate.expedition_id
               AND plan.legacy_plan_id = candidate.legacy_plan_id
            WHERE p.membership_id = candidate.membership_id AND p.plan_id IS NULL
              AND (plan.id IS NOT NULL OR p.expedition_id IS DISTINCT FROM candidate.expedition_id)
            RETURNING p.membership_id
        )
        SELECT count(*) FROM updated
    """))
    without_plan = await session.scalar(text("""
        SELECT count(*) FROM expeditions.participants WHERE plan_id IS NULL
    """))
    return PlanBackfillResult(
        copied_plans=int(copied),
        updated_profiles=int(updated),
        profiles_without_plan=int(without_plan),
    )


async def main() -> None:
    async with SessionLocal.begin() as session:
        result = await backfill_expedition_plans(session)
    print(
        f"Copied plans={result.copied_plans}, updated profiles={result.updated_profiles}, "
        f"profiles without a plan={result.profiles_without_plan}"
    )


if __name__ == "__main__":
    asyncio.run(main())
