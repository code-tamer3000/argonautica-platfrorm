"""Copy confirmed applications with their original terms into the scoped commerce schema."""

import asyncio
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal


@dataclass(frozen=True)
class ApplicationBackfillResult:
    copied: int
    already_present: int
    missing_expedition: int
    missing_account: int
    missing_plan: int
    unresolved_snapshot: int


async def backfill_confirmed_applications(session: AsyncSession) -> ApplicationBackfillResult:
    # IDs are copied explicitly. Serialize copies and protect the sequence advance.
    await session.execute(
        text("LOCK TABLE commerce.intake_applications IN SHARE ROW EXCLUSIVE MODE")
    )
    counts = (await session.execute(text("""
        WITH candidates AS (
            SELECT a.*, expedition.id AS target_expedition_id, account.id AS target_user_id,
                   plan.id AS target_plan_id, snapshot.prices,
                   CASE
                       WHEN expedition.id IS NULL THEN 'missing_expedition'
                       WHEN a.user_id IS NOT NULL AND account.id IS NULL THEN 'missing_account'
                       WHEN a.plan_id IS NOT NULL AND plan.id IS NULL THEN 'missing_plan'
                       WHEN snapshot.invalid THEN 'unresolved_snapshot'
                   END AS exception
            FROM public.intake_applications AS a
            LEFT JOIN expeditions.expeditions AS expedition ON expedition.id = a.intake_id
            LEFT JOIN identity.users AS account ON account.id = a.user_id
            LEFT JOIN commerce.plans AS plan
                ON plan.expedition_id = expedition.id AND plan.legacy_plan_id = a.plan_id
            CROSS JOIN LATERAL (
                SELECT COALESCE(
                    jsonb_object_agg(mapped.id::text, price.value)
                        FILTER (WHERE mapped.id IS NOT NULL),
                    '{}'::jsonb
                ) AS prices,
                count(*) <> count(mapped.id) OR COALESCE(
                    jsonb_typeof(a.price_snapshot) NOT IN ('object', 'null'), false
                ) AS invalid
                FROM jsonb_each(
                    CASE WHEN jsonb_typeof(a.price_snapshot) = 'object'
                         THEN a.price_snapshot ELSE '{}'::jsonb END
                ) AS price
                LEFT JOIN commerce.plans AS mapped
                    ON mapped.expedition_id = expedition.id
                   AND mapped.legacy_plan_id::text = price.key
            ) AS snapshot
            WHERE a.status = 'confirmed'
        ),
        copied AS (
            INSERT INTO commerce.intake_applications (
                id, tg_id, tg_username, tg_first_name, tg_last_name, status, about, plan_id,
                receipt_file_id, receipt_kind, user_id, created_at, updated_at, offer_accepted_at,
                offer_version, payment_deadline_at, expired_at, submitted_at, accepted_at,
                plan_chosen_at, receipt_at, confirmed_at, price_snapshot, expedition_id,
                applicant_kind
            )
            SELECT id, tg_id, tg_username, tg_first_name, tg_last_name, status, about,
                   target_plan_id,
                   receipt_file_id, receipt_kind, target_user_id, created_at, updated_at,
                   offer_accepted_at, offer_version, payment_deadline_at, expired_at, submitted_at,
                   accepted_at, plan_chosen_at, receipt_at, confirmed_at,
                   CASE WHEN jsonb_typeof(price_snapshot) = 'object'
                        THEN prices ELSE price_snapshot END,
                   target_expedition_id, applicant_kind
            FROM candidates
            WHERE exception IS NULL
            ON CONFLICT (id) DO NOTHING
            RETURNING id
        )
        SELECT (SELECT count(*) FROM copied) AS copied,
               count(*) FILTER (WHERE exception IS NULL) - (SELECT count(*) FROM copied)
                   AS already_present,
               count(*) FILTER (WHERE exception = 'missing_expedition') AS missing_expedition,
               count(*) FILTER (WHERE exception = 'missing_account') AS missing_account,
               count(*) FILTER (WHERE exception = 'missing_plan') AS missing_plan,
               count(*) FILTER (WHERE exception = 'unresolved_snapshot') AS unresolved_snapshot
        FROM candidates
    """))).mappings().one()
    if counts["copied"]:
        await session.execute(text("""
            SELECT setval(
                'commerce.intake_applications_id_seq',
                GREATEST(
                    (SELECT max(id) FROM commerce.intake_applications),
                    (SELECT last_value FROM commerce.intake_applications_id_seq)
                )
            )
        """))
    return ApplicationBackfillResult(**counts)


async def main() -> None:
    async with SessionLocal.begin() as session:
        result = await backfill_confirmed_applications(session)
    print(result)


if __name__ == "__main__":
    asyncio.run(main())
