# Intake bot (приём и оплата)

> Service `intake-bot` (`backend/scripts/intake_bot.py`), same image as backend. Long-polling
> worker, not a web part. Introduced by ARG-92 — see also [TELEGRAM_BOT.md](TELEGRAM_BOT.md)
> (the *other* bot: access/support, a separate service on a separate token).

Replaces the manual "person messages a manager, pays, gets added by hand" path with a
self-service Telegram funnel: anketa → admin accepts → tariff → payment receipt → admin
confirms → platform account created. Grew out of an early PHP prototype
(cron long-poll, no tariff step, no real account creation), since removed; the texts live
in `backend/scripts/intake_bot.py` (`TEXT_*`).

## Funnel (`intake_applications.status`)

```
awaiting_about → submitted → choosing_plan → awaiting_offer → awaiting_receipt →
  payment_review → confirmed
                     ↑                ↓                ↓
                     └──── expired ←──┴────────────────┘   (booking burned, ARG-108)
```

1. **`/start`** → bot asks the applicant to describe themselves in one message
   (`ask_about`, also the opening line of `start` — same string, see «Placeholder texts»).
2. Reply → `status=submitted`; the anketa is forwarded to the admin DM with two buttons:
   **«Принять»** and **«Принять с комментарием»** (ARG-124).
3. Admin taps **«Принять»** → the anketa message is
   edited in place (`editMessageText`): buttons removed, «— ✅ Принята» appended to the
   header, no separate confirmation message — before this, the tap fired two *extra*
   chat messages (a confirmation + a `📋` log echo), which made it easy to reply to the
   wrong bubble later (see the admin-chat bug above).
   `status=choosing_plan` and the 24h booking clock starts (`payment_deadline_at`, see
   «Payment window» below). In the **same** handler, `IntakeApplication.price_snapshot`
   is filled with the price of every active plan — from this instant, this one
   application never reads `plans.price` live again (see «Payment window»); an admin
   price edit still applies immediately, but only to applicants who haven't reached
   «Принять» yet. Both paths share `_accept_application`, but the comment path defers this step.
   - **«Принять»**: the tariff screen is sent to the applicant right away, same as
     before.
   - **«Принять с комментарием»**: acceptance (including the price snapshot and
     payment deadline described above) is deferred until the comment arrives.
     The bot asks for text and/or a photo; the admin sends the next ordinary message
     without Telegram reply. Redis stores the selected application and card ID under
     `intakebot:accept_pending:{chat_id}:{admin_id}` until delivery or replacement.
     Selecting another application restores the previous card's acceptance buttons
     and reports «Вы ещё не ответили … Переключились на …». The previous application
     stays submitted (or expired); no acceptance or payment window starts for it.
     Incoming applications do not change the selection, and other admins cannot
     consume it. Commands do not count as comments. There is no cancel button.
     The applicant receives the same accepted message with the comment (photo caption
     when attached), followed by tariffs. The admin receives only «✅ Отвечено».
     Legacy replies to invitations created before deployment remain supported.
   Bot shows tariffs as buttons, read
   from the `plans` table **at request time** for which tariffs to list (not hardcoded —
   still no bot redeploy needed), priced from the snapshot. **One button per tariff**
   («Вода — 12 000 ₽») opening a
   description screen: title, price, `plans.description`, and a single row of
   **«⬅️ Назад»** / **«✅ Перейти к оплате»**. List ⇄ description ⇄ back all happen in
   **one message** via `editMessageText` — the chat never fills with stale copies of the
   menu (ARG-94). If that message is gone (user deleted it), the bot silently falls back to
   sending a new one. A tap on a screen that is stale relative to `app.status` changes
   nothing and answers with an alert («Этот шаг уже пройден»).
4. Pick a tariff → `status=awaiting_offer` (ARG-43): bot sends **«📄 Читать оферту»**
   (a Telegram `web_app` button opening `{PLATFORM_URL}/oferta` — the one unauthenticated
   route in the SPA, see [FRONTEND.md](FRONTEND.md)) and **«✅ Согласен, к оплате»**
   (`callback_data=of:<app_id>`). Payment details are **not** sent yet.
