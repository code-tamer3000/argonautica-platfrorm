# Notifications (bell)

> Source: docs/archive/{PLATFORM_SPEC.md §4.15, DATA_MODEL.md, DECISIONS.md, PROGRESS.md st.20/26}, restructured 2026-07-06.
> Endpoints: `/api/notifications`. Table: `notifications` (see [DATA_MODEL.md](DATA_MODEL.md)). Service: `services/notifications.py`.

In-app notification feed (header bell). Stored in **Postgres** (needs history, survives reload, future web-push) — this is domain data, unlike ephemeral typing/presence.

> **Observers** (`users.is_observer`, see [AUTH.md](AUTH.md)) have no feed: the `/api/notifications` router is behind `require_participant` → 403, and the bell is hidden. Generation also skips them — `_news_recipients`, `_mention_recipient_ids` and `broadcast_admin` filter out observers so no orphan rows accumulate.

## Kinds

| kind | Trigger | room_id / message_id / actor_id |
|---|---|---|
| `dm` | direct message to you | set |
| `reply` | reply in a thread on your message, **or** a quote reply to your message (Telegram-style «ответить», see [MESSAGES.md](MESSAGES.md) «Quotes») | set |
| `mention` | someone `@`-mentioned you in a message you can see | set |
| `news` | post in the news channel for your intake | set |
| `cabin_granted` | admin opened Cabin access to you (system) | all of room/message/actor NULL |
| `torch_granted` | admin opened Факел access to you (system) — `torch_unlocked` false→true, see [TORCH.md](TORCH.md) | all of room/message/actor NULL |
| `admin` | admin broadcast to everyone | room/message/actor NULL; `title`/`body` set (heading + text) |
| `task_returned` | admin/cross-author returned your submission for rework (system) | room/message/actor NULL; `task_id` set |
| `task_comment` | admin posted a comment on your submission | room/message/actor NULL; `task_id` set |
| `survey_submitted` | a participant submitted the exit survey (system, recipients = all admins) | all of room/message/actor NULL |

