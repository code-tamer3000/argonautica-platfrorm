# Auth & Access

> Source: docs/archive/{PLATFORM_SPEC.md §4.1/§6.1/§6.2, DECISIONS.md, OPERATIONS.md §1}, restructured 2026-07-06.
> Endpoints: `/api/auth`, `/api/admin`. Tables: `users` (see [DATA_MODEL.md](DATA_MODEL.md)).

## Model

- **Closed platform, no self-signup.** Admin provisions accounts; login = Telegram username (`users.username`; `argo_user_<id>` if the applicant has none), `email` optional.
- **Two roles** (`users.role`): `participant` (KB, chats, own profile) and `admin` / author (content + moderation + everything).
- **Per-flag grants** (not roles), admin-togglable via `PATCH /api/admin/users/{id}`:
  - `can_create_groups` (default true) — may create group rooms.
  - `can_access_cabin` (default false) — see [CABIN.md](CABIN.md).
  - `graduated_at` (NULL by default) — **экспедиция пройдена**, set by submitting the exit survey: not a gate but an end-of-path state (Dynamics hidden, Tasks collapse to submitted, Рубка read-only). See [SURVEY.md](SURVEY.md).
  - `is_navigator` (default false, only meaningful with `role=admin`) — this
    specific admin is visible and messageable in «начать чат» for EVERY tariff
    rank of their own intake, bypassing the top-2-tariff write-permission rule
    (ARG-110, see [ROOMS.md](ROOMS.md) "Contact visibility & rank cascade").
    Setting it on a non-admin → 400. A navigator is a full admin everywhere else
    with one frontend-only exception: the «Воронка» admin section is hidden from
    their nav and route table (`ADMIN_SECTIONS`/`visibleSections` in
    `frontend/src/features/admin/sections.tsx`) — a navigator's job is to be a
    reachable contact for participants, not to work the sales funnel; this is a
    UI declutter, not a new server-side permission (the backend endpoints behind
    it are unaffected, still gated by plain `require_admin`).
  - `diary_public` (default false, only meaningful with `role=admin`) — this
    specific admin's personal diary is shown to participants of their own intake
    in «Все дневники» (admin diaries are hidden from participants by default, see
    [ROOMS.md](ROOMS.md) `diary_visible`). Setting it on a non-admin → 400. Has no
    effect on visibility to other admins (always unrestricted) or on the owner's
    own view of their diary.
  - `plan_id` (nullable, previously set only at provisioning) — changes an
    existing participant's tariff after the fact (e.g. a punitive downgrade to
    the cheapest tariff, or restoring it back). Every rank/tariff-scoped check
    (diaries, contacts, task/KB/channel plan tags — ARG-110/114/117, see
    [ROOMS.md](ROOMS.md)) reads `plan_id` live on each request, so it
    self-corrects immediately in **either** direction — the one thing that does
    NOT self-correct is dm membership rows, which the endpoint syncs to the new
    circle as a side effect (`resync_dm_memberships_after_plan_change`, see
    [ROOMS.md](ROOMS.md) "Tariff change cleanup"): removed if the peer is no
    longer visible, added back if a restored tariff makes them visible again.
    An already-`submitted`/`accepted` common task is exempt from the live plan
    check for its own assignee and for admins (see
    [TASKS.md](TASKS.md) "Isolation by intake and plan") — a downgrade closes
    off new tariff-scoped work, not history already handed in. Group-chat
    membership (e.g. a tariff-named group room created by
    `scripts/create_plan_group_chats.py`) is NOT auto-synced — groups are
    explicit-membership by design; remove the user via
    `DELETE /api/rooms/{id}/members/{user_id}` by hand if needed. Landing
    specifically on the cheapest tariff **from a paid one** additionally starts
    Междумирье — a 5-day grace period, see [LIMBO.md](LIMBO.md).

## Expedition capabilities (ARG-261)

`app.services.expedition_access.get_expedition_capabilities` reads current
assignments for an authenticated account and an existing expedition.
Callers pass the expedition resolved from the target object, or validate the
requested expedition when the operation has no existing object. An absent
or unknown expedition returns no capabilities.

- Global administrators can administer every existing expedition. A global
  assignment does not imply a participant profile or navigator assignment.
- An active membership grants access to its expedition. An admin profile
  under that membership grants administration in the same expedition.
  Navigator status lives on that admin profile.
- Delegated Cabin review requires a current participant profile and a
  review grant on its membership. It grants read-only review in that scope.
  Domain callers still constrain queries to objects in the same expedition.

