# Data Model

> Source: docs/archive/DATA_MODEL.md (+ verified against backend/app/models/), restructured 2026-07-06.
> Single source of truth for the DB schema. Every table's columns live here and nowhere else;
> feature docs reference tables but never re-list columns. Behavior lives in the feature docs.

## Conventions

- **id** — `BIGSERIAL` PK. Sequential (not UUID) on purpose: read receipts rely on monotonic ids.
- **Timestamps** — `TIMESTAMPTZ`; `created_at` defaults to `now()`.
- **Strings** — `TEXT` (no length caps without reason).
- **Enums** — `TEXT` + `CHECK` on the allowed set.
- **Soft delete** — `deleted_at` (`NULL` = alive) where applicable; rows not physically removed. Exception: `cabin_entries` are hard-deleted.
- **FKs** — all with explicit referential constraints.

---

## users
Login is **`username`** (the Telegram handle; closed platform, no self-signup — admin provisions). `email` is optional.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| username | TEXT | NOT NULL, UNIQUE | login = TG handle (без `@`); без username у заявителя — `argo_user_<id>` |
| email | TEXT | UNIQUE, NULL | optional |
| tg_id | BIGINT | UNIQUE, NULL | Telegram user id, привязывается **вручную** скриптом `bind_tg_id` (ARG-167) для тех, кто попал на платформу мимо воронки (админы, первый поток). По нему intake-бот находит учётку для «Сменить пароль»; у прошедших воронку источник — `intake_applications.tg_id → user_id`. Не производная от `username` (ник меняется, id — нет). Приоритетнее заявки |
| password_hash | TEXT | NOT NULL | argon2, never plaintext |
| display_name | TEXT | NOT NULL | |
| avatar_url | TEXT | NULL | legacy/external URL (media_id takes priority) |
| avatar_media_id | BIGINT | FK media_assets, NULL | avatar as media asset; presigned-GET on read |
| bio | TEXT | NULL | |
| role | TEXT | NOT NULL, default `'participant'`, CHECK | `'participant'` \| `'admin'` |
| must_change_password | BOOLEAN | NOT NULL, default false | one-time password issued → must change on login |
| can_create_groups | BOOLEAN | NOT NULL, default true | admin can revoke |
| can_access_cabin | BOOLEAN | NOT NULL, default false | grants Cabin; admin has it implicitly. See [CABIN.md](CABIN.md) |
| is_navigator | BOOLEAN | NOT NULL, default false | only meaningful with `role='admin'`: visible/messageable in «начать чат» for every tariff rank of the intake, bypassing the top-2-tariff write rule. See [AUTH.md](AUTH.md), [ROOMS.md](ROOMS.md) |
| diary_public | BOOLEAN | NOT NULL, default false | only meaningful with `role='admin'`: shows this admin's personal diary to participants of their own intake (admin diaries hidden from participants by default). See [AUTH.md](AUTH.md), [ROOMS.md](ROOMS.md) |
| survey_required | BOOLEAN | NOT NULL, default false | exit survey pending → whole platform gated. Cleared on submit. See [SURVEY.md](SURVEY.md) |
| graduated_at | TIMESTAMPTZ | NULL | экспедиция пройдена: set on survey submit, never cleared. Dynamics hidden, Tasks collapse to submitted, Рубка read-only. See [SURVEY.md](SURVEY.md) |
| torch_unlocked | BOOLEAN | NOT NULL, default false | Клуб «Факел» (ARG-54): permanent manual gate, independent of billing — admin flips it per user. See [TORCH.md](TORCH.md) |
| survey_gift_asset_id | BIGINT | FK media_assets, NULL | personal PDF book handed out after the survey |
| intake_id | BIGINT | FK intakes, NULL | cohort the user belongs to; drives the Dynamics 28-day window start. Mandatory in `POST /api/admin/users`; column stays nullable for historical rows (expand/contract) |
| plan_id | BIGINT | FK plans, NULL | tariff the participant signed up under (intake bot, [INTAKE_BOT.md](INTAKE_BOT.md)). Optional — manual admin provisioning doesn't require a plan. Changeable after the fact via `PATCH /api/admin/users/{id}` (e.g. a punitive downgrade) — see [ROOMS.md](ROOMS.md) "Tariff change cleanup" for what does and doesn't need cleanup when it changes |
| limbo_previous_plan_id | BIGINT | FK plans, NULL | Междумирье (see [LIMBO.md](LIMBO.md)): tariff to restore to. NULL together with the two fields below — set as a trio on entry, cleared as a trio on exit |
| limbo_deadline_at | TIMESTAMPTZ | NULL | Междумирье: 5-day cutoff, checked lazily on the participant's next request (`resolve_limbo`) — no scheduler in this codebase |
| limbo_makeup_task_id | BIGINT | FK tasks, NULL | Междумирье: the auto-created "describe the missed period" individual task for this grace period |
| discipline_reset_at | TIMESTAMPTZ | NULL | Точка отсчёта для счётчика поздних сдач задач (ARG-130/ARG-128): NULL = с начала. Пишется при входе/выходе из Междумирья (`POST /users/{id}/limbo`, `apply_plan_change`) — см. [LIMBO.md](LIMBO.md), [TASKS.md](TASKS.md) |
| settings | JSONB | NOT NULL, default `'{}'` | UI prefs; no migration per key |
| created_at | TIMESTAMPTZ | NOT NULL | |
| updated_at | TIMESTAMPTZ | NOT NULL | |

## intakes
Cohort of participants sharing a Dynamics 28-day window start date. One historical intake (`starts_on = 2026-07-02`,
`ends_on = 2026-07-29`) is seeded/corrected by migrations and every existing user is
backfilled onto it. Also the unit of **content isolation** (ARG-96): admin-authored
content (channels, common tasks, KB items) can be scoped to one intake — see
"Content isolation by intake and plan" below.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| name | TEXT | NULL | Optional display name. Blank names use the formatted start date. |
| starts_on | DATE | NOT NULL, UNIQUE | Dynamics window start for every user in this intake |
| ends_on | DATE | NOT NULL | window close date; after it Dynamics is a read-only archive for the intake's users (frozen stats, no new entries/pardons). Independent of the 28-day Dynamics duration — set explicitly, not derived from `starts_on` |
| welcome_message | TEXT | NULL | welcome popup text on first login (ARG-106) — same copy as the news post, set by `scripts/provision_second_intake.py` (`NEWS_BODY`). NULL = no popup (intakes seeded before this feature) |
| graduation_popup_text | TEXT | NULL | own copy of the graduate popup for this intake (ARG-169); NULL = the common text on the client |
| torch_stub_text | TEXT | NULL | own club-gate stub text for this intake (ARG-169); NULL = `torch_settings.stub_text` |
| torch_kb_intake_id | BIGINT | FK intakes ON DELETE SET NULL, NULL | members of this intake with `torch_unlocked` additionally see the KB of that intake (ARG-169); NULL = own KB only |
| created_at | TIMESTAMPTZ | NOT NULL | |

