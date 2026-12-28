# Rooms

> Source: docs/archive/{DATA_MODEL.md, DECISIONS.md, PLATFORM_SPEC.md §4.6/§4.14}, restructured 2026-07-06.
> Endpoints: `/api/rooms`. Tables: `rooms`, `room_members` (see [DATA_MODEL.md](DATA_MODEL.md)).

## Space types

| Type | Created by | Visibility |
|---|---|---|
| `dm` | any participant, peer must be in their visible circle (ARG-110, see below) | the two participants only |
| `group` | any participant with `can_create_groups`, invitees must be in their visible circle (owner = creator) | invited members only |
| `channel` | admin only | all participants (implicit) |

Differences are behavior in code, not schema. Group/channel have their own `avatar_url`; a dm shows the peer's avatar. For a group, the owner or a platform-admin sets/clears it via `PATCH /api/rooms/{id}/avatar` (`{avatar_media_id: <own image asset id> | null}`) — same endpoint and asset checks as the personal-diary cover below (ARG-154); a channel's `avatar_url` has no equivalent set-endpoint yet. The same pair (owner or platform-admin, no `assert_room_access` — admin doesn't need membership) can also rename a group via `PATCH /api/rooms/{id}/name` (`{name: str}`, ARG-162): the value is trimmed server-side, rejected if empty/whitespace-only or over 100 characters (the same `_validate_room_name` helper now also guards `POST /api/rooms`'s group/channel name at creation). Unlike the avatar endpoint, renaming publishes a `room.renamed` WS event (`{room_id, name}`) to the room's channel — open chat windows pick up the new name immediately, no refetch needed. Channel renaming stays on the separate admin-only `PATCH /api/rooms/{id}` (`UpdateChannelRequest`, see "Isolation by intake and plan" below) — the two endpoints don't overlap in room type.

## Membership & access checks

- `services/rooms.py` centralizes access: `load_room` + `assert_room_access`.
- **Ordinary dm/group intake (`rooms.intake_id`, ARG-193):** the room's intake is
  the classification source; `room_members` remains the membership/access source.
  Every user, including admins, only receives or opens an ordinary dm/group when
  they have a `room_members` row. Non-admins must also be in the room's intake, unless
  the room is intentionally unscoped; admins may access member rooms across intakes.
  The admin intake selector does not grant membership or reveal other members' rooms.
  `torch_scope` bypasses intake filtering; admins retain the separate direct-access
  exception for Torch and task-stream-node groups. New groups inherit
  the creator's intake; an admin-created group uses the selected admin intake;
  ordinary DMs use the participant's intake (or the non-admin peer's intake for an
  admin-created DM). Stream-task groups use `task.intake_id`.
- **DM after an intake move:** a DM remains owned by its original intake and is
  hidden and denied to a participant now in another intake. Since `dm_key` is
  unique per user pair, asking to start that same DM returns the archived room;
  creating a fresh DM for that pair needs a separate product mechanism and is not
  part of ARG-193.
- **Historical ordinary rooms (ARG-193 production backfill):** the verified inventory
  was backfilled transactionally by confirmed historical intake; the 113 ordinary
  dm/group rows were assigned to intakes 1–3, while 31 `torch_scope` rooms were left
  NULL. Later corrections must follow the participants' confirmed intake when the
  original room classification was wrong. Keep per-room inventories and personal
  data out of Linear and source control. A remaining NULL on an ordinary room means
  it is intentionally cross-intake.
- "Is the user in the room?" depends on type:
  - `dm` / `group` → a `room_members` row exists (including for admins; Torch and
    task-stream-node groups have their documented admin exception).
  - `channel` → the user is a platform participant (rule in code).