5. Tap **«✅ Согласен, к оплате»** → `intake_applications.offer_accepted_at` = now,
   `offer_version` = the bot's `OFFER_VERSION` constant (bump it whenever the offer text
   changes — the offer itself lives in git, `frontend/src/features/oferta/content/oferta.md`,
   not in the DB), `status=awaiting_receipt`; **now**
   the bot sends payment details (the
   `accepted` text with `{price}` substituted for the chosen tariff's price **from
   `price_snapshot`**, not live `plans.price`) and asks for a
   receipt. Below the text, `_payment_keyboard()` attaches two buttons: **«💬 Связаться по
   техническим вопросам»** (reuses `CB_ASK_QUESTION`/`_handle_ask_question` — this is the
   one screen where that legacy inline button still renders, since this is the step where
   questions are most common) and **«💳 Оплатить зарубежной картой»** (`TRIBUTE_PAYMENT_URL`,
   opens the Tribute mini-app for applicants without a RU bank account — one fixed link for
   every tariff, Tribute handles the actual amount on its own side, not something this bot
   passes through).
6. Receipt (photo or PDF document) → `status=payment_review`; forwarded to the admin DM
   with a **«Подтвердить оплату»** button. The caption includes the tariff name and its
   **snapshotted** price, so the admin checks the receipt against what this applicant was
   actually promised, not against whatever `plans.price` happens to be at review time.
7. Admin taps **«Подтвердить оплату»** → bot creates the platform account **on this
   environment** (see `PLATFORM_URL` — on staging, the staging domain). The receipt
   message's caption is edited in place (`editMessageCaption`, button removed, «— ✅
   Подтверждено, логин ...» appended) instead of a separate confirmation message, same
   reasoning as the anketa-accept edit above. (Manual confirmation with no receipt at all —
   admin saw the payment land some other way — goes through `/confirm @username` instead,
   see below, which shares this same account-creation path.) Login = the
   applicant's Telegram `@username`, one-time password (`must_change_password=true`),
   `intake_id` = the **application's** intake (`app.intake_id`, ARG-189; legacy rows without
   one fall back to the current active intake — [DATA_MODEL.md](DATA_MODEL.md) `intakes`),
   `plan_id` = the chosen tariff. Right after the account is created, the bot assigns the
   new user every `type='individual'` task tagged with this same `intake_id` (welcome
   tasks of the second intake, provisioned with an empty recipient list). Since the third
   intake (ARG-174) `scripts/provision_second_intake.py` creates the welcome tasks as
   `type='common'` scoped by `intake_id` instead — the bot's query doesn't match them, they
   are visible to the whole intake without an assignment (see [TASKS.md](TASKS.md)). Sends
   login/password + `PLATFORM_URL` to the applicant. `status=confirmed`,
   `intake_applications.user_id` set.
   - If the applicant has no (or a hidden) Telegram `@username`, the login is
     `argo_user_<users.id>` instead: the row is inserted with a placeholder
     `argo_user_pending_<tg_id>` and renamed in the same transaction once the id is known.
     The login is sent to the applicant like any other. Such an account is not reachable
     via `/confirm @username` or `/reset @username` (no handle to match) — use the button.
8. Any step between «Принять» and the receipt can end in **`expired`** — the booking
   window ran out. See «Payment window» below.
9. In-between statuses show `wait_decision` / `wait_payment_check` / the offer prompt again
   (idle waiting on the *other* party, or on the applicant tapping «Согласен») if the
   applicant sends something out of turn.