**Cohort-pending gate (ARG-106).** While `today < intake.starts_on`, a participant's own
Рубка (chat, root `/`) and Календарь screens are replaced client-side with a
"N days until start" placeholder (`CohortPending`, N = calendar days, no time-of-day
precision), **never for `role='admin'`** — no backend enforcement, same trust level as any other early-availability UI
state (the participant's own data, not another user's). `GET /api/auth/me` exposes
`intake_starts_on`/`intake_welcome_message` (denormalized, same pattern as
`AdminUserOut.intake_starts_on`) for this and for the welcome popup. The popup's "don't
show again" choice persists as `users.settings.welcome_popup_dismissed` (bool), same
merge-on-`PATCH /auth/me` convention as notification prefs.

There is no explicit open/closed status beyond the date window. The intake bot recruits
into the intake with the largest `starts_on`, including a future intake. Platform admin
filters and their “active” labels instead use the greatest `starts_on <= today` (Moscow
calendar date), via `frontend/src/lib/intakes.ts`. An ended intake remains the default
until the next intake starts; if none has started, filters default to all intakes.
The admin selector in the header and in expedition management shares a server-side
selection. Each login has an independent `expedition_sessions` row, retained across
token refresh. A switch increments its revision and rejects writes from older forms.
A new login restores `users.last_expedition_id` (0 means all, NULL uses the date default).
Future intakes remain available for manual selection. Creating an intake preserves the
admin's current selection, including “all”. Admin API (all under `require_admin`):

- `GET /api/admin/intakes` → intakes newest-first (`starts_on` DESC), each with `user_count`.
  Ordering is unchanged; the first row is the intake bot's recruitment target, not necessarily the platform default.
- `POST /api/admin/intakes` `{starts_on, ends_on, name?}` → 201 with the created intake; 409 when an
  intake with that `starts_on` already exists (UNIQUE); 422 when `ends_on <= starts_on`.
- `PATCH /api/admin/intakes/{id}` `{ends_on}` → move the close date. `starts_on` has no edit
  API on purpose (see ARG-89).
- `GET /api/admin/users?intake_id=<id>` filters users by intake; every `AdminUserOut` carries
  `intake_id` and the denormalized `intake_starts_on` so the admin list groups without a join
  on the client.
- `POST /api/admin/users` requires `intake_id` (400 if it does not exist); `PATCH
  /api/admin/users/{id}` accepts `intake_id` to move a participant between intakes (explicit
  `null` is rejected — a participant may not be left without an intake).

## Content isolation by intake and plan (ARG-96)

Admin-authored content — channels (`rooms.type='channel'`), common tasks
(`tasks.type='common'`), KB items, calendar events (ARG-111) — can be scoped to one
intake and/or a set of plans. Group/dm rooms and individual/pair tasks are
**not** gated by this: they already have explicit membership/assignment, which is
stronger than intake/plan. See [ROOMS.md](ROOMS.md), [TASKS.md](TASKS.md),
[KB.md](KB.md), [CALENDAR.md](CALENDAR.md) for the exact visibility rules.

**Intake (`intake_id`)** — nullable FK to `intakes` on `rooms`, `tasks`, `kb_items`,
`calendar_events`. `NULL` =
visible to every intake (the safe backfill default — all pre-ARG-96 content stays NULL,
except regular non-personal channels/tasks/kb_items, which were backfilled onto the
historical intake). The news channel (`rooms.is_news`) is gated the same way as a regular
channel (ARG-104 — was a platform-wide singleton with `intake_id` always NULL before;
`uq_rooms_news_per_intake` now enforces one news channel per intake, the pre-ARG-104
singleton backfilled onto the historical intake). Personal diary rooms (`rooms.is_personal`)
also keep `intake_id` NULL, but are **not** cross-intake — see "Personal diary rooms" in
[ROOMS.md](ROOMS.md): they're browsable by other users ("Все дневники"), so visibility is
gated by comparing the owner and the viewer directly — same intake only, tariff plays no
role (`diary_visible`, ARG-112 — dropped the ARG-110 rank cascade for diaries on purpose),
not via a column on the room itself.

**Plan (`<entity>_plans`)** — many-to-many, not a column: an empty set of rows = visible to
every plan of the user's intake; a non-empty set = only the listed plans. This is the only
shape that expresses both shared and plan-exclusive content without a second migration once
ARG-26 (what each plan actually includes) lands.

| Table | Columns | Notes |
|---|---|---|
| room_plans | room_id (FK rooms), plan_id (FK plans) | PK (room_id, plan_id) |
| task_plans | task_id (FK tasks), plan_id (FK plans) | PK (task_id, plan_id) |
| kb_item_plans | kb_item_id (FK kb_items), plan_id (FK plans) | PK (kb_item_id, plan_id) |
| calendar_event_plans | calendar_event_id (FK calendar_events), plan_id (FK plans) | PK (calendar_event_id, plan_id) |

Visibility check (`app/services/visibility.py`, `intake_visible` / `plan_visibility_clause` /
`plan_visible`) is a double filter — content must pass **both**: `intake_id IS NULL OR
intake_id = user.intake_id`, AND `<entity>_plans` empty OR contains `user.plan_id`. Applied
in `assert_room_access` (channel branch), `assert_task_visible`/`list_tasks` (common branch),
`assert_kb_item_visible`/`list_items`, `assert_calendar_event_visible`/`list_events` (see
[CALENDAR.md](CALENDAR.md)), and `assert_media_access` (media inherits the
visibility of its carrier — channel message, task, or KB item).

Editing `starts_on` and deleting an intake have no API on purpose — see ARG-89.

## plans
Tariff of the expedition: name, price, description, active flag. Read by the intake bot
directly from the DB (no HTTP round-trip — same pattern as `scripts/telegram_bot.py`
reading `users` directly), so price/name edits apply without a bot redeploy. See
[INTAKE_BOT.md](INTAKE_BOT.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| name | TEXT | NOT NULL | |
| price | INTEGER | NOT NULL | rubles, whole number |
| description | TEXT | NOT NULL, default `''` | shown behind the bot's «Подробнее» button |
| is_active | BOOLEAN | NOT NULL, default true | false hides it from the intake bot's tariff list only — the public `GET /api/plans` (platform's "Все дневники" grouping) does NOT filter on this, so plans with existing holders never lose their group label |
| discipline_tracked | BOOLEAN | NOT NULL, default false | Explicit admin-set flag (ARG-129/ARG-128): this tariff's holders get task-overdue/diary-miss tracking in Dynamics and can be flagged as Междумирье candidates. NOT derived from price/rank (`cohort_plan_ranks` is floating per-cohort) — set deliberately in the tariff admin screen |
| created_at | TIMESTAMPTZ | NOT NULL | |
| updated_at | TIMESTAMPTZ | NOT NULL | |

Full CRUD under `require_admin`: `GET/POST /api/admin/plans`, `PATCH/DELETE
/api/admin/plans/{id}`. Deleting a plan still referenced by `users.plan_id` or
`intake_applications.plan_id` 409s — deactivate instead.

### Scoped tariffs during expansion (ARG-239 / ARG-267)

`commerce.plans.expedition_id` identifies the owning expedition. Imported plans keep
`legacy_plan_id` as provenance. The unique index on `(expedition_id, legacy_plan_id)`
maps legacy references to `commerce.plans.id` and supports expedition-scoped lists.
Use both columns to translate a legacy ID. Keep imported rows available for mapping
and deactivate them when they are withdrawn. New plans have a null `legacy_plan_id`.