- Member management (add/remove, owner/admin rights, idempotent, protects the last owner) for groups — both the backend endpoints and the frontend UI (`MembersDrawer.tsx`, ARG-154) expose add and remove, not just remove.
- **Group read-only mode** (`rooms.is_readonly`, ARG-142): closes the composer to everyone but `role='admin'` in a `group` room — both top-level messages and thread replies (unlike the news channel below, threads are NOT exempt). Checked in `assert_can_post` (`app/api/messages.py`), independent of `assert_can_write`/`assert_room_access` — membership, visibility and read receipts are unaffected, only posting is closed. Toggled via `PATCH /api/rooms/{room_id}/readonly` (`{is_readonly: bool}`), admin-only — even the group's own owner cannot flip it. `RoomOut.is_readonly` lets the client hide the composer (`ChatPane.tsx`) instead of leaving a dead-end send button; the server 403s the same path regardless. Reactions and editing/deleting one's own already-sent messages are unaffected — this only gates new posts.
- `GET`/`DELETE /api/rooms/{id}` — room delete exists (see archived PROGRESS for history).
- **Observers** (`users.is_observer`, see [AUTH.md](AUTH.md)): **no room access at all** — `assert_room_access` returns 403 for every room type, including channels and the news channel. `GET /api/rooms` returns them an **empty list**; `GET /api/rooms/personal` → 403. Chat is entirely closed for them (materials-only). `assert_can_write` stays as a redundant write-path barrier.
- **Graduates** can start or continue a DM with a navigator from their current intake through «Написать навигатору» in Рубка, even when the Grotto is hidden. The rest of Рубка remains readable. Rooms in the Grotto remain writable when the Grotto is enabled for the intake and the graduate has access. See [SURVEY.md](SURVEY.md) and [TORCH.md](TORCH.md).
- **Клуб «Факел»** (`rooms.torch_scope`/`is_torch`, ARG-54) — its own section
  (`tab='torch'` in `ChatLayout`/`RoomList`), not a Рубка sub-tab: `torch_scope`
  marks every room that belongs to it (the platform-wide singleton club room,
  `is_torch`, plus any dm/group members create INSIDE the section) and is what
  `RoomList.tsx` filters on to keep the two sections' room lists mutually
  exclusive — Рубка never shows a `torch_scope` room, «Факел» shows only them.
  The singleton room's own membership is server-managed (an admin flips
  `users.torch_unlocked` in `/admin/torch`, `grant_torch_access`/
  `revoke_torch_access`, `app/services/torch.py`) — but dm/groups created
  *inside* the section are ordinary self-service `POST /api/rooms`/
  `POST /api/rooms/{id}/members` with `torch=true`, just gated by a different
  contact-visibility rule (club members + any admin, not the tariff-rank
  cascade — see [TORCH.md](TORCH.md)).