The resolver reads the assignments from PostgreSQL on each call. Existing
HTTP, session and WebSocket entry points adopt it in their respective tasks.

## Participation session (ARG-262)

`identity.expedition_sessions` stores the selected expedition and revision for
each authenticated sid. Initial selection checks the old session choice and
the account preference against current capabilities, then checks the account's
home intake. Any of these choices requires current access. The account preference is used
only when initializing a session; switching one sid does not switch another.

Scoped writes call `require_participation_context` with the signed-in account,
sid, client revision and expedition resolved from the object. The shared
session lock is held through the caller's transaction and serializes the write
with an exclusive switch. The server reads live capabilities; the stored
snapshot only detects a changed authorization state. A stale revision or
changed capability set requires reloading the context. Reloading clears an
inaccessible selection and rotates the revision.

The participation API uses the signed token's account ID and sid. For a legacy
admin with a concrete choice, the participation list and switch synchronize
`public.expedition_sessions` for the older domain routes and WebSocket. A change
to the legacy intake rotates its own revision so a form opened before the
switch is rejected. The legacy selector continues to serve existing clients.

`GET /api/auth/participations` returns `available_participations` (stream ID,
name and dates, newest first) and `participation` (the current `revision` and
`capabilities`). The list contains active memberships, or all streams for a
platform administrator. With no selection, `capabilities.expedition_id` is
null and the capability flags are false. `GET /api/auth/me` adds the same fields
alongside its existing profile fields. A legacy token without a sid can still
read its profile and receives an empty list and null participation.

`PUT /api/auth/participation` accepts `{"expedition_id": 123}` and takes the
current revision in `X-Expedition-Revision`. It returns the updated
`participation` object. An unavailable stream returns 403. On 409, reload
`GET /api/auth/participations` to obtain the current selection and revision.
Both participation endpoints require an active account and a token with sid.
The list also returns `legacy_revision` for a signed-in legacy admin with a
concrete choice. The switch uses the participation revision, and older
domain calls and WebSocket use the legacy revision.

The header uses the list and switch API. A successful switch reloads the
application in the new context and signals tabs on the same session. A
conflict reloads the context as well. The query cache is restored after the
context is known and scoped by account, expedition and revision. Until the
domain routes migrate, the shell mounts legacy sections only for a matching
admin or home-intake participant context. Other selected participations still
appear in the selector.

## JWT flow

- **Access token** — short-lived, stateless, sent as `Authorization: Bearer <token>`.
- **Refresh token** — carries a `jti`; the `jti` is whitelisted in Redis so it can be revoked (logout a device, ban). See Redis uses in [DATA_MODEL.md](DATA_MODEL.md).
- TTLs from config: `JWT_ACCESS_TTL_MINUTES`, `JWT_REFRESH_TTL_DAYS`.
- **Clock skew:** time claims (`iat`/`exp`/`nbf`) are validated with a 60-second leeway
  (`CLOCK_SKEW_LEEWAY` in `app/core/security.py`, RFC 7519 §4.1). Without it a one-second
  forward step of the system clock (NTP correction, VPS migration) makes a just-issued
  token "not yet valid" and logs the user out with a 401.
- Passwords hashed with **argon2** (`argon2-cffi`), never plaintext; transparent rehash on login when params change.

## Endpoints (`/api/auth`)

| Endpoint | Behavior |
|---|---|
| `POST /login` | IP rate-limited (anti-bruteforce). **Anti-enumeration:** identical response for "no such user" and "wrong password". |
| `GET /recovery-link` | Public (login screen has no token). `{url}` = `https://t.me/<TELEGRAM_INTAKE_BOT_USERNAME>?start=forgot_password` for «Забыли пароль?», `null` when unset (frontend hides the link). Password recovery itself happens in the intake bot's service mode, matched by Telegram **id** (`users.tg_id` / `intake_applications`), never by username — see [INTAKE_BOT.md](INTAKE_BOT.md). |
| `POST /refresh` | **Rotation:** revoke the presented `jti`, issue a new pair. |
| `POST /logout` | Idempotent revoke of the refresh `jti`. |
| `POST /change-password` | Allowed while `must_change_password=true` (first login). |
| `GET /me` | Current profile (signed `avatar_url`, bio, settings). Reachable even when `must_change_password` or `survey_required`. |
| `PATCH /me` | Update display_name/bio/avatar/settings; avatar must be the caller's own image asset (else 403/404); `extra="forbid"`. |

## Provisioning (admin, `/api/admin`)