After the schema upgrade and membership backfill, run
`python -m scripts.backfill_expedition_plans` from the backend in the controlled
migration environment. The backfill copies missing expedition IDs from `public.intakes`
and creates one copy of each legacy tariff per legacy expedition. The catalog was shared,
so this includes inactive tariffs and tariffs without holders. Re-runs keep mapped IDs
and existing target terms. Perform the initial cutover copy with legacy writers frozen.
If a target was preloaded, reconcile intervening legacy changes before switching writers.

An existing participant without a scoped tariff takes the current legacy tariff for
the user's current participant expedition. Other participations use a tariff only
when their confirmed applications agree on a single known legacy tariff. Unresolved
profiles remain without a tariff and are counted in the output for reconciliation.
The composite participant foreign key enforces the expedition scope. This backfill
leaves legacy application rows and their price snapshots untouched.

The scoped admin screen uses `GET/POST /api/admin/expeditions/{expedition_id}/plans`
and `PATCH/DELETE .../{plan_id}`. These requests require the selected participation's
revision and administrative capability in that expedition. Deletion returns 409 for
imported tariffs and tariffs referenced by domain data or a price snapshot.
`EXPEDITION_PLAN_ADMIN_ENABLED` is enabled on staging and defaults to off for rollout
compatibility with the old bot and legacy admin consumers. Seed the staging catalog
before testing the scoped screen.

## intake_stages / expedition_locks
Круг Экспедиции — see [EXPEDITION.md](EXPEDITION.md) for the full contract.
`intake_stages` — one intake's schedule (6 rows, one per `kind`); a stage's length is
**derived** from the neighbouring `air_date`s, never stored (see
`services/expedition.layout_stages`). `expedition_locks` — the four hexagrams a
participant has entered into their element locks.

**intake_stages**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| intake_id | BIGINT | FK intakes ON DELETE CASCADE, NOT NULL | |
| kind | TEXT | CHECK IN (balance, air, fire, water, earth, final) | order is fixed by this list, not by `air_date` |
| air_date | DATE | NOT NULL | the broadcast that **opens** this stage |
| air_time | TIME | NULL | MSK; NULL = unlock moment is midnight MSK of `air_date` |
| task_id | BIGINT | FK tasks ON DELETE SET NULL, NULL | task whose acceptance reveals this element's lock; NULL = lock stops at "entered" |

`UNIQUE (intake_id, kind)`. Admin CRUD: `GET/PUT /api/admin/intakes/{id}/stages` (PUT
replaces all six rows at once — see EXPEDITION.md "Admin API").

**expedition_locks**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL | |
| element | TEXT | CHECK IN (air, fire, water, earth) | |
| key_number | INT | NOT NULL, 1..64 | |
| hexagram | TEXT | NOT NULL | 6 chars, line1(bottom)..line6(top); derived server-side from `key_number` via the King Wen table (`services/expedition.KING_WEN`), never accepted from the client |
| created_at / updated_at | TIMESTAMPTZ | NOT NULL | |

`UNIQUE (user_id, element)` — four fixed slots per participant. `PUT
/api/expedition/locks/{element}` is an upsert (idempotent, not a one-shot roll): a
participant may correct their entry any time after the element unlocks.