- **Cohort not started yet** (`today < intake.starts_on`, ARG-106): the whole Рубка (`/chats`, `/diaries` — `ChatLayout`) is replaced client-side with a "N days until start" placeholder, **except the news channel** (`rooms.is_news`) — reachable via the «Новости» nav item (`/news` → `NewsRedirect`), since the welcome popup content is itself a news post and must stay readable during the wait. Opening it this way still hides the room list/Чаты·Дневники switcher around it (`ChatLayout.hideRoomList`, set by `routes.tsx`'s `withCohortGate` when the open room is news) — it would only dead-end back into the same placeholder for every other room. Frontend-only — no backend gate, since it's the participant's own not-yet-relevant content, not another user's (unlike the Observer 403 above). See [DATA_MODEL.md](DATA_MODEL.md) "Cohort-pending gate".

## List ordering

`GET /api/rooms` orders by **most recent message** (`MAX(Message.created_at)` per
room, non-deleted, `DESC`), not by `Room.created_at` — a room with fresh activity
sorts to the top, same as any chat app. A room with no messages yet (freshly
created dm/group) falls back to `Room.created_at` so it doesn't drop to the
bottom before its first message.

This is a server-side guarantee, not just a client trick: earlier, the "new
message bumps the room to the top" behavior was done **only** client-side
(`bumpRoom` in `hooks/useRealtime.ts`, mutating the react-query cache on the
`message.new` WS event) — it was lost on every refetch (`useRooms()` has no
`staleTime`, so remounting the chat section, a window-focus refetch, or the
`invalidateQueries` on WS reconnect all re-pulled the list and, before this
ordering existed, silently reset it to creation order). `bumpRoom` is kept as
an instant optimistic step between the WS event and the next fetch — the
following fetch now confirms the same order the server already computed, so
there's nothing left to "reset".

## Contact visibility & rank cascade (ARG-110)

`GET /api/users` is a lookup table (message senders, task/КБ authors, mentions —
used across 15+ frontend files), never sliced by visibility. The roster for
«начать чат»/«начать группу» is a separate, cascade-filtered endpoint:

- **`GET /api/users/contacts`** — candidates for a participant caller, scoped to
  their own `intake_id` (client-supplied `intake_id` is ignored for participants —
  never trust client ids, CLAUDE.md p.1). For an `admin` caller it accepts
  `intake_id` (the frontend's session-only `adminCurrentIntakeId`, see "Admin
  current intake selector" below) and returns the whole intake, unrestricted —
  admin keeps full oversight, this endpoint only narrows *participants'* view.
  Response is pre-sorted by tariff rank ascending (`list_contacts` in
  `app/api/users.py`) so the client can group it into sections by just watching
  `plan_id` change between consecutive items, without recomputing ranks itself —
  `role == "admin"` sorts as its own trailing block ahead of rank, so a tariff-less
  admin doesn't interleave alphabetically with tariff-less participants (both rank
  0). Holders of the cheapest tariff (`CHEAP_TARIFF_NAME`, "Наблюдатель") sort as
  their own block right before admins, regardless of rank — same tail-block
  treatment as the Argonauts roster (`_roster` in `app/api/argonauts.py`,
  "observers last"). The frontend labels the admin trailing block «Админ» rather
  than «Без тарифа» (`contactPlanKey` in `frontend/src/lib/planGroups.ts`, used by
  `NewChatModal`/`NewGroupModal`) — a role marker, not a real tariff.
- **Rank** (`services/visibility.py` `cohort_plan_ranks`) — tariffs (`plans`) have
  no FK to `intakes`; "the tariffs of a stream" is derived at query time as the
  distinct `is_active` plans actually held by that intake's users, sorted by
  `price` ascending, numbered 1..N. No plan / plan not in the map → rank 0 (the
  floor — also the degraded state for legacy plan-less users, not a special case).
- **Cascade rule** (`contact_visible`) — a participant of rank R sees platform
  participants of their own intake with rank ≤ R (their own tariff and everything
  cheaper), never a higher one. Writing to a **non-navigator** admin requires rank
  in the top 2 of the intake (`can_message_admin`) — below that, the admin isn't
  even listed as a contact.
- **`is_navigator`** (`users.is_navigator`, admin-only flag, see [AUTH.md](AUTH.md))
  — this specific admin bypasses the top-2 rule entirely: listed as a contact for,
  and reachable by, every rank of their intake.
- **`POST /api/rooms`** (dm creation, group member invite) calls the same
  `contact_visible` check server-side (`assert_peer_visible`) — the visibility
  rule isn't just a UI filter, it's the actual authorization (closes the IDOR
  where any `peer_id`/`user_id` could be used to force a room with anyone). Admin
  as the acting caller is exempt (unrestricted, as everywhere else in this file).
- **Asymmetric dm write** — a **non-navigator** admin can freely start/write a dm
  with any participant (admin write is never restricted), but the participant can
  reply only if their rank is in the intake's top 2. Enforced server-side in
  `assert_can_write`/`dm_write_allowed` (403 on the write path itself, not just a
  hidden composer) and surfaced to the client as `RoomOut.dm_write_locked` (dm-only,
  computed per-viewer in `list_rooms`/`get_room`) so the frontend can hide the
  composer instead of letting the participant hit a dead-end send button. A
  navigator has no such asymmetry — a normal two-way dm. `torch_scope` dms (Torch application, see TORCH.md) are exempt from the rank check too.
- **Unlocking on admin outreach** — the moment the non-navigator admin themselves
  sends (or forwards) a message into the dm, `rooms.dm_unlocked_by_admin` flips to
  `true` and the asymmetry is gone for that dm **permanently** (`dm_write_allowed`
  short-circuits to allowed; there is currently no way to re-lock it). Set in
  `unlock_dm_by_admin_message`, called from `assert_can_post` right after the write
  check on every post/forward — so admin outreach to a low-rank participant is
  exactly what opens the door, matching the intent of the rank gate (keep
  unsolicited low-tariff → admin contact capped, not admin → participant replies).
- **`RoomOut.peer_intake_id`** (dm-only, batch-computed alongside `dm_peer_map` in
  `list_rooms`/`get_room`) denormalizes the dm peer's ACTIVE `intake_id` — dm room
  access is purely membership-based, not intake-scoped (unlike channels), so an admin
  oversight account or a participant who moved between intakes (`PATCH /api/admin/users`
  `intake_id`) keeps every past dm indefinitely. `ForwardPicker.tsx` (see
  [MESSAGES.md](MESSAGES.md) "Forwarding messages") is the one place that reads it, to
  narrow the forward target picker's «Личные чаты» to the current intake. `null` —
  historical dm whose peer has no intake, never filtered out. Same idea as
  `owner_plan_id`/`owner_intake_id` on personal-diary rooms above, applied to dm.
- Not a second copy of the ranking rule: contacts and both dm rules (peer-check,
  write asymmetry) all call the same `cohort_plan_ranks`/rank-comparison helpers
  in `services/visibility.py`. Personal-diary visibility (below) does **not** —
  ARG-112 took diaries out of the rank cascade; they use only `intake_id`.

### Tariff change cleanup (`plan_id` changed after the fact)

`users.plan_id` was originally set-once (at provisioning) — `PATCH /api/admin/users/{id}`
now also accepts it, for the case that motivated it: downgrading an existing
account's tariff (e.g. a punitive downgrade to the cheapest one) instead of
recreating the user.

- Everything above in this section — contacts, diaries (ARG-114/117), dm write
  asymmetry, channel/task/KB plan tags — is a **live** check against the
  current `plan_id`, recomputed on every request. Changing `plan_id` alone
  already makes all of that correct on the very next request; nothing needs
  backfilling for these.
- The one thing that does NOT self-correct: **existing `room_members` rows**.
  A `dm` (and `group`) room's access check is "does a membership row exist?" —
  it never re-derives from tariff. So an old dm with someone who is no longer
  in the user's visible circle stays fully open (read AND write) after a
  downgrade unless something removes that row — and, symmetrically, a dm that
  was closed this way stays closed even after the tariff is restored unless
  something adds the row back. `update_user` runs
  `resync_dm_memberships_after_plan_change` (`app/services/rooms.py`) as a side
  effect whenever `plan_id` actually changes, in **either** direction:
  - it walks every `dm` room whose `dm_key` involves this user (not just ones
    where a membership row currently exists — that's what lets it find rooms
    to *restore* into, not just ones to prune),
  - for each, resolves the peer from `dm_key` and checks `contact_visible`
    under the new rank,
  - removes the user's own row if the peer is no longer visible (a
    non-navigator admin they can no longer message, or a participant of a
    higher rank), or adds it back if the peer is visible again and the row is
    missing.

  Only **the changed user's own** row is ever touched — the peer keeps their
  side and its history untouched either way, same one-sided-leave semantics as
  `DELETE /api/rooms/{id}/members/{id}` on a group. This makes a restored
  tariff bring the old dm straight back into `GET /api/rooms` on its own,
  without needing anyone to re-message first. As a second line of defense
  (e.g. membership went missing some other way), `POST /api/rooms` also self-heals
  on next contact: finding an existing room by `dm_key`, it re-adds whichever
  side's `RoomMember` row is missing instead of just returning the room as-is
  (`_create_dm`, `app/api/rooms.py`) — without that, `dm_key`'s uniqueness
  means a "new" dm with the same peer resolves to the same room, not a fresh
  one, so silently returning it with no membership row would reproduce the
  exact 403/can't-write symptom the tariff change was supposed to have fixed.