- Whole router under `require_admin`.
- `POST /users` — server generates a one-time password, returns it **once**, sets `must_change_password=true`.
- `PATCH /users/{id}` — whitelisted fields only (`role`, `can_create_groups`, `can_access_cabin`, `is_navigator`, `diary_public`, `intake_id`, `plan_id`). Toggling `can_access_cabin` false→true sends a `cabin_granted` notification — see [NOTIFICATIONS.md](NOTIFICATIONS.md). Setting `is_navigator=true` or `diary_public=true` on a non-admin → 400. Setting `plan_id` to an id that doesn't exist in `plans` → 400; changing it syncs dm memberships in both directions as described above.
- Bulk account creation runbook and the password-delivery bot: [OPERATIONS in archive] and [TELEGRAM_BOT.md](TELEGRAM_BOT.md).
- **First admin (chicken-and-egg):** `POST /users` requires an admin already logged in, so the very first account on a fresh stack can't come from it. `backend/scripts/bootstrap_admin.py` is the one exception — run inside the backend container (`python -m scripts.bootstrap_admin <username>`): creates the user with `role=admin` if new (one-time password printed once), or promotes it in place if it already exists. Idempotent, safe to rerun. `make local-up` runs it automatically for `admin` on the local stack.

## Authorization — threat #1

Every read/action checks membership/role **server-side**; never trust client-supplied `id`/`room_id` (IDOR / broken access control). Dependency chain in `api/deps.py`: `get_current_user → get_current_active_user → require_admin`. `get_current_active_user` is also the platform-wide gate: it rejects users who must change their password (`must_change_password`) and users who owe the exit survey (`survey_required` → 403 `Survey required`, see [SURVEY.md](SURVEY.md)). The WS handshake rejects both flags too. Cabin adds `require_cabin_access` and Dynamics adds `require_not_graduated` (rejects graduates, `graduated_at`). See per-endpoint patterns in [API_CONVENTIONS.md](API_CONVENTIONS.md).

## Security notes

- Only WSS/HTTPS. WS handshake validates the JWT (see [MESSAGES.md](MESSAGES.md)).
- Token storage on the frontend (httpOnly-cookie + CSRF) is an **open question** — currently access in memory, refresh via the API client. See [FRONTEND.md](FRONTEND.md).
- Rate limits (login/send/upload) in [API_CONVENTIONS.md](API_CONVENTIONS.md).

## Offline session bootstrap (frontend, ARG-146)

PWA is the only mobile access, and must survive a fully cold offline launch (process
killed, network off, app reopened) without hanging on a spinner:

- `AuthContext` caches the last successful `GET /me` response in IndexedDB
  (`lib/authUserCache.ts`, store `authUser`) — one record, no TTL.
- Bootstrap (`AuthContext.tsx`): `/me` fails with a network error (not 401) →
  - cached `user` present → `status: 'authed'` immediately from cache, `stale: true`
    (not confirmed by fresh server data yet), background retry of `/me` continues on a
    5s loop until it succeeds or gets a real 401.
  - no cached `user` (first offline launch, or cache cleared by logout) →
    `status: 'offline'`, `AuthGuard` renders `OfflineScreen` ("Нет связи с сервером",
    button «Повторить» wakes the retry loop early) instead of the spinner.
- A real 401 (refresh token dead/revoked) still goes through the existing
  `onUnauthorized` → `reset()` path immediately, regardless of any cache — the cached
  `user` is UI-only and never substitutes for a server-side auth decision (ADR-018
  unaffected).
- Cache is cleared only on logout (`features/auth/api.ts::logout`, alongside
  `mediaCache`/offline playlists — see [FILES.md](FILES.md)), same reasoning: shared
  device, private data must not outlive the session.
- `ConnectionBanner`/`useConnectionStatus` already key off `navigator.onLine` +
  WS status independently of auth state, so once `AuthGuard` stops blocking the app
  tree on this scenario, the banner shows "офлайн" for free — no separate wiring
  needed.
- The PWA app-shell icon assets (`/media/star.webp` etc.) must be in the service
  worker's precache `globPatterns` (`vite.config.ts`) or they render broken on a
  cold offline start same as any other uncached asset — `webp` was missing and is
  now included.
- `dashboard` (`/api/dashboard`, the "Круг Экспедиции" home screen) was added to
  `queryPersist.ts`'s `PERSIST_KEYS` alongside rooms/messages, since it's the
  landing page and would otherwise still spin on a cold offline start even though
  auth is unblocked. Other screens (KB, tasks) remain unpersisted — extending
  further is a separate task.