> `journal_missed` (yesterday's homework day not closed) was **removed** — it annoyed users. The `kind` value is left in the CHECK set for backward-compat, but nothing generates it anymore; the `ref_date` column is legacy. A data migration deletes the old rows.

## Generation & delivery

- Message-driven kinds are generated in the send transaction (`on_new_message`): recipients = thread-root author (reply) / the other dm participant / participants of the news channel's intake. All notifications originating in a news channel, including replies and mentions, use that intake even when the posting admin belongs to a different intake. Observers and the sender are excluded.
- **DM burst collapsing.** If the recipient already has an **unread** `dm` notification from the same `actor_id` in the same `room_id`, a new DM message updates that row in place (`message_id`, `created_at`, `group_count += 1`) instead of inserting a new one — several messages sent in a row by the same person show as one bell item ("wrote you N messages"), not N separate ones. The next DM after the group is read starts a fresh row. The WS `notification.new` event refreshes the feed from the server so that the bell respects any concurrent read.
- **News grouping.** Each recipient gets one unread notification per news channel for new posts, including posts published by different admins. The item shows the number of posts and previews the latest one. Reading the latest post clears the group. The next post starts a fresh item.
- **Quote reply → `reply`** — a second, lower-priority layer on top of the primary kind (`_quote_recipient`, `setdefault`-merged): if the message carries `quoted_message_id`, the quoted message's author gets `reply` too, unless they already have the primary kind for this message (thread-root author / dm peer / news — never overridden) or quoted themselves. This is why a plain top-level post in a group/channel that quotes someone now DOES notify, even though a plain top-level post normally doesn't (see [MESSAGES.md](MESSAGES.md) «Quotes»).
- `mention` — parsed from the message body (`@username`, case-insensitive, Telegram-style handle chars). Recipients must have **access to the room** (channel → any user; dm/group → members only — never notify a non-member, IDOR). Additive to the primary kind but **deduped per user**: if a mentioned user is already the reply/quote/dm/news recipient, they get one notification and the higher-priority kind wins (no double-ping). Self-mentions are skipped.
- `cabin_granted` — `notify_cabin_granted` on the `can_access_cabin` false→true transition (see [CABIN.md](CABIN.md)).
- `torch_granted` — `notify_torch_granted` (`services/notifications.py`), called from `grant_torch_access` (`services/torch.py`) on the `torch_unlocked` false→true transition only (idempotent re-grant does not re-notify). System kind — room/message/actor NULL; frontend routes the click to `/torch` (`useOpenNotification.ts`).
- `survey_submitted` — `notify_survey_submitted` (`services/notifications.py`), called from `POST /api/survey` right after the response is flushed. Recipients = every `role == "admin"` user. **Burst-collapsed like DM, but keyed only on `(user_id, kind, read_at IS NULL)`** — no `actor_id`/`room_id` in the key, since each submission is a different participant: while an admin has an unread `survey_submitted` row, the next submission just increments its `group_count` instead of inserting a new row, so several submissions in a row show as one bell item ("3 новых анкеты") rather than N separate ones. System kind — room/message/actor NULL; frontend routes the click to `/admin/survey`.
- `task_comment` — `notify_task_comment` after `POST /api/tasks/submissions/{id}/comments` by an admin. Recipient = submission assignment owner; self-comments, participant comments and observers are skipped. Bell + native push are delivered after commit; the master push switch is respected. Click opens `/tasks/{task_id}`. Review comments on return keep the existing `task_returned` notification without a second ping.
- `task_returned` — `notify_task_returned` (`services/notifications.py`), called from `POST /api/tasks/assignments/{id}/review` (`action="return"`, see [TASKS.md](TASKS.md) «Review») after `assignment.status = "returned"` is flushed. System kind — room/message/actor NULL, `task_id` set; frontend routes the click to `/tasks/{task_id}` (`useOpenNotification.ts`).
- `admin` — `broadcast_admin` (one row per user, `title`/`body` set). Endpoint: `POST /api/admin/notifications/broadcast` (admin-only, body `{title, body}`, returns `{recipients}`).
- Realtime delivery over the personal Redis pub/sub channel `user:{id}` → WS events `notification.new` / `notification.read` / `notification.removed` (see [MESSAGES.md](MESSAGES.md)).
- `preview` (bell item + web-push body, both built by `_preview()`) is always plain text: the `<!--journal:key-->` marker is stripped first, then inline formatting markers (`**`/`*`/`++`, see [MESSAGES.md](MESSAGES.md) "Inline formatting") via `strip_inline_marks()`, then truncated to 120 chars. Mention parsing (`_mentioned_usernames`) runs on the raw `content` beforehand, not the preview — `**@user**` still notifies (`*` isn't a word character, so the mention lookbehind still passes).
- **Zoom links redacted for the cheapest tariff, `kind == "news"` only (ARG-116).** Same `redact_zoom_links` used for the news feed itself ([MESSAGES.md](MESSAGES.md) "Zoom links hidden…") — a `news`-kind preview is masked when the recipient holds `CHEAP_TARIFF_NAME`. `on_new_message` computes the preview once per message but recipients can differ, so it computes both variants (plain + redacted) plus the set of cheap-tariff recipients (`cheap_tariff_user_ids`, `app/services/visibility.py`) up front and picks per-row before building `NotificationOut`/the push payload — the live WS `notification.new` and native push both carry the recipient-correct text. `GET /api/notifications` and the dashboard's `news_preview` (`api/dashboard.py::_news_preview`) redact the same way at read time, keyed off the *viewer's* tariff, not the row's.

## Feed visibility (read retention)

`GET /api/notifications` never returns the full history: it's unread notifications
plus read ones whose `read_at` is within the last 48h (`READ_FEED_RETENTION` in
`app/services/notifications.py`). Older read notifications remain in Postgres.
Legacy notifications from a different intake's news channel are excluded from
the feed and the unread count. Room-based notifications are scoped to the
participant's intake or the intake selected by an admin. For personal diaries,
the scope comes from the owner. Shared rooms, cross-intake Grotto rooms and
system notifications without a room remain visible in every scope. Admins can
switch to «Все экспедиции» to see activity from all available rooms.
The dashboard and bell use the same scope and count.

`POST /api/rooms/{room_id}/read` marks linked notifications through the requested
message in the same room and thread. The main feed marks only top-level messages.
A DM or news group stays unread until its latest message is read. System notifications
keep their existing state. The personal WS event `notification.read` refreshes
the bell and dashboard when this updates any notifications.

## Endpoints

- `GET /api/notifications` returns the feed. `POST /api/notifications/read` marks all notifications visible for the selected intake, marks through an `up_to_id` cursor, or marks one item by `notification_id`. The bell also passes the item's `message_id` for a single message notification to leave a newer DM burst unread.
- `GET /api/admin/notifications/prefs` (admin-only) — per-user overview: resolved notification toggles (`push_enabled` + `dm`/`reply`/`news`/`admin`) + active push-subscription count. Powers the admin "у кого включены" view.
- Indexes: `(user_id, id)` feed; partial `WHERE read_at IS NULL` unread count.

## Native push (Web Push / VAPID)

Delivery while the app is closed, via the standard W3C Web Push protocol (self-hosted, no third party — `pywebpush` with a VAPID keypair from env). Layered **on top of** the same generation points as the in-app feed: wherever we write a `notifications` row + publish the `user:{id}` WS event, we also `enqueue_push` (best-effort, fire-and-forget background task with its own session — never inside the request transaction, never blocking the response).

- Pushed kinds: `dm`, `reply`, `mention`, `news`, `admin`, `cabin_granted`, `torch_granted`, `task_returned`, `task_comment`, `survey_submitted`. Deadlines are **not** pushed yet (no scheduler exists; deferred).
- Per-user prefs live in `User.settings["notifications"]`: master `push_enabled` + per-kind toggles (`dm`/`reply`/`mention`/`news`/`admin`), all default on (opt-out). In-app feed is **not** gated by these — toggles only mute native delivery. See `services/notify_prefs.py` (`push_allowed`).
- Subscriptions: `push_subscriptions` table (one row per browser/device, unique `endpoint`). Endpoints returning 404/410 are pruned on send. Endpoints: `GET /api/push/vapid-key`, `POST /api/push/subscribe`, `POST /api/push/unsubscribe`. Without VAPID keys configured, `vapid-key`/`subscribe` return 503 and `enqueue_push` is a no-op (dev/test).
- Config: `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` / `VAPID_SUBJECT` env vars (generate the keypair once — see below). Frontend service worker (`frontend/src/sw.ts`, injectManifest) handles `push` → `showNotification` and `notificationclick` → focus/navigate. iOS delivers push **only** for an installed PWA (Add to Home Screen, iOS 16.4+) — surfaced in the profile UI.

Generate a VAPID keypair (once) and set the env vars on each stand. Both values are **base64url (unpadded)**: the private key is the raw 32-byte scalar (what `pywebpush` passes to `webpush`), the public key is the 65-byte uncompressed point (what the frontend feeds `applicationServerKey`). Do **not** just `print(v.public_key)` — that prints the key *object*, not the string; you must serialize:

```python
from py_vapid import Vapid01
from cryptography.hazmat.primitives import serialization
import base64

v = Vapid01(); v.generate_keys()
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
priv = v.private_key.private_numbers().private_value.to_bytes(32, "big")
pub = v.public_key.public_bytes(
    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
)
print("VAPID_PUBLIC_KEY=", b64u(pub))
print("VAPID_PRIVATE_KEY=", b64u(priv))
```

The public key starts with `B` (0x04 uncompressed-point prefix). `VAPID_SUBJECT` is a `mailto:` or `https:` contact.