- Channel-type rooms (regular channels, personal diaries) need no equivalent
  cleanup: `assert_room_access` never consults `room_members` for `channel` at
  all (see "Membership & access checks" above) — a stale row there was already
  harmless there. `list_rooms`, however, used to leak such rows into the list
  regardless (`Room.id.in_(member_rooms)` was OR'd in unconditionally) — that
  branch is now restricted to non-channel rooms, closing the "shows in the room
  list, 403 on open" symptom this produced for pre-existing stale
  `room_members` in personal diaries/channels.
- **Not auto-pruned: group-chat membership.** A tariff-named group room (e.g.
  `scripts/create_plan_group_chats.py`'s «Игроки»/«Спецотряд») has no tag
  connecting it back to a plan — `group` is explicit-membership by design
  (assignment is stronger than tariff/stream, see `services/visibility.py`
  module docstring), so the platform doesn't guess which groups a downgrade
  should evict someone from. Remove them by hand via
  `DELETE /api/rooms/{id}/members/{user_id}` (owner/admin only) when downgrading
  someone who's in one of these.

## Channels — implicit access (variant А)

- No `room_members` rows are created for all users on a channel.
- Channel visibility is the rule "a platform participant sees all channels" — in code, not data.
- A `room_members` row for a channel appears **lazily**, only when a user first opens it, solely to store `last_read_message_id`. Avoids mass inserts and desync.

### Isolation by intake and plan (ARG-96)

"All channels" narrows for a regular (non-personal, non-news) channel: `rooms.intake_id`
(NULL = every intake) and `room_plans` (empty = every plan of the user's intake) both have to
pass — see [DATA_MODEL.md](DATA_MODEL.md) "Content isolation by intake and plan". Checked in
`assert_room_access` (channel branch) and mirrored in `list_rooms`' query filter so a
foreign-intake/plan channel doesn't even show up in the list. Admin bypasses both. Direct
`GET /api/rooms/{id}` on a channel outside the caller's intake/plan → 403 (same message as
"not a member" — existence isn't specially revealed beyond that). The news channel
(`is_news`) is exempt by construction — it stays cross-intake. `POST /api/rooms`
(`type='channel'`) and `PATCH /api/rooms/{id}` (channel edit, admin-only, rejects
personal/news) accept `intake_id`/`plan_ids`.

## DM dedup

- `rooms.dm_key` = canonical `"minUserId:maxUserId"`, `UNIQUE`. Creating a dm is deduplicated; races resolved via `IntegrityError`.

## Personal diary rooms

- `rooms.is_personal = true` marks a participant's personal homework-diary room. Homework entries are ordinary `messages` there. See [DYNAMICS.md](DYNAMICS.md).
- **Not owner-only.** The frontend's «Дневники» tab is a real "browse everyone's diary" feature (`RoomList.tsx`: own diary pinned, everyone else's under «Все дневники») — this is deliberate community/accountability UX, not an oversight.
- **Cohort-gated only, no rank cascade (ARG-96 intake gate; ARG-112 removed the ARG-110 rank cascade for diaries).** A diary room's own `intake_id` stays NULL on purpose (it's tied to a user, and the user already carries `intake_id`) — so visibility of an *other* user's diary is computed by comparing the diary owner and the viewer directly (`diary_visible` in `app/services/visibility.py`), not through the room's own columns or `room_plans`. The **only** requirement is the same `intake_id` — the owner's tariff plays no role (ARG-110 originally gated this by tariff rank too; ARG-112 dropped that on purpose, so all tariffs of a stream see each other's diaries). The owner always sees their own diary regardless; admin sees every diary. Checked in `assert_room_access` (personal branch) and mirrored in `list_rooms`' query filter (`others_personal_visible`), so an out-of-reach diary is both invisible in the list and 403 on direct `GET /api/rooms/{id}`. **An admin-owned diary is hidden from participants by default** (`diary_visible` returns `owner.diary_public and owner.intake_id == viewer.intake_id` for an `admin` owner, `False` unless both hold) — Dynamics isn't an admin feature, but `create_user` provisions a personal room for every new account regardless of role, so one can exist; this just keeps it out of participants' «Все дневники» by default (`diary_visible` is only consulted for a non-admin *viewer* to begin with — see the personal branch of `assert_room_access`). `users.diary_public` (`PATCH /api/admin/users/{id}`, admin-only field like `is_navigator` — 400 if set on a non-admin) is a manual, per-admin opt-in: turning it on shows *that one* admin's diary to participants of *their own* intake only, everyone else's admin diary stays hidden. It stays fully visible to **other admins** regardless of the flag (unrestricted oversight, unaffected by `diary_visible`), grouped into its own «Админ» section (see below, always rendered first) rather than reading as tariff-less. An admin always sees their own diary the same way any owner does.
- **Except the cheapest tariff, cut on BOTH sides independently (ARG-114 viewer side, ARG-117 owner side).** `is_cheap_tariff(session, user)` (`app/services/visibility.py`) — a viewer holding `CHEAP_TARIFF_NAME` (the same plan name that `OBSERVER_TARIFF_NAME` in `app/api/argonauts.py` re-exports, already excluded from the «Аргонавты» roster) never sees anyone *else's* diary, regardless of intake match (ARG-114) — checked alongside `diary_visible` in `assert_room_access`'s personal branch, and mirrored in `list_rooms`'s `others_personal_visible` (forced `false()` for such a viewer instead of the usual intake-`exists()` clause). Symmetrically, a diary OWNED by a `CHEAP_TARIFF_NAME` holder is invisible to everyone but the owner and admins (ARG-117) — same two call sites, opposite direction: `assert_room_access` additionally checks `is_cheap_tariff(session, owner)` (that whole branch already runs only for a non-admin viewer, so no extra role check needed), and `list_rooms` adds a negated correlated `exists().where(Plan.id == Owner.plan_id, Plan.name == CHEAP_TARIFF_NAME)` to the `others_personal_visible` EXISTS clause — deliberately NOT a single resolved-once `cheap_plan_id` compared with `==`: `plans.name` carries no uniqueness constraint (harmless in prod where only one such plan is ever created, but the test suite creates a fresh same-named plan per test — a single "the" id would silently pick an arbitrary one and miss the owner's actual plan row). Neither check touches `diary_visible` itself — the *owner's* tariff still plays no role for every OTHER plan (ARG-112's original rule stands); only this one plan is special, on both the viewer and the owner side, independently. Both checks are independent of `is_observer` (which blocks the whole Рубка, own diary included). The cheap-tariff holder's own diary is unaffected either way — they still see it, and so do admins regardless of whose diary it is. `UserOut.is_cheap_tariff` (`GET/PATCH /api/auth/me`) exposes the flag so the frontend can skip straight to the owner's own diary — `ChatLayout.tsx` redirects `/diaries` to `/diaries/{own room id}` for such a viewer instead of rendering the (now perpetually empty for them) «Все дневники» list.
- **Grouped by tariff on the client (display only, not a visibility filter).** `RoomOut.owner_plan_id`/`owner_plan_name` carry the diary owner's plan (batch-joined in `list_rooms`/`get_room`, `app/api/rooms.py`) — `RoomList.tsx` groups «Все дневники» into one `sectionHeader` per tariff via `groupDiariesByPlan` (`features/chat/util.ts`, thin wrapper over the generic `groupByPlan` in `lib/planGroups.ts`), ordered the same way `GET /api/plans` returns them (all tariffs including deactivated ones, price-ascending — the public, any-authenticated-user counterpart of admin-only `/api/admin/plans`, id+name only; unlike the intake bot's tariff list, this one does not filter on `is_active`, see [DATA_MODEL.md](DATA_MODEL.md) `plans`). `groupByPlan` buckets by `owner_plan_id`, sorts by that same price order, and always puts a `NULL`-id bucket ("Без тарифа") last. An admin owner is deliberately given a **sentinel** `owner_plan_id = -1` (`_ADMIN_OWNER_PLAN_ID` in `app/api/rooms.py`, not a real row in `plans`) alongside `owner_plan_name = "Админ"` — bucketing by name instead would've silently merged every admin diary into "Без тарифа" (`groupByPlan` keys on `id`, not `name`); the sentinel earns it its own section. `groupDiariesByPlan` post-processes `groupByPlan`'s output to move that sentinel section (matched by the same `-1` key, mirrored client-side as `ADMIN_OWNER_PLAN_KEY`) to the **front** of the list, ahead of every real tariff — an admin diary is exposed one at a time via manual `diary_public` opt-in (see above), so when it *is* shown it should be impossible to miss, not buried after the tariff sections. Every other section keeps `groupByPlan`'s price-ascending order, "Без тарифа" last — **except in the admin's own view** (`groupDiariesByPlan` takes an `isAdmin` flag, only `RoomList.tsx` passing `true` there): the cheapest real tariff section is moved to the very bottom (after "Без тарифа") and «Спецотряд» takes the vacated first tariff slot instead, a display-only reprioritization for admin's own «Все дневники» triage. This swap is intentionally admin-gated rather than unconditional: for a non-admin viewer the cheapest tariff's diaries are already invisible per ARG-117 above, so the section that would land first in *their* list is often «Спецотряд» itself — applying the same swap there would wrongly bury it. Since ARG-112, which tariff section a diary lands in is purely cosmetic — nothing is filtered out by it (unlike the admin section's *visibility*, which the `diary_public` opt-in does gate).
- **Cover (`avatar_media_id`).** Only the diary's **owner** can set/clear it, via `PATCH /api/rooms/{id}/avatar` (`{avatar_media_id: <own image asset id> | null}`) — 403 for anyone else, including admin oversight of a participant's diary (not an admin feature); 403 on a non-personal room. Asset must be `kind='image'` and owned by the caller (same check as the user-profile avatar in `update_me`, `api/auth.py`). Presigned the same way as user/sticker avatars (`presign_asset_urls`, no `assert_media_access` — the room's own access check already gated the read). No fallback to the owner's user avatar: a diary without a cover shows the plain initials placeholder (`Avatar` component), same as before this field existed. No realtime push on change — other viewers pick it up on their next `GET /api/rooms`.

## News channel & forwarding

- **News channel** — one `rooms.is_news = true` room **per intake** (ARG-104; was a
  platform-wide singleton before — see docs/DECISIONS.md if resurrecting that). Gated by
  the same intake+plan double filter as a regular channel (ARG-96, `assert_room_access`) —
  a participant sees only their own intake's news, not other intakes'. `ensure_news_channel(session, intake_id)`
  gets-or-creates the channel for one intake; called from app lifespan (bootstraps a
  channel for every existing intake), from `forward_message`'s legacy path, and from
  `scripts/provision_second_intake.py`. `uq_rooms_news_per_intake` (partial unique on
  `intake_id` `WHERE is_news`) enforces one per intake. Top-level posts are admin-only;
  everyone in that intake reads.
- **Forwarding** — any participant can forward any message they can read into any room
  they can post a top-level message to (DM, group, own diary; news channel top-level
  stays admin-only, same rule as a normal `send_message` there). Not limited to news
  anymore — see "Forwarding messages" in [MESSAGES.md](MESSAGES.md) for the endpoint,
  target authorization, and the `ForwardPicker` UI. It is a **copy** (text/sticker/
  attachments) with `messages.forwarded_from_sender_id` set to the original author
  ("переслано от X" / forwarded from X), so the post lives independently of the original.
  An admin picks a specific news channel row directly from the picker (it already carries
  its own intake) — there is no separate "which intake?" step; that only survives in the
  legacy `target_intake_id` path (see MESSAGES.md) for stale cached clients.
- **Admin "current intake" selector** — a session-only (not persisted) UI context set in
  `AdminLayout`, shared across the Задачи/КБ/Чаты admin screens (`stores/ui.ts`
  `adminCurrentIntakeId`). For most of those lists it's a client-side filter (a
  "filtered, not the full list" banner over an already-fetched full list) — it does
  **not** change server-side authorization there; admin still
  bypasses the intake/plan gate entirely (`user.role == "admin"` in
  `assert_room_access`/`list_rooms`). The one exception is `GET /api/users/contacts`
  (ARG-110, "Contact visibility & rank cascade" above): the frontend sends it as
  the `intake_id` query param and the server actually scopes the query to it —
  still not a new *restriction* (admin sees the whole selected intake, unranked),
  just where the narrowing happens.
  - **Auto-defaults to the latest intake.** `AppShell` sets `adminCurrentIntakeId` to
    `GET /api/admin/intakes`' first row (newest `starts_on`) the first time it loads for
    an admin whose selector is still untouched (`null`) — otherwise every fresh session
    opened onto "all intakes at once", which read as noise once there are several. Fires
    **once per session** (a ref guard): after that, an admin picking «Все экспедиции»
    (back to `null`) in `/admin/expeditions` sticks — the auto-pick doesn't fight it.

## Stream subgroup rooms

- A `stream`-type task auto-creates one **group** room per bracket node at the moment
  that node becomes *ready* — i.e. every member has submitted the text of its round
  (`open_ready_node` → `ensure_node_room` in `services/stream.py`, modelled on
  `ensure_news_channel`). There is no global stage flip: a pair that finishes early gets
  its room immediately, while its neighbours are still writing. Name: `Поток «<задача>» · <Пара N|Четвёрка N|…|Финал>`;
  `created_by` = the task's admin. The link lives on `task_stream_nodes.room_id` — there is
  no column on `rooms`.
- Group rooms have **no lazy membership** (`assert_room_access` rejects a group without a
  `room_members` row), so rows are inserted for every node member at creation. A
  participant of a 16-person stream ends up in 4 such rooms — one per round.
- `RoomOut` carries `stream_node_id` / `stream_task_id` (resolved by a batch join in
  `list_rooms`) so the client can hang the phrase-voting widget on those rooms.
- Because the server creates them, members are told via the **`room.created`** WS event
  (fired `after_commit`, per member); without it the room would only appear after a
  reconnect. See [TASKS.md](TASKS.md) "Поток".
- **The room closes when the node's phrase is approved** (`close_node_room`, called from
  both approval paths — unanimity and an admin force). The stage is over; there is nothing
  left to agree on, and leaving it open would keep a per-round chat around forever.
  Closing = deleting the room's `room_members` rows: since group rooms have no lazy
  membership, the room then disappears from every list and returns 403 to everyone,
  admins included. The `rooms` row and its messages stay in the DB (there is no
  `rooms.deleted_at`, and `messages` FK it) — history survives, it is just unreachable;
  `task_stream_nodes.room_id` stays too, so `ensure_node_room` will not recreate it.
  Members are told via the **`room.closed`** WS event; `StreamNodeOut.room_id` goes `null`
  once the node is approved, so the UI stops linking to a room that would 403.