## intake_applications
Funnel state for the intake/payment bot (ARG-92): one row per Telegram chat (`tg_id`
unique). Postgres, not sqlite/Redis — the funnel must survive a container restart
(Redis is only for the ephemeral "awaiting a support question" flag, per ADR-013).
Mutating it is bot-only; a read-only admin API for the funnel dashboard was added in
ARG-107. See [INTAKE_BOT.md](INTAKE_BOT.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| tg_id | BIGINT | NOT NULL, UNIQUE with `intake_id` | Telegram user id (== chat id in a private chat). Since ARG-176 one row **per intake**: unique `(tg_id, intake_id)` plus a partial unique index on `tg_id WHERE intake_id IS NULL` (legacy rows keep the old one-per-chat guarantee) |
| intake_id | BIGINT | FK intakes, NULL | the intake the application is for (ARG-176 / ARG-189). Set by the bot on creation (newest intake) and on enrolment; backfilled from `users.intake_id` via `user_id`; NULL for legacy unenrolled rows |
| applicant_kind | TEXT | NULL, CHECK (`new`/`retry`/`returning`) | where the applicant came from (ARG-189), written at creation: `new` — first ever application of this chat; `retry` — restarted after an unenrolled application of a previous intake; `returning` — already-enrolled participant signing up for a new intake (ARG-176). NULL for rows created before ARG-189 |
| tg_username | TEXT | NULL | refreshed on every `/start` |
| tg_first_name | TEXT | NULL | |
| tg_last_name | TEXT | NULL | |
| status | TEXT | NOT NULL, default `'awaiting_about'`, CHECK, INDEX (`ix_intake_applications_status`) | `awaiting_about` → `submitted` → `choosing_plan` → `awaiting_offer` → `awaiting_receipt` → `payment_review` → `confirmed`; plus `expired` — booking burned before payment (ARG-108) |
| about | TEXT | NULL | the applicant's one-message self-description |
| submitted_at | TIMESTAMPTZ | NULL | entered `submitted` (ARG-107) |
| accepted_at | TIMESTAMPTZ | NULL | entered `choosing_plan` (ARG-107) |
| plan_chosen_at | TIMESTAMPTZ | NULL | entered `awaiting_offer` (ARG-107) |
| receipt_at | TIMESTAMPTZ | NULL | entered `payment_review` (ARG-107) |
| confirmed_at | TIMESTAMPTZ | NULL | entered `confirmed` (ARG-107); backfilled exactly from `users.created_at` |
| plan_id | BIGINT | FK plans, NULL | set once the applicant picks a tariff |
| receipt_file_id | TEXT | NULL | Telegram `file_id` of the payment receipt (photo or PDF) |
| receipt_kind | TEXT | NULL | `'photo'` \| `'document'` |
| offer_accepted_at | TIMESTAMPTZ | NULL | set on the «✅ Согласен, к оплате» callback (ARG-43); gates `awaiting_offer → awaiting_receipt`; also doubles as the `stage_since` timestamp for `awaiting_receipt` (ARG-107 — no separate column) |
| offer_version | TEXT | NULL | edition of the accepted offer (bot's `OFFER_VERSION` constant), not a DB-stored text |
| payment_deadline_at | TIMESTAMPTZ | NULL | end of the 24h booking, set when the admin taps «Принять» (ARG-108); the clock only runs in `choosing_plan`/`awaiting_offer`/`awaiting_receipt` |
| expired_at | TIMESTAMPTZ | NULL | when the booking was actually dropped (`status='expired'`) |
| price_snapshot | JSONB | NULL | `{plan_id (as string): price}` for every active plan, taken at the same moment as `payment_deadline_at` (admin's «Принять»); the funnel reads price from here from that point on, never live `plans.price` again — see [INTAKE_BOT.md](INTAKE_BOT.md) «Payment window» |
| user_id | BIGINT | FK users, NULL | set once the platform account is created (final step) |
| created_at | TIMESTAMPTZ | NOT NULL, INDEX (`ix_intake_applications_created_at`) | |
| updated_at | TIMESTAMPTZ | NOT NULL | |

## rooms
One entity for three space types; differences are behavior in code, not structure. See [ROOMS.md](ROOMS.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| type | TEXT | NOT NULL | `'dm'` \| `'group'` \| `'channel'` |
| name | TEXT | NULL | NULL for dm |
| avatar_url | TEXT | NULL | legacy/external URL; dm uses peer's avatar. Diary rooms: superseded by `avatar_media_id` below (priority to media_id, same pattern as `users.avatar_url`/`avatar_media_id`) |
| avatar_media_id | BIGINT | FK media_assets, NULL | diary cover (`is_personal` only, for now) — owner's own image asset, presigned-GET on read. See [ROOMS.md](ROOMS.md) "Personal diary rooms" |
| dm_key | TEXT | UNIQUE, NULL | dm only: canonical `"minUserId:maxUserId"`, dedup guard |
| created_by | BIGINT | FK users, NOT NULL | |
| created_at | TIMESTAMPTZ | NOT NULL | |
| is_personal | BOOLEAN | NOT NULL, default false | personal diary room (Dynamics). See [DYNAMICS.md](DYNAMICS.md) |
| is_news | BOOLEAN | NOT NULL, default false | news channel; one per intake (`uq_rooms_news_per_intake` on `intake_id`, ARG-104 — was a platform-wide singleton before); top posts admin-only |
| is_torch | BOOLEAN | NOT NULL, default false | Клуб «Факел» (ARG-54): platform-wide singleton group room (`uq_rooms_torch_singleton`, no per-intake partitioning, unlike `is_news`). See [TORCH.md](TORCH.md) |
| torch_scope | BOOLEAN | NOT NULL, default false | Клуб «Факел», part 2: room belongs to the «Факел» SECTION — set on the singleton (`is_torch`) room AND on any dm/group created inside the section. Drives the mutually-exclusive Рубка/Факел room-list split client-side, and the graduation write-exemption server-side. See [TORCH.md](TORCH.md) |
| intake_id | BIGINT | FK intakes, NULL | channels: isolation by intake (ARG-96); ordinary dm/group: owning intake (ARG-193), in addition to mandatory membership for every user including admins; NULL = intentionally cross-intake. Personal diaries/news remain NULL |

**room_plans** — channel-only isolation by plan (ARG-96), many-to-many. PK (`room_id`, `plan_id`); FKs to rooms, plans.

## room_members
Carries **membership** and **read state**. For channels, rows are created lazily (only to store read state) — see [ROOMS.md](ROOMS.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| room_id | BIGINT | FK rooms, PK | |
| user_id | BIGINT | FK users, PK | |
| role_in_room | TEXT | NOT NULL, default `'member'` | `'owner'` \| `'member'` |
| joined_at | TIMESTAMPTZ | NOT NULL | |
| last_read_message_id | BIGINT | FK messages, NULL | read-receipt cursor. See [MESSAGES.md](MESSAGES.md) |
| is_muted | BOOLEAN | NOT NULL, default false | |

**PK:** (`room_id`, `user_id`).

## messages
Central table; threads live here too. See [MESSAGES.md](MESSAGES.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | monotonic — required for read receipts |
| room_id | BIGINT | FK rooms, NOT NULL | |
| sender_id | BIGINT | FK users, NOT NULL | |
| content | TEXT | NULL | NULL if sticker/attachment-only |
| thread_root_id | BIGINT | FK messages, NULL | NULL = top level; set = reply, points at root |
| quoted_message_id | BIGINT | FK messages, NULL | reply WITH QUOTE (Telegram-style) — ORTHOGONAL to thread_root_id, never written together with it as a structural link. See [MESSAGES.md](MESSAGES.md) «Quotes» |
| sticker_id | BIGINT | FK stickers, NULL | if message is a sticker |
| playlist_id | BIGINT | FK playlists, NULL | playlist attachment (ARG-139, see "Playlist" below); one per message, immutable |
| forwarded_from_sender_id | BIGINT | FK users, NULL | forwarding: original author. See [MESSAGES.md](MESSAGES.md) |
| reply_count | INT | NOT NULL, default 0 | denormalized on root |
| last_reply_at | TIMESTAMPTZ | NULL | denormalized on root |
| created_at | TIMESTAMPTZ | NOT NULL | |
| edited_at | TIMESTAMPTZ | NULL | |
| deleted_at | TIMESTAMPTZ | NULL | soft delete |

**Index:** (`room_id`, `thread_root_id`, `created_at`). No index on `quoted_message_id` — the only read path resolves previews by `id IN (...)` on the page's messages (PK lookup); there is no "who quoted this" query in the product.
References are stored in ordered message_refs(message_id, kind, ref_id, position); the target has no FK, preserving history when a target is deleted. See MESSAGES.md.

## message_refs
Ordered KB/task links attached to a message. `message_id` references messages;
`kind` is `kb` or `task`; `ref_id` intentionally has no FK to the target.
The composite primary key prevents duplicate links, and `position` preserves
selection order. A message may have at most six refs.

## message_attachments
| Field | Type | Constraints | Notes |
|---|---|---|---|
| message_id | BIGINT | FK messages, PK | |
| media_asset_id | BIGINT | FK media_assets, PK | |

**PK:** (`message_id`, `media_asset_id`).

## pinned_messages
Separate table (not a flag) to keep several pins, order, and who pinned. See [MESSAGES.md](MESSAGES.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| room_id | BIGINT | FK rooms, PK | |
| message_id | BIGINT | FK messages, PK | |
| pinned_by | BIGINT | FK users | |
| pinned_at | TIMESTAMPTZ | NOT NULL | |

**PK:** (`room_id`, `message_id`).

## message_reactions
One fixed reaction image (MVP, no picker). Composite PK doubles as the uniqueness
constraint (one reaction per user per message) and the index for the count/
reacted-by-me aggregate query. See [MESSAGES.md](MESSAGES.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| message_id | BIGINT | FK messages, PK | |
| user_id | BIGINT | FK users, PK | |
| created_at | TIMESTAMPTZ | NOT NULL | |

**PK:** (`message_id`, `user_id`). No cleanup on message soft-delete needed — unlike
pins, reactions have no standalone list endpoint; they only surface embedded in
`MessageOut`, and deleted messages are already excluded from every feed query.

## media_assets
Metadata for all files; bytes live in MinIO. See [FILES.md](FILES.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| bucket | TEXT | NOT NULL | e.g. `chat-media`, `kb-media` |
| storage_key | TEXT | NOT NULL | object key, e.g. `2026/06/<uuid>.mp4` |
| thumb_key | TEXT | NULL | feed thumbnail key (≤1024px WebP); NULL = no preview |
| preview_key | TEXT | NULL | lightbox derivative key (`previews/…`, ≤1600px WebP); images only; NULL = legacy / failed / not smaller than the original |
| kind | TEXT | NOT NULL | `'image'` \| `'video'` \| `'file'` \| `'audio'` (voice) |
| mime_type | TEXT | NOT NULL | |
| size | BIGINT | NOT NULL | bytes |
| width | INT | NULL | image/video |
| height | INT | NULL | image/video |
| duration | INT | NULL | seconds, video/audio |
| transcode_status | TEXT | NULL, CHECK in (`processing`,`done`,`failed`) | server video/audio transcode state; NULL = not video/audio / legacy (pre-feature) |
| variant_key | TEXT | NULL | served variant key: video → H.264 720p mp4 (`video/720/<uuid>.mp4`), audio → AAC/M4A (`audio/aac/<uuid>.m4a`); = `storage_key` on the fast path |
| variant_mime | TEXT | NULL | variant mime (`video/mp4` or `audio/mp4`) |
| created_by | BIGINT | FK users, NOT NULL | |
| created_at | TIMESTAMPTZ | NOT NULL | |

Public URL is not stored: access is via presigned URL after an auth check (see [FILES.md](FILES.md)).

**Video/audio transcode columns** (see [FILES.md](FILES.md) "Video transcode" / "Audio transcode"): expand-only, all nullable. `transcode_status` is the *durable serving state* (the worker's live progress/attempt count lives only in Redis); the served `url` is the variant iff `transcode_status='done'` and `variant_key` is set, else the original. Legacy videos/audio (rows created before the respective feature) keep all three NULL and serve the original unchanged.

## Playlist (ARG-139)
See [FILES.md](FILES.md) "Playlist" for the full flow. No ACL of its own — read access is resolved through whichever carrier's `playlist_id` points at it.

**playlists**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| title | TEXT | NOT NULL | |
| cover_media_id | BIGINT | FK media_assets, NULL | `kind='image'`; embedded ID3 picture of the first track, a custom upload, or NULL (client shows a placeholder) |
| created_by | BIGINT | FK users, NOT NULL | |
| created_at | TIMESTAMPTZ | NOT NULL | |

**playlist_tracks**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| playlist_id | BIGINT | FK playlists ON DELETE CASCADE, NOT NULL | |
| media_asset_id | BIGINT | FK media_assets, NOT NULL | `kind='audio'`, ordinary upload-flow asset |
| position | INT | NOT NULL | 0-based, playback order = attachment order (no reordering API) |
| title | TEXT | NOT NULL | snapshot at attach time (ID3 tag or filename fallback), not looked up from media_assets |
| artist | TEXT | NULL | |
| duration | INT | NULL | seconds; falls back to `media_assets.duration` on read if NULL |

**UNIQUE:** (`playlist_id`, `position`).

**Carrier FK** — one nullable `playlist_id BIGINT FK playlists` column each on `messages`, `tasks`, `kb_items` (same shape as `messages.sticker_id`): at most one playlist per carrier. `messages.playlist_id` is set once at send and never repointed (no message-edit path touches it). `tasks.playlist_id`/`kb_items.playlist_id` CAN be repointed or cleared afterwards, through `PATCH /api/tasks/{id}` / `PATCH /api/kb/items/{id}` (see FILES.md "Re-attaching on the carrier") — absent field leaves it alone, an id attaches/replaces, explicit `null` detaches. The `playlists` row itself can also be renamed/get a new cover/lose a track by its author or an admin regardless of which carrier holds it (see FILES.md "Edit after send") — that's editing the playlist in place, orthogonal to which carrier's FK points at it. No join table, no plan/intake isolation of its own — the carrier's own visibility rules already gate it.

## stickerpacks / stickers
Admin adds packs. Sticker message: `content = NULL`, `sticker_id` set.

**stickerpacks**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| name | TEXT | NOT NULL | |
| created_by | BIGINT | FK users | admin |
| created_at | TIMESTAMPTZ | NOT NULL | |

**stickers**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| pack_id | BIGINT | FK stickerpacks | |
| image_url | TEXT | NULL | legacy/external URL (nullable; media_id takes priority) |
| image_media_id | BIGINT | FK media_assets, NULL | sticker image as media asset |
| keyword | TEXT | NULL | search/substitution |
| sort_order | INT | NOT NULL, default 0 | |

## Knowledge base
See [KB.md](KB.md). **kb_categories** is out-of-MVP (structure only).

**kb_categories**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| title | TEXT | NOT NULL | |
| sort_order | INT | NOT NULL, default 0 | |

**kb_items**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| category_id | BIGINT | FK kb_categories, NULL | NULL = flat list (MVP) |
| title | TEXT | NOT NULL | |
| body | TEXT | NULL | markdown |
| published | BOOLEAN | NOT NULL, default false | draft / published |
| playlist_id | BIGINT | FK playlists, NULL | playlist attachment (ARG-139, see "Playlist" above); one per material, changeable via `PATCH /api/kb/items/{id}` (attach/replace/detach — see FILES.md "Re-attaching on the carrier") |
| created_by | BIGINT | FK users | admin |
| sort_order | INT | NOT NULL, default 0 | |
| created_at | TIMESTAMPTZ | NOT NULL | |
| updated_at | TIMESTAMPTZ | NOT NULL | |
| intake_id | BIGINT | FK intakes, NULL | isolation by intake (ARG-96); NULL = cross-intake |

**kb_item_media** — PK (`kb_item_id`, `media_asset_id`); FKs to kb_items, media_assets.

**kb_item_plans** — isolation by plan (ARG-96), many-to-many. PK (`kb_item_id`, `plan_id`); FKs to kb_items, plans.

**kb_comments**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| kb_item_id | BIGINT | FK kb_items, NOT NULL | |
| author_id | BIGINT | FK users, NOT NULL | |
| body | TEXT | NOT NULL | |
| created_at | TIMESTAMPTZ | NOT NULL | index (`kb_item_id`, `created_at`) |
| deleted_at | TIMESTAMPTZ | NULL | soft delete (author/admin) |

## calendar_events
See [CALENDAR.md](CALENDAR.md). Isolated by intake and plan (ARG-111) — see
"Content isolation by intake and plan" below.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| title | TEXT | NOT NULL | |
| description | TEXT | NULL | |
| starts_at | TIMESTAMPTZ | NOT NULL | |
| ends_at | TIMESTAMPTZ | NULL | |
| all_day | BOOLEAN | NOT NULL, default false | |
| task_id | BIGINT | FK tasks, NULL | set = auto-managed deadline event synced from `tasks.deadline_at` (services/tasks.py) |
| created_by | BIGINT | FK users | usually admin |
| created_at | TIMESTAMPTZ | NOT NULL | |
| intake_id | BIGINT | FK intakes, NULL | isolation by intake (ARG-111); NULL = every intake |
| room_id | BIGINT | FK rooms, NULL | **legacy, unused** — old room-scoped visibility mechanism (ARG-111 replaced it with intake/plan). Column kept physically (expand/contract); no code reads/writes it; drop is a separate follow-up task |

**calendar_event_plans** — isolation by plan (ARG-111), many-to-many, same shape as `kb_item_plans`/`task_plans`. PK (`calendar_event_id`, `plan_id`); FKs to calendar_events, plans.

## Dynamics (journal_programs / journal_sections / journal_pardons / journal_credits)
Homework entries are `messages` in the personal room — no entry table. The diary
**structure** is versioned by date (задания). See [DYNAMICS.md](DYNAMICS.md).

**journal_programs** — a diary-structure version (задание) effective from `starts_on`.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| starts_on | DATE | NOT NULL, UNIQUE | active on day D = greatest `starts_on <= D` |
| title | TEXT | NULL | |
| description | TEXT | NULL | |
| created_by | BIGINT | FK users, NULL | NULL = system/seed program |
| created_at | TIMESTAMPTZ | NOT NULL | |

**journal_sections** — one section of a задание (order via `position`).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| program_id | BIGINT | FK journal_programs ON DELETE CASCADE, NOT NULL | |
| key | TEXT | NOT NULL | slug `[a-z0-9_]+`, used in `<!--journal:{key}-->` marker |
| position | INT | NOT NULL | display/order |
| emoji | TEXT | NOT NULL, default '' | |
| label | TEXT | NOT NULL | chip caption |
| heading | TEXT | NOT NULL, default '' | markdown heading of the entry (empty for `title`) |
| placeholder | TEXT | NOT NULL, default '' | composer hint |
| input_type | TEXT | NOT NULL, default 'text' | `'text'` \| `'title'` |
| requires_media | BOOLEAN | NOT NULL, default false | ARG-140: send rejects (422) without an image/video attachment — see [DYNAMICS.md](DYNAMICS.md) |

**UNIQUE:** (`program_id`, `key`), (`program_id`, `position`). **INDEX:** (`program_id`).


**journal_pardons** — self-forgiven missed day (limit 5).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL | |
| date | DATE | NOT NULL | pardoned day |
| used_at | TIMESTAMPTZ | NOT NULL | |

**UNIQUE:** (`user_id`, `date`).

**journal_credits** — admin manual credit for a day (no limit).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL | credited user |
| date | DATE | NOT NULL | credited day |
| granted_by | BIGINT | FK users, NOT NULL | admin |
| granted_at | TIMESTAMPTZ | NOT NULL | |

**UNIQUE:** (`user_id`, `date`).

## notifications
Bell feed + native push source. Domain data in Postgres (history, reload, web-push). See [NOTIFICATIONS.md](NOTIFICATIONS.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL | recipient |
| kind | TEXT | NOT NULL, CHECK | `'dm'` \| `'reply'` \| `'news'` \| `'mention'` \| `'cabin_granted'` \| `'admin'` \| `'task_comment'` (reserved, not generated yet) \| `'task_returned'` \| `'survey_submitted'` (+ legacy `'journal_missed'`, no longer generated) |
| room_id | BIGINT | FK rooms, NULL | NULL for `cabin_granted`/`admin`/`task_comment`/`task_returned`/`survey_submitted` |
| message_id | BIGINT | FK messages, NULL | NULL for system kinds |
| actor_id | BIGINT | FK users, NULL | NULL for system kinds |
| task_id | BIGINT | FK tasks, NULL | set for `task_comment`/`task_returned` — navigation target (`/tasks/{task_id}`) |
| ref_date | DATE | NULL | legacy (`journal_missed` dedup key); unused now |
| title | TEXT | NULL | `admin` broadcast heading |
| body | TEXT | NULL | `admin` broadcast text (preview derived from it) |
| created_at | TIMESTAMPTZ | NOT NULL | |
| read_at | TIMESTAMPTZ | NULL | NULL = unread |

**Indexes:** (`user_id`, `id`) feed; partial (`user_id`) `WHERE read_at IS NULL` unread count.

## push_subscriptions
Web Push (VAPID) browser/device subscriptions. One row per registered push endpoint. See [NOTIFICATIONS.md](NOTIFICATIONS.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users ON DELETE CASCADE, NOT NULL, index | owner |
| endpoint | TEXT | NOT NULL, UNIQUE | push-service URL (natural key) |
| p256dh | TEXT | NOT NULL | subscription public key |
| auth | TEXT | NOT NULL | subscription auth secret |
| user_agent | TEXT | NULL | diagnostics |
| created_at | TIMESTAMPTZ | NOT NULL | |

Dead endpoints (404/410 on send) are pruned automatically. Per-kind push prefs are **not** here — they live in `users.settings["notifications"]` (JSONB).

## Support (feedback / faq_items)
See [SUPPORT.md](SUPPORT.md).

**feedback**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL | author (from token) |
| kind | TEXT | NOT NULL, CHECK | `'improvement'` \| `'bug'` |
| body | TEXT | NOT NULL | |
| created_at | TIMESTAMPTZ | NOT NULL | index: admin feed, newest first |
| resolved_at | TIMESTAMPTZ | NULL | NULL until admin marks resolved |

**faq_items**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| question | TEXT | NOT NULL | |
| answer | TEXT | NOT NULL | |
| sort_order | INT | NOT NULL, default 0 | manual order (ties by id) |
| created_at | TIMESTAMPTZ | NOT NULL | |
| updated_at | TIMESTAMPTZ | NOT NULL | |

## survey_responses
Exit survey of the expedition, one row per participant. Questions live in code
(`app/services/survey_form.py`), answers in JSONB — same trade-off as Cabin. See [SURVEY.md](SURVEY.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL, UNIQUE | one submission per person, no edits |
| version | INT | NOT NULL | `SURVEY_VERSION` at submit time |
| answers | JSONB | NOT NULL | `{question_key: answer}`, shape depends on question kind |
| publish_consent | BOOLEAN | NOT NULL, default false | may the testimonial be shown publicly with the author's name |
| created_at | TIMESTAMPTZ | NOT NULL | |

## torch_settings
Клуб «Факел» (ARG-54): one shared row (`id=1`, `CHECK (id = 1)`) — the single stub
text shown to graduated users whose `torch_unlocked` is still false. See [TORCH.md](TORCH.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGINT | PK, CHECK `id = 1` | singleton |
| stub_text | TEXT | NOT NULL | one shared text for everyone, admin-editable |
| updated_at | TIMESTAMPTZ | NOT NULL | |

## cabin_entries
Каюта (private psych journaling). Form fields per subkind live in JSONB `data`. Hard delete. See [CABIN.md](CABIN.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| user_id | BIGINT | FK users, NOT NULL | author (from token) |
| kind | TEXT | NOT NULL, CHECK | `'diary'` \| `'decatastrophize'` \| `'trigger'` |
| data | JSONB | NOT NULL | form fields; shape depends on `kind` (validated in `schemas/cabin.py`) |
| created_at | TIMESTAMPTZ | NOT NULL | |
| updated_at | TIMESTAMPTZ | NOT NULL | `onupdate=now()` |

**Index:** (`user_id`, `kind`, `created_at`).

## Tasks
Section "Задачи". Eight tables. See [TASKS.md](TASKS.md).

**tasks**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| type | TEXT | NOT NULL, CHECK | `'common'` \| `'individual'` \| `'pair'` \| `'structure'` |
| title | TEXT | NOT NULL | |
| body | TEXT | NULL | markdown |
| kb_item_id | BIGINT | FK kb_items, NULL | optional link to a KB item |
| playlist_id | BIGINT | FK playlists, NULL | playlist attachment on the task's condition (ARG-139, see "Playlist" above); one per task, changeable via `PATCH /api/tasks/{id}` (attach/replace/detach — see FILES.md "Re-attaching on the carrier"), also copied on republish |
| pair_id | BIGINT | FK task_pairs, NULL | set only on a cross-task (peer-learning); links it to its pair |
| deadline_at | TIMESTAMPTZ | NULL | synced to `calendar_events` (services/tasks.py) |
| created_by | BIGINT | FK users, NOT NULL | author; for a cross-task = the giving participant |
| created_at | TIMESTAMPTZ | NOT NULL | |
| deleted_at | TIMESTAMPTZ | NULL | soft delete |
| intake_id | BIGINT | FK intakes, NULL | isolation by intake (ARG-96) — read only for `type='common'`; individual/pair ignore it (assignment is stronger). On an `individual` task it may still be set — a provisioning tag ("this is intake X's welcome task"), read by `intake_bot.py`'s post-signup auto-assignment, not by visibility |
| sets_display_name | BOOLEAN | NOT NULL, default false | submitting this task overwrites `users.display_name` with the submission's trimmed text (see `create_submission`); no hardcoded task id/title, only this flag |
| publish_at | TIMESTAMPTZ | NULL | scheduled publication (admin hub «База заданий»). NULL = published immediately (all historical rows). Otherwise hidden from non-admins until `now() >= publish_at` — evaluated lazily on every read (`published_where`/`is_published`, services/tasks.py), no scheduler exists (same lazy pattern as Limbo, [LIMBO.md](LIMBO.md)) |
| is_draft | BOOLEAN | NOT NULL DEFAULT false | draft: visible to admins only until cleared (task-side equivalent of `kb_items.published`, [TASKS.md](TASKS.md) «Черновик»). Orthogonal to `publish_at` — a draft stays hidden even when its date has passed; checked by the same `published_where`/`is_published` |
| source_task_id | BIGINT | FK tasks, NULL | self-reference to the task this one was cloned from when republished for another intake (`clone_task`, «База заданий»). NULL = not a clone |

**task_media** — task-prompt media (admin), mirror of task_submission_media. PK (`task_id`, `media_asset_id`).

**task_plans** — isolation by plan (ARG-96), many-to-many, same `type='common'`-only scope as `intake_id`. PK (`task_id`, `plan_id`); FKs to tasks, plans.

**task_pairs** — a pair inside a `pair`-type task (peer-learning). Soft delete. See [TASKS.md](TASKS.md).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| task_id | BIGINT | FK tasks, NOT NULL | the parent `pair`-task; index (`task_id`) |
| meeting_organizer_id | BIGINT | FK users, NOT NULL | member who manages the meeting (random at creation) |
| meeting_at | TIMESTAMPTZ | NULL | informational meeting time; NULL = none/cancelled |
| created_at | TIMESTAMPTZ | NOT NULL | |
| deleted_at | TIMESTAMPTZ | NULL | soft delete (admin disbands the pair) |

**task_pair_members** — membership in a pair (two rows per pair).

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| pair_id | BIGINT | FK task_pairs, NOT NULL | index (`pair_id`) |
| task_id | BIGINT | FK tasks, NOT NULL | denormalized for the unique constraint below |
| user_id | BIGINT | FK users, NOT NULL | |

**UNIQUE:** (`task_id`, `user_id`) — one user in at most one pair per pair-task.

**task_assignments**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| task_id | BIGINT | FK tasks, NOT NULL | |
| user_id | BIGINT | FK users, NOT NULL | |
| status | TEXT | NOT NULL, default `'assigned'`, CHECK | `'assigned'` \| `'submitted'` \| `'returned'` \| `'accepted'` |
| late | BOOLEAN | NOT NULL, default false | set on first submission after deadline |
| deadline_at | TIMESTAMPTZ | NULL | Per-assignee deadline override (ARG-133/ARG-128), **common only** — individual/pair never set this, their deadline is already one-per-assignment via the task itself. NULL = use `tasks.deadline_at` as-is. Effective deadline = `services.tasks.effective_deadline(task, assignment)`, used everywhere `tasks.deadline_at` used to be read for one user (late-flagging, deadline_soon, overdue-tasks metric). See [TASKS.md](TASKS.md) |
| reviewed_at | TIMESTAMPTZ | NULL | |
| created_at | TIMESTAMPTZ | NOT NULL | |

**UNIQUE:** (`task_id`, `user_id`); index (`user_id`). Individual → rows at task creation; common → lazily on first submission.

**task_submissions**

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| assignment_id | BIGINT | FK task_assignments, NOT NULL | |
| body | TEXT | NULL | markdown |
| created_at | TIMESTAMPTZ | NOT NULL | index (`assignment_id`, `created_at`); history kept |

**task_submission_media** — PK (`submission_id`, `media_asset_id`); FKs to task_submissions, media_assets.

**task_comments** — review feedback under a submission; soft delete.

| Field | Type | Constraints | Notes |
|---|---|---|---|
| id | BIGSERIAL | PK | |
| submission_id | BIGINT | FK task_submissions, NOT NULL | |
| author_id | BIGINT | FK users, NOT NULL | |
| body | TEXT | NOT NULL | index (`submission_id`, `created_at`) |
| created_at | TIMESTAMPTZ | NOT NULL | |
| deleted_at | TIMESTAMPTZ | NULL | soft delete |

---

## Ephemeral state (Redis, NOT Postgres)
Short-lived realtime state lives only in Redis. This is the single list of Redis uses.

| Use | Notes |
|---|---|
| Typing ("печатает") | per-room event, short TTL, WS only. See [MESSAGES.md](MESSAGES.md) |
| Presence | who is online (refcount). See [MESSAGES.md](MESSAGES.md) |
| Refresh tokens / sessions | refresh `jti` whitelist for revoke/logout; access is stateless. See [AUTH.md](AUTH.md) |
| Rate-limit counters | login / send / upload. See [API_CONVENTIONS.md](API_CONVENTIONS.md) |
| Media upload intent | presigned-PUT intent, TTL ~15m. See [FILES.md](FILES.md) |
| Video/audio transcode queue | `transcode:pending` (list), `transcode:inflight` (hash, claim ts), `transcode:attempts` (hash) — shared by video and audio jobs, dispatched by `kind`. Job state + retry count; durable serving state is `media_assets.transcode_status`. See [FILES.md](FILES.md) |
| Telegram bot state | `bot:pwd:{tg_id}`, `bot:await_q:{tg_id}`, `bot:qmap:{admin_msg_id}`. See [TELEGRAM_BOT.md](TELEGRAM_BOT.md) |
| Pub/sub channels | `room:*`, `presence`, `user:{id}` (personal notifications) |

---

## Relations map

```
users --> intakes                      (intake_id nullable; cohort → Dynamics window start+end)
intakes --< intake_stages              (UNIQUE intake_id+kind; 6-stage Круг Экспедиции schedule)
users --< expedition_locks             (UNIQUE user_id+element; 4 hexagram slots)
intake_stages --> tasks                (task_id nullable; task that reveals the element's lock)
rooms --> intakes ; rooms --< room_plans >-- plans       (channel-only isolation, ARG-96)
tasks --> intakes ; tasks --< task_plans >-- plans       (common-only isolation, ARG-96)
kb_items --> intakes ; kb_items --< kb_item_plans >-- plans  (isolation, ARG-96)
calendar_events --> intakes ; calendar_events --< calendar_event_plans >-- plans  (isolation, ARG-111)
users --< room_members >-- rooms
users --< messages (sender) >-- rooms
messages --+ (thread_root_id -> messages.id, self-FK to root)
messages --+ (quoted_message_id -> messages.id, self-FK, ORTHOGONAL to thread_root_id)
messages --< message_attachments >-- media_assets
messages --> stickers --> stickerpacks
rooms --< pinned_messages >-- messages
messages --< message_reactions >-- users
rooms --< calendar_events              (room_id nullable)
users --< cabin_entries                (JSONB data by kind)
users --< journal_pardons / journal_credits
journal_programs --< journal_sections  (ON DELETE CASCADE; versioned diary structure)
users --< notifications                (actor/message/room nullable)
users --< push_subscriptions           (ON DELETE CASCADE; one per device, unique endpoint)
users --< feedback ;  faq_items        (standalone)
kb_items --< kb_item_media >-- media_assets
kb_items --< kb_comments >-- users
kb_items --> kb_categories             (nullable, out-of-MVP)
tasks --< task_media >-- media_assets
tasks --< task_assignments >-- users
task_assignments --< task_submissions --< task_submission_media >-- media_assets
task_submissions --< task_comments >-- users
tasks --< task_pairs (pair-type) --< task_pair_members >-- users
tasks --> task_pairs                   (pair_id nullable; cross-task → its pair)
tasks --> kb_items                     (kb_item_id nullable)
media_assets                           (shared: messages, KB, tasks, avatars, stickers)
```

> Dynamics homework entries are `messages` in the personal room (`rooms.is_personal`); no entry table.

## Migrations gotchas

`alembic revision --autogenerate` (i.e. `make migration`) re-reports **four phantom
index diffs** even on a clean, up-to-date schema. They are NOT real drift — alembic
cannot round-trip these indexes against the models (a partial/conditional index; the
FK indexes are declared in the migrations, not on the model columns):

| Phantom op autogenerate emits | Index | Real definition |
|---|---|---|
| `drop_index('uq_rooms_news_per_intake')` on `rooms` | partial unique | `WHERE is_news` on `intake_id` — one news channel per intake (ARG-104) |
| `drop_index('ix_journal_pardons_user_id')` on `journal_pardons` | btree on `user_id` | created by the journal_pardons migration |
| `drop_index('ix_journal_credits_user_id')` on `journal_credits` | btree on `user_id` | created by the journal_credits migration |
| `drop_index('ix_journal_sections_program_id')` on `journal_sections` | btree on `program_id` | created by the journal_sections migration |

Rule: **NEVER** include drops/recreates of these four indexes in a migration.
After `make migration`, delete those lines from the generated file before committing;
keep only the real changes. (Migrations are expand/contract only — see CLAUDE.md.)

### PostgreSQL domain schemas (ARG-235)

The preparation revision creates 11 empty schemas in the same database:
`identity`, `expeditions`, `commerce`, `tasks`, `journal`, `knowledge`,
`communications`, `personal`, `media`, `club` and `platform`.
Existing tables and the connection search path stay in place during this step.
Alembic uses the single `public.alembic_version` table in online and offline mode.
The migration role needs database-level CREATE and owns the new schemas.

New SQLAlchemy tables declare their schema in the shared metadata. References to
new tables use schema-qualified targets such as `identity.users.id` once the
target exists. While a target still lives in `public`, keep its legacy metadata
key and qualify its schema explicitly in migration operations and direct SQL.

Autogenerate reflects the default schema and any schemas declared by the models.
It compares only registered tables, which keeps manual archives and unmanaged
objects out of generated operations. Write and review table renames and drops
explicitly. A downgrade of the preparation revision uses PostgreSQL's restrictive
schema drop, which fails if any of the namespaces still contains objects.

### Expedition membership expansion (ARG-236)

`expeditions.memberships` has a stable ID and a unique pair of account and
expedition IDs. During expansion the foreign keys use `public.users` and
`public.intakes`. `expeditions.admins` and `expeditions.participants` use the
membership ID as their primary key, allowing both profiles on the same
membership. A participant's nullable enrollment time comes from a confirmed
application when available. Legacy authorization continues to run against its
existing sources.

After applying the migration, the operator can populate the tables in a
controlled migration environment with
`python -m scripts.backfill_memberships --manifest /path/to/approved-profiles.json`
from the backend environment. The JSON array contains entries such as
`{"user_id": 100, "expedition_id": 10, "profile": "admin", "is_active": true}`.
Use the reviewed account and expedition IDs for the target database. The approved
historical participations and local admin assignments are tracked in Linear.

The backfill uses current participant enrollments, confirmed applications with
both IDs, and the reviewed map. It marks new memberships active for current
participants or when explicitly approved. Historical profiles remain available
as records for later migration. Legacy admin role alone does not create a
profile. The transaction inserts missing memberships and profiles, preserves
existing IDs on reruns, and leaves global admin assignments to ARG-237.

### Global administrators (ARG-237)

`identity.platform_admins` stores a single global assignment per account.
During expansion, its primary key and foreign key use `public.users.id`.
The assignment is independent of every expedition membership and profile.

To populate assignments on an approved migration copy, run
`python -m scripts.backfill_platform_admins --user-id ID --user-id ID`
with the confirmed account IDs for that database. The backfill adds missing
assignments in one transaction. Existing application guards continue to use
the legacy authorization sources until the corresponding access changes.

### Scoped navigator and Cabin review grants (ARG-261)

`expeditions.admins.is_navigator` and
`expeditions.memberships.can_view_cabin_entries` default to false. The
membership backfill accepts `is_navigator: true` on approved admin entries and
`can_view_cabin_entries: true` on approved participant entries. This adds only
the explicitly listed grants, including for previously populated profiles.
Run the backfill with the approved map during migration preparation. Live grant
changes after activation go through domain workflows.

### Target domain tables (ARG-232)

The expansion creates the target tables for the 11 domains alongside the
legacy tables. The migration SQL is grouped by schema under
`backend/alembic/sql/arg232_domain_tables`. It includes new identities,
expeditions, scoped plans, memberships, diaries, journal entries and the other
mapped domain tables. Account, message, file and other preserved identifiers
can be inserted explicitly into the new identity columns during data transfer.
Each target table has its own sequence where applicable.

The only foreign keys from these schemas to `public` are the transitional
account and intake anchors on memberships, global assignments and session
contexts. They support the existing expansion backfills. Their replacement
requires the corresponding target account and expedition rows to exist first.
New target foreign keys are deferrable where import order can involve cycles.
Scoped child rows use composite constraints for the owning expedition where
that relationship is defined by the contract.

This revision applies DDL. Data mapping, the validation of ambiguous legacy
rows, sequence synchronization after copying explicit IDs, and request
routing are handled by the domain backfills and cutover. The legacy tables
and their deployment contract remain available during that work.