After `confirmed`, the chat becomes **service mode**: **«Сменить пароль»** (re-issue a
fresh one-time password, same helper as `scripts/telegram_bot.py`'s password reset) as an
inline button, plus a «Задать вопрос» button and the `/question` command (forward to admin DM + deliver the reply back — same
mechanism as the access bot's support channel), same as at every other step.

**Service mode without an application (ARG-167).** People who reached the platform outside
the funnel (admins, the first July intake) have no `intake_applications` row, so the bot
could not recognise them. Their Telegram id is bound by hand to `users.tg_id`
(`python -m scripts.bind_tg_id file.csv`: dry-run by default, `--apply` writes; it refuses
an unknown login, an account that already has a *different* `tg_id`, and a `tg_id` already
owned by another account in `users` or via `intake_applications.user_id`). Lookup is by
**id only** — never by username (a Telegram handle can be changed or released). For a bound
`tg_id`, `/start` and any message go straight to service mode («Чем помочь, аргонавт?» +
«Сменить пароль» / «Задать вопрос») and **no application row is created**; `_service_user` resolves the account for
«Сменить пароль»: `users.tg_id` first, then a `confirmed` application's `user_id`. An id
with neither is an ordinary stranger → the funnel, exactly as before. One-off invitation
for the bound people: `python -m scripts.intake_bot --announce` (sends «теперь здесь можно
сбросить пароль» + the service keyboard, prints who was blocked/undelivered); deliberately
NOT run at bot startup — every restart would spam. The login screen's «Забыли пароль?» link
(`GET /api/auth/recovery-link` → `https://t.me/<TELEGRAM_INTAKE_BOT_USERNAME>?start=forgot_password`, hidden when
unset) opens this bot and Telegram auto-sends `/start forgot_password` — the bot treats any
`/start …` as a plain `/start` (no payload-specific branch), so bound/confirmed users land in
service mode at once and strangers enter the funnel.

## Returning participants (ARG-176)

Someone who already took an expedition has a platform account and a bound Telegram id, so the
bot used to leave them in service mode forever (and `create_user` would fail on their taken
login). Special conditions for them:

- **Who is "returning"** (`_returning_user`): the account found by `tg_id` only (`users.tg_id`,
  else any application with `user_id`) is a `participant` whose `intake_id` is not the current
  (newest) intake. Never matched by username.
- **Entry:** the service menu of such a person gets a top button **«🌊 Записаться в новую
  экспедицию»** (`svc_en`). It creates an application for the current intake **without anketa
  and without the admin's «Принять»**: straight to `choosing_plan`, 24h window started,
  `user_id` already set to the existing account. The admin only gets an informational card
  («Вернувшийся записался: @tag (логин …)»), no buttons. Pressing again resumes the existing application;
  a burned one (`expired`) is reopened in the same row. An expired returning application
  sends `/start` back to the service menu, not to the anketa.
- **Price:** `price_snapshot` is built by `_returning_prices` — **⅔ of each active plan,
  rounded to hundreds** (10 000 → 6 700), except the plan(s) with the highest price
  (`max(price)`, not by name), which keep the full price. The rest of the funnel reads
  the snapshot, so it needs no changes.
- **Payment confirmation:** `_create_platform_user` sees `app.user_id` and does **not** create
  an account: it moves the existing one (`users.intake_id` → current, `users.plan_id` → chosen
  tariff) and assigns the new intake's welcome tasks. No new password; the bot says so. Side
  effect to remember: moving `intake_id` hides the previous intake's channels/KB and restarts
  the Dynamics window ([DATA_MODEL.md](DATA_MODEL.md) «Content isolation»).
- **Applications are per intake:** `(tg_id, intake_id)` is unique, the old application with its
  payment history stays. `_find_application` returns the newest one. `/reset` deletes the user
  only if no other application points at it.

## Channel discount (−1000 ₽)

Applicants who sit in the closed Telegram channel and have **never taken an expedition** get
−1000 ₽ on every tariff except the most expensive one (`max(price)` over active plans, not by
name — same rule as `_returning_prices`; all plans sharing the top price stay full).

- **Switch:** env `INTAKE_DISCOUNT_CHANNEL_ID` (`-100…`, the bot must be an **admin** of the
  channel — otherwise `getChatMember` is refused). Unset = mechanic off. The id is in `.env`,
  not in the repo (public repo).
- **When:** once, inside `_accept_application` (both «Принять» buttons, also a re-accept of an
  `expired` application). `_is_channel_member` calls `getChatMember(channel, tg_id)`; `member`,
  `administrator`, `creator` and `restricted` with `is_member` count. `left`, `kicked`, any
  Telegram error or network failure = no discount (the funnel never fails on it). By id only.
- **"Never took an expedition":** no account by `_service_user` (`users.tg_id` or an application
  with `user_id`) and the application has no `user_id`. Returning participants never go through
  this path — they have their own ⅔ conditions (above); the two discounts don't stack.
- **Where it shows:** `_channel_discount_prices` becomes `price_snapshot`, so the rest of the
  funnel (tariff buttons, receipt caption, payment text) needs no changes. The admin's anketa
  card gets «🎁 скидка 1000 ₽ (в канале)» next to «Принята»; the applicant gets no extra
  message — the lower prices are just there on the tariff screen. Nothing new is stored in the DB — the snapshot is the record.

## Intake switch and applicant kind (ARG-189)

Applications are archived per intake; when a new intake appears nobody is migrated or
mass-messaged — the reset is **lazy**, triggered by the person writing to the bot
(`_rollover_stale_application`, called in `/start` and in the message handler):

- An application still **in the funnel** (not `confirmed`, not a returning user's burned one)
  whose `intake_id` is not the current (newest) intake — legacy `NULL` counts as old — is a
  leftover of the previous intake. The bot creates a **new** application for the current intake
  (`awaiting_about`, `applicant_kind='retry'`) and sends the opening `/start` text: the person
  starts from scratch. The old row stays untouched in the previous intake's archive.
- **Whoever already has an account goes to service mode instead** (`ROLL_SERVICE`): an account
  bound by `users.tg_id` (admins, first intake) or any application with `user_id`
  (`_service_user`). They never enter the newcomer funnel; a returning participant enrols with
  the «Записаться в новую экспедицию» button. If the leftover itself has a `user_id` its booking
  is burned (`expired`); a bound person's leftover without `user_id` is left untouched.
- `confirmed` applications are never reset (already service mode).
- **`applicant_kind`** is written once at creation: `new` — the chat had no application at all;
  `retry` — restarted by the rule above (applied to a previous intake, was not enrolled);
  `returning` — enrolment through the ARG-176 button. `NULL` for applications created before
  ARG-189 (never backfilled).
- No broadcast announces the new intake — people find out when they message the bot.
- **Prod one-off (not a migration — no data in the repo):** before the new intake is created,
  attach legacy applications to the previous intake:
  `UPDATE intake_applications SET intake_id = <id of the second intake> WHERE intake_id IS NULL;`
  Without it, `NULL` applications would be treated as leftovers of an intake that is still current.

**«Задать вопрос» is available at every funnel step**, not just in service mode — as the
**`/question` command** and the bot's menu button (`setMyCommands` + `setChatMenuButton`,
both set by the service at startup, not by hand in BotFather). It is deliberately *not* an
inline button on funnel steps any more (ARG-94): a per-message "💬 Задать вопрос" row
competed with the buttons that actually belong to the current step. **Service mode is the
exception:** its keyboard always carries both «🔑 Сменить пароль» and «💬 Задать вопрос»
(nothing competes there), and every service-mode entry — `/start`, any message, the
announce — shows the same neutral «Чем помочь, аргонавт?» (both intakes are over, so the old
«Ты уже на борту Экспедиции… пришлём детали старта» text is gone). The command sets an ephemeral Redis flag
(`intakebot:await_q:{tg_id}`, distinct prefix from the access bot's `bot:await_q:*` —
separate service, separate Redis namespace) and takes priority over whatever the funnel
step would otherwise do with the applicant's next message. The old `svc_q` callback is
still handled so buttons in already-sent chats keep working.

The question forwarded to the admin chat includes the applicant's **currently chosen
tariff** in parens next to their tag (or «тариф ещё не выбран» before `choosing_plan`) —
useful context when several applicants are mid-funnel at once. `intakebot:qmap:{message_id}`
(Redis, 7-day TTL) stores this forwarded message's `{chat_id, text}` as JSON, not just a bare
chat id — when the admin replies, the bot edits *that same message* in place to append
«✅ Отвечено» instead of posting a separate confirmation, same edit-in-place pattern as the
funnel buttons above. Reads of the old bare-`chat_id` format (questions forwarded before
this changed) still deliver correctly, just without the in-place mark — no stored text to
edit into.

## Payment window (ARG-108)

A booking is held for **24 hours after the admin accepts the application** («Принять»),
not from the moment the payment details are revealed: the seat must not sit occupied while
someone takes a week to pick a tariff.

- `payment_deadline_at` is set in `_handle_accept` together with `status=choosing_plan`
  (and re-set on re-accepting an `expired` row). The window comes from
  `INTAKE_PAYMENT_WINDOW_HOURS` (default **24**, hardcoded — prod compose is untouchable;
  staging passes it through so a run can be forced to burn in minutes:
  `INTAKE_PAYMENT_WINDOW_HOURS=0.05`).
- **The price guarantee is the same handler, not just the deadline text.** Until this was
  added, every funnel screen re-read `plans.price` live, so an admin price edit mid-window
  silently changed what the applicant saw next — the deadline protected the *time*, not the
  *price* the texts promised. `_handle_accept` now also snapshots every active plan's price
  into `price_snapshot` (`{plan_id: price}`), and `_plan_price(app, plan)` — used by the
  tariff list, the tariff-detail screen, the offer-acceptance payment text, the admin's
  receipt-review caption, and the question-forward tariff label — reads from there first,
  falling back to live `plans.price` only for applications accepted before this field
  existed (`price_snapshot is None`). Re-accepting from `expired` re-snapshots from scratch;
  `_resubmit_after_expiry` clears the stale one on `/start` in the meantime.
- The clock runs in `choosing_plan` / `awaiting_offer` / `awaiting_receipt`
  (`STATUSES_ON_PAYMENT_CLOCK`) and **freezes on `payment_review`**: the receipt is in, the
  ball is the admin's, and an applicant who paid at 23:59 must not burn because nobody was
  awake.
- **No reminders before the deadline** — deliberate. Instead the deadline is spelled out on
  two screens, worded differently depending on whether a tariff is chosen yet
  (`_with_deadline`, `TEXT_DEADLINE_NOTE_PLAN` on the tariff list vs
  `TEXT_DEADLINE_NOTE_PAYMENT` on the payment-details screen — «до 21:40 27 августа», МСК).
- Expiry is a **background sweep** (`_expire_sweep_loop`, every 60s, started by `main()`
  alongside the long-poll loop): an applicant who simply goes quiet never gives the bot a
  single update to react to. `_expire_overdue` marks the rows and commits **before**
  sending anything, so a failed commit cannot leave someone told their booking is gone
  while it is not.
- The same check also runs **synchronously** in every participant-facing handler
  (`_expired_guard` on the tariff/offer buttons, one check in `_handle_message` covering a
  late receipt). Without it, buttons stay live for up to a minute past the deadline.
- On expiry: `status=expired`, `expired_at` set, the applicant is told the price is no
  longer guaranteed (`TEXT_EXPIRED`). **The admin is deliberately not notified at this
  point** — most applicants who let the window lapse never come back, and pinging the admin
  for every one of them is just noise. The admin only hears about it if the applicant
  themselves comes back (see "Coming back" below).
- A tap on any stale funnel button of an expired application answers «Время на оплату
  истекло», not the usual «Этот шаг уже пройден».
- **Coming back**: `/start` on an `expired` application returns it to `submitted` with the
  original anketa (`_resubmit_after_expiry`) — the row is reused, `tg_id` stays unique — and
  the admin gets a «🔁 Повторная заявка» card. There is no self-service path straight back
  to the tariff list: a second chance goes through a human.
- `/confirm @username` still works on an expired application (the money arrived by another
  route) — `expired_at` just stays as a historical marker.

## Data model

`plans` (admin CRUD), `intake_applications` (funnel state; read-only admin API since
ARG-107, see below — mutating it is still bot-only), `users.plan_id` — see
[DATA_MODEL.md](DATA_MODEL.md). Booking columns: `payment_deadline_at`, `expired_at`,
`price_snapshot`.

`intake_applications.tg_id` is **unique**: one Telegram account = one application, ever.
`intake_applications.user_id → users.id` has **no `ON DELETE`**, so the account created at
`confirmed` cannot be deleted while its application still points at it. Whenever both go
away, the order is fixed: **application first, then the user** (see `/reset` below, and
`delete_user` in `app.api.admin`).

## Resetting a run (`/reset`, staging only)

Because `tg_id` is unique and the login is the applicant's `@username`, a Telegram account
can walk the funnel exactly once — the next `/start` resumes the stuck status, and even a
manual `DELETE` of the application leaves the login taken. `/reset` (ARG-95) removes both
so the same account can run the funnel again from scratch:

- Accepted **only** from the admin DM (`TELEGRAM_INTAKE_BOT_ADMIN_CHAT_ID`). `/reset`
  resets the admin's own application, `/reset @username` the named applicant's. Sent from
  anywhere else it does nothing and answers nothing.
- Gated by `INTAKE_BOT_ALLOW_RESET` (`1`/`true`/`yes`/`on`), set **only** in
  `docker/docker-compose.staging.yml`. Off by default and on prod: the command replies
  that reset is unavailable on this environment and touches no data.
- What it removes: the `intake_applications` row, then — if it had a `user_id` — the
  platform user via the admin `delete_user` (rooms, messages, media, task assignments are already handled
  there; a user owning shared content still blocks deletion and the admin is told why),
  then the applicant's ephemeral Redis keys (`intakebot:await_q:*`, `intakebot:pwd:*`).
  An application with no `user_id` (run never reached `confirmed`) is not an error.
- The admin gets back what was deleted: the application's status and the platform login,
  or an explicit "nothing to reset" when there is no such application.
- Deliberately **not** in `setMyCommands` — it is a service command, not a funnel step.
- Scope: one applicant at a time. No bulk "wipe the stand", no web/admin UI.

## Manual payment confirmation (`/confirm @username`)

Admin-only command (any environment, unlike `/reset`) for when the admin sees the payment
land some other way than a forwardable receipt (bank statement, Tribute payment from abroad
without a screenshot the applicant thinks to send) — the normal path (applicant sends a
receipt → «✅ Подтвердить оплату» button on it) never fires, and the funnel would otherwise
be stuck.

- Accepted only from `ADMIN_CHAT_ID`; requires a target — `/confirm @username`, no
  chat-implicit form (unlike `/reset`).
- Valid on any status once a tariff is chosen (`plan_id` set) and the application isn't
  already `confirmed` — typically `awaiting_offer`/`awaiting_receipt`/`payment_review`.
  No tariff chosen yet → refused with an explicit reply, nothing changed.
- Shares the same account-creation path as the `pay:` callback (`_finalize_payment`): same
  `_create_platform_user` call, same credentials message to the applicant, same welcome-task
  assignment. The admin-chat confirmation is worded differently — «...подтверждена
  **вручную (без чека)**...» — so the log/history makes clear the receipt was never
  eyeballed.
- Registered in `ADMIN_COMMANDS` (visible in the admin chat's own menu), unlike `/reset`.

## Web funnel dashboard (admin, ARG-107)

`GET /api/admin/applications` (`app/api/applications.py`, `require_admin`) is a **read-only**
CRM view of `intake_applications` for the `/admin/funnel` page — a kanban board, one column
per status, so the admin can see who is stuck without paging through the bot's DM. There is
no write path here: moving an application through the funnel is still only done from
Telegram (`✅ Принять`, `✅ Подтвердить оплату`, …), same as before this task.

Response shape: `{total, by_status: {<status>: count, ...all 8 keys always}, items: [...]}`
— all 8 including `expired` (ARG-108). Each item adds two backend-computed fields the
frontend must not try to derive itself: `stage_since` (timestamp the application entered
its *current* status) and `days_in_stage`.

Since ARG-189 the endpoint takes an optional **`?intake_id=`**: `items`, `total`, `by_status`
and `by_kind` are all scoped to that intake (no parameter = every intake). `by_kind` is
`{new, retry, returning}` (all three keys always; applications with `applicant_kind IS NULL`
are not counted). Each item also carries `intake_id` and `applicant_kind`. The page selects the
newest intake (first of `GET /api/admin/intakes`) by default; older intakes are the archive,
«Все потоки» drops the filter.

Five nullable timestamp columns back `stage_since`, set by the bot right next to the
`status` assignment that causes them (`submitted_at`, `accepted_at`, `plan_chosen_at`,
`receipt_at`, `confirmed_at`). `awaiting_receipt` reuses the pre-existing
`offer_accepted_at` (ARG-43) instead of a new column — offer consent and entering that
status happen in the same handler; `expired` reuses ARG-108's `expired_at`. Historical
rows from before ARG-107 may have earlier timestamps as `NULL` (backfill only recovered
`confirmed_at`, exactly, and `submitted_at`, approximately — see the migration) — the API
and the UI both render that as "—", not as an error.

The receipt itself is never proxied to the browser (no `getFile` call): the API only
exposes `has_receipt`/`receipt_kind`. Checking the actual photo/PDF still means opening the
admin's Telegram DM.

## Bot status (`/info`)

Read-only admin command: which intake the bot will attach new users to, which plans it is
currently offering applicants, the payment card baked into `TEXT_ACCEPTED`, and the
payment window with the bookings currently ticking (up to 10, soonest deadline first).

- Accepted only from the admin DM, same as `/reset`; from anywhere else it does nothing.
- Reports the active intake (`intakes` row with the latest `starts_on` — same query the
  funnel itself uses when it creates a user) or a warning that there is none, the active
  (`is_active`) plans with their prices, or a warning that there are none, and the payment
  details string (`PAYMENT_DETAILS`) shared with `TEXT_ACCEPTED`.
- Registered via `setMyCommands` scoped to the admin chat only
  (`BotCommandScopeChat`/`ADMIN_COMMANDS`) — shows up as a tappable command in the admin's
  own chat menu without ever reaching `BOT_COMMANDS` (the global, participant-facing list).

## Placeholder texts

`bot_texts.md` keys (`start`, `ask_about`, `submitted`, `accepted`, `need_receipt`,
`receipt_got`, `confirmed`, `wait_decision`, `wait_payment_check`, `already_done`,
`need_start`) are used verbatim. Everything *not* in that file — tariff descriptions, the
service-mode menu, "ask a question"/"change password" prompts, admin-chat cards — is a
temporary placeholder; final copy is a separate follow-up.

## Transport & deployment

- Same transport as the access bot: HTTP Bot API + long-polling `getUpdates` over
  `TELEGRAM_PROXY` (RU hosting blocks Telegram IPs directly) — see ADR-029.
- **Own Telegram token** (`TELEGRAM_INTAKE_BOT_TOKEN`, distinct from `TELEGRAM_BOT_TOKEN`)
  → own `getUpdates` poller → does **not** conflict with the prod access bot. This is why,
  unlike the access bot, `intake-bot` **does run on staging**
  (`docker/docker-compose.staging.yml`) — the "no bot on staging" rule in
  [DEPLOY.md](DEPLOY.md) exists specifically to avoid a second poller on the *same* token.
- Admin chat (`TELEGRAM_INTAKE_BOT_ADMIN_CHAT_ID`) can be either the task author's personal
  DM or a group/supergroup — both are supported the same way, matched purely by `chat_id`
  (staging currently uses a personal DM, prod a supergroup with several admins). Obtained
  the standard way for a DM (message the bot `/start` from that account first, read the
  chat id from `docker logs`) or by adding the bot to the group and reading its chat id the
  same way. **Historical bug (found live, ARG — no admin reply ever got through in the prod
  group):** the update dispatcher only forwarded messages to the funnel handler when
  `chat.type == "private"`, so replies/`/reset`/`/info` typed into a group admin chat never
  even reached the code — no error anywhere, just silence. Fixed by `_should_handle_message`
  (dispatch also when `chat_id == ADMIN_CHAT_ID`, regardless of chat type).
- Env: `TELEGRAM_INTAKE_BOT_TOKEN`, `TELEGRAM_INTAKE_BOT_ADMIN_CHAT_ID`,
  `TELEGRAM_INTAKE_BOT_USERNAME` (read by the **backend**, not the bot: login-screen link),
  `TELEGRAM_INTAKE_BOT_LOG_CHAT_ID` (optional — redirects `_log_action`'s "📋" echoes, e.g.
  password changes, to a different chat than `ADMIN_CHAT_ID`; falls back to `ADMIN_CHAT_ID`
  when unset, same as before this existed), `INTAKE_BOT_ALLOW_RESET` (staging only, see
  `/reset`), `INTAKE_PAYMENT_WINDOW_HOURS` (default 24, see «Payment window»),
  `TELEGRAM_PROXY` (shared with the access bot), `PLATFORM_URL` (shared — on
  staging this should point at `https://staging.argonautica-systems.ru`).
- Not part of blue-green, no `:8000` healthcheck (long-poller, not an HTTP server) — same
  pattern as `bot` and `transcode-worker`.

## Boundaries (ARG-92)

- No real payment provider — payment is still eyeballed from the receipt by the admin.
  Provider integration is a separate, later task (ARG-63/ARG-32).
- Staging-only account creation; the bot never provisions on prod.

## Offer consent (ARG-43)

- The offer text lives in git, not the DB — `frontend/src/features/oferta/content/oferta.md`,
  rendered by `OfertaScreen` at the SPA's one public route, `/oferta` (added in `App.tsx`
  ahead of `AuthGuard`; no API calls, no auth). It ships as-is; wording/legal review is a
  content decision, not an engineering one.
- The applicant reads it inside Telegram as a `web_app` inline button — no external link,
  no PDF.
- Consent is recorded on `intake_applications` (`offer_accepted_at`, `offer_version`)
  **before** the funnel reveals payment details — see step 4–5 above. There is no path from
  `choosing_plan` to `awaiting_receipt` that skips `awaiting_offer`.


### Confirmed applications during the commerce migration (ARG-239)

After expedition tariffs and the corresponding `identity.users` rows have been copied,
run `python -m scripts.backfill_confirmed_applications` in the controlled migration
environment. The script keeps application IDs, consent, receipt references and timestamps.
It looks up the chosen tariff and all price snapshot keys using the application's original
expedition. Snapshot values, including discounts, are copied as stored. Legacy applications
without a snapshot retain that state.

The script reports missing expedition, account or tariff links, and snapshots whose keys
cannot be mapped. Those applications remain in `public.intake_applications` for reconciliation.
Repeating the script keeps confirmed rows already copied. The running legacy bot continues
to read and write the public tables until the coordinated switch.

## Enrollment into a second expedition (ARG-240)

`EXPEDITION_ENROLLMENT_ENABLED` enables the shared enrollment path for the intake
bot and the **Users → Enroll in expedition** admin form. Staging enables it in both
services. Production defaults to the legacy path until the coordinated cutover.

Enrollment adds one membership and participant profile for the selected expedition.
It preserves the existing login, password and previous expedition profiles. A repeat
with the same tariff returns the same participation. An already assigned tariff
cannot be replaced through enrollment. The form clears the tariff when the selected
expedition changes, and the server checks the operator's current session revision,
rights in the destination and the selected tariff's scope.

The bot uses the confirmed application's expedition and resolves the legacy tariff
ID through the ARG-239 mapping. Confirmation keeps the original payment terms and
can honor a tariff retired since selection. A missing mapping prevents confirmation.
Existing accounts are matched by the application's account ID or verified Telegram
ID. The new path provisions the membership and participant in the confirmation
transaction. Diary rooms and welcome assignments are deferred until their domains
support provisioning per participation. The staging `/reset` command rejects
applications already linked to an account while this path is enabled.