## Calendar link

Events may be room-scoped (`calendar_events.room_id`); their visibility follows room access. See [CALENDAR.md](CALENDAR.md).

## Вопрос-виджет комнаты (`rooms.prompt_text`, ARG-171)

Необязательный вопрос над композером комнаты, напр. «О чём горит твой факел?» в чате Грота. Не пусто → в `ChatPane` над композером рисуется строка «🔥 вопрос [Ответить]» (`RoomPrompt.tsx`; когда в комнате можно писать, нет открытого треда/правки и лента не прокручена вверх). «Ответить» **не открывает свой ввод**, а «цепляет» вопрос к родному композеру (`useUiStore.pendingPrompt`, как цитата/дневник): над полем появляется плашка с вопросом и крестиком, следующее сообщение уходит обычным путём (outbox, вложения и т.д.) с текстом `🔥 <вопрос>\n\n<ответ>`; крестик снимает вопрос, и композер снова обычный. Видят все участники комнаты, автор правит/удаляет как любое своё сообщение, частоты нет. Колонка отдаётся в `RoomOut.prompt_text`; API для её правки нет — задаётся вручную (`UPDATE rooms SET prompt_text = '…' WHERE id = …`).

## Закрепление комнат (`rooms.pin_order`, ARG-172)

Необязательное число: комната с `pin_order` показывается выше остальных своей секции («Группы»/«Чаты») в списках Рубки и «Грота», по возрастанию (1 — самая верхняя); остальные сохраняют серверный порядок (по последней активности). Сортировка клиентская (`RoomList.tsx`), колонка отдаётся в `RoomOut.pin_order`; API для правки нет — `UPDATE rooms SET pin_order = 1 WHERE id = …`.

**Бейджи.** Непрочитанные в комнатах раздела «Грот» (`torch_scope`) считаются в бейдж пункта меню «Грот» (`NavBadges.torch`), а не «Рубки» — когда раздел самому пользователю открыт (админ или `torch_unlocked`). Пока он закрыт заглушкой, такие комнаты (чат заявки) живут в Рубке и считаются там (см. `useNavBadges`, `RoomList.torchLocked`).

«Рубка», «Чаты», «Дневники» и «Грот» показывают число комнат с непрочитанными сообщениями. Бейдж отдельной комнаты и бейдж «Новости» показывают число непрочитанных сообщений.

Бейджи «Чаты» и «Дневники» и их вклад в бейдж «Рубки» используют те же фильтры потока, что и списки комнат. Общие каналы и закреплённый дневник администратора включаются в счётчик. Поиск по списку не меняет бейдж. В режиме «Все экспедиции» учитываются комнаты всех видимых потоков.
