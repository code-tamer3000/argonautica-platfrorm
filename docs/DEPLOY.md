# Deploy (reference — what NOT to touch)

> Source: docs/archive/{DEPLOY.md, PLATFORM_SPEC.md §5/§7, DECISIONS.md, OPERATIONS.md}, restructured 2026-07-06.
> Agents rarely change deploy. This is the minimum to avoid breaking it. Full runbooks are in docs/archive/{DEPLOY.md, OPERATIONS.md}.

## Do NOT touch (from an agent task)

- `docker/docker-compose.prod.yml`, `docker/docker-compose.staging.yml`
- `docker/deploy.sh`, `docker/deploy-staging.sh`, `docker/backup.sh`
- `docker/nginx/**`, `docker/nginx-staging/**`, and any `certs/`
- `.env` and `.env.*` (secrets — never commit; templates are tracked in `env/`: `env.example`, `env.staging.example`, `env.test`)
- `.github/workflows/*` unless the task is explicitly about CI/CD

## Topology

- Only **nginx** is exposed (80/443). Postgres/Redis/MinIO live in the docker network with no host ports. Everything in Docker Compose.
- **Blue-green** (zero-downtime): two backend copies (`blue`/`green`) share one Postgres/Redis/MinIO. nginx flips traffic. Stateful services are never duplicated.
- The legacy Compose service `nginx` still describes the old public entry point during migration. The independent rollout only reloads `platform-app-proxy`. Docker DNS resolution follows the selected backend service. The route and frontend release change together through a file in a mounted runtime directory.

## Moving production to the independent gateway

Keep the existing public gateway and its workflow live during rehearsal. Prepare the versioned internal proxy outside the application sync root. On production its directory is `/opt/platform-proxy`, with the standalone Compose file and its `nginx-platform/templates` directory. Its local `.env` sets `PLATFORM_PROXY_DOMAIN=platform.argonautica-systems.ru` and `PLATFORM_PROXY_NETWORK=docker_default`. This is a separate project from `platform-proxy-preview`.

1. Check the backend currently receiving traffic. With the new code available separately on the host, run `bash docker/deploy.sh --bootstrap green` if green is active, or pass `blue` if blue is active. It copies the current frontend from the running container and creates the route, without deploying the app. Start the standalone `platform-production-proxy` project. Route the platform domain to `platform-app-proxy:80` through the private rehearsal gateway before switching the public gateway.
2. Run `bash docker/tests/test-platform-deploy.sh` for the local Docker rehearsal with stub services. Then, on an isolated stack using the actual application images, verify the first release and a second release in the other color. Check API release headers, exact frontend HTML, older hashed assets, login, WebSocket and media. Exercise a failed readiness check and a version mismatch after reload. A failed release must leave the previous API and frontend reachable. The regular staging stack can keep its single backend.
3. Before moving public TCP 80/443 and UDP 443, pause the existing production rollout and certificate jobs that recreate the old gateway. Rehearse traffic transfer and rollback with both gateways available. After the move, check every domain and ACME. Check that the **public** platform `/api/health` returns the status marker `X-Platform-Route: bootstrap` from the new internal proxy. Once its public route is confirmed, create `/opt/platform-proxy/production-ready` and enable the new workflow. It refuses to sync application code until it verifies the current route through the public gateway.
4. Run the first application release under observation. Check the new API identity and frontend, and monitor the other domains. The production workflow uploads into a temporary directory, then serializes sync and rollout under the same server lock. Rolling back application code and returning the public listeners to the old gateway are separate operations.

The current and previous API releases share Postgres. The deploy script keeps the previous backend and the previous route (`runtime/previous.conf`) for rollback. A failed verification restores that route before releasing the lock. A worker restart failure after successful application verification leaves the verified application release active. Frontend releases and hashed assets live under `/opt/platform-proxy/frontend`. Retain the assets needed by open tabs and releases available for rollback. The rollout leaves them in place.

## The one rule that constrains schema work

**Migrations are expand/contract only.** Blue and green share one Postgres, so old and new code must both work against the schema during a switch. Never rename/drop a column in the same release that stops writing it: add + ship code first, drop in a later release. (Column renames = add new + copy + later drop.) This is why every migration in this repo is additive.

## Environments

| Branch | Environment | Server | Trigger |
|---|---|---|---|
| `main` | Production | `45.151.102.255` (`platform.argonautica-systems.ru`) | merge → GitHub Actions (`deploy-prod.yml`) → upload + locked `docker/deploy.sh` |
| `mobilmego/arg-194-chati-neskolko-materialov-bz-v-odnom` | Staging | same host, `/opt/platform-staging`, **`https://staging.argonautica-systems.ru`**, isolated compose project behind the prod gateway | push → `Deploy → staging` → `deploy-staging.sh` |
| PR (any) | — | — | CI: ruff + mypy + pytest (`ci.yml`) |

- Staging is isolated (separate compose project, own network/volumes/`.env`/`JWT_SECRET`), no blue-green, **no `bot` service** (a second long-poller on the prod token would break the prod bot — see [TELEGRAM_BOT.md](TELEGRAM_BOT.md)). Staging *does* run `intake-bot` (ARG-92, `backend/scripts/intake_bot.py`) — a separate intake/payment funnel bot on its **own** Telegram token, so it doesn't touch the prod bot's `getUpdates` poller; the two are unrelated services.
- **Gateway, not a second port:** staging-nginx publishes nothing to the host — it's an internal HTTP (no TLS) reverse proxy in front of the stand's own backend/frontend/MinIO. The **prod** nginx owns a `server_name ${STAGING_DOMAIN}` block on the standard `:443` and proxies into it. The two compose projects reach each other over an `external: true` docker network named `gateway`, created once by hand (`docker network create gateway`) and declared in both `docker-compose.prod.yml` and `docker-compose.staging.yml`. `proxy_pass` on the prod side uses a `resolver 127.0.0.11` + `set $staging_upstream ...` so prod nginx doesn't fail to (re)start if the staging container happens to be down.
- **Domain & TLS:** staging answers only on `staging.argonautica-systems.ru` (access by raw IP is closed by the prod catch-all `default_server`). A-record → `45.151.102.255` (same host as prod, same port `:443` — one gateway serves both, routed by SNI/Host, not by port). Real **Let's Encrypt** cert, issued/renewed via **webroot through prod's `:80`** (prod nginx already serves `/.well-known/acme-challenge/` from the shared `docker_certbot_webroot` volume), same as before — but the cert itself now lives with **prod**, in `docker/nginx/certs/${STAGING_DOMAIN}.{crt,key}`, since prod-nginx is the one terminating TLS for the staging domain. The **host** certbot (v0.40) is broken, so issuance/renewal run in the `certbot/certbot` **container**. Renewal + delivery: `docker/nginx/renew-staging-cert.sh` (installed on the server as `/opt/platform/renew-staging-cert.sh`, cron twice-daily) renews, copies the cert into `docker/nginx/certs/`, and **recreates prod nginx** (not staging nginx).
- **`MINIO_PUBLIC_ENDPOINT` no longer carries a port** (`https://staging.argonautica-systems.ru`). Now that staging sits behind the standard `:443`, the signed Host matches what staging-nginx forwards with plain `Host $host` — the old `Host $http_host` port-preservation hack (needed only for the nonstandard `:8443`) is gone.
- Known staging gotcha: after `up -d` recreates containers they get new IPs; nginx caches upstream IPs → 502 until nginx is recreated. `deploy-staging.sh` runs `up -d --force-recreate nginx` for exactly this — and `--force-recreate` (not `restart`) is also required so envsubst re-renders the template after a config change. This is now separate from — and does not replace — recreating **prod** nginx if the staging-facing block in its own template changed.

## Заглушка `agraba.art`

Отдельный статичный сайт на том же сервере и том же шлюзе; платформы не касается.

- **Контент:** `/root/agraba-site` на сервере (вне репо; исходник — локальная папка `~/projects/sites/agraba`, на сервер едут `index.html`, `favicon.svg` и `IMG_2837.MOV` (фон-видео, `index.html` ссылается на него относительным путём); дубль `*_standalone.html` и `*:Zone.Identifier` не нужны). Контейнер `agraba-site` (nginx:alpine) — свой compose-проект `docker/agraba-site.compose.yml`, сеть `gateway`, порты не публикует; nginx-конфиг общий с визиткой (`docker/argonautica-site/nginx.conf`: 404 на dotfiles/php). Запуск: `docker compose -p agraba-site -f docker/agraba-site.compose.yml up -d` из `/opt/platform`.
- **Шлюз:** в шаблоне прод-nginx захардкожен блок `server_name agraba.art www.agraba.art` (паттерн визитки: ленивый резолв `agraba-site`, без HSTS). Порт 80 править не нужно: единственный :80-блок шаблона и так default и для ACME, и для редиректа на https по `$host`. Без блока домен падает в :443 catch-all (серт платформы + `return 444`).
- **TLS:** свой Let's Encrypt (`agraba.art` + `www`), каталог `/opt/platform/letsencrypt-agraba`, первичная выдача — `certbot/certbot certonly --webroot` контейнером, продление `docker/nginx/renew-agraba-cert.sh` (cron, recreate прод-nginx). Блок шаблона требует `certs/agraba.art.{crt,key}` — без них nginx не стартует; `make local-up` сам делает self-signed.
- **Обновить заглушку:** `scp index.html favicon.svg IMG_2837.MOV platform-new:/root/agraba-site/` — рестарт не нужен.
- Правка шаблона применяется только `up -d --force-recreate --no-deps nginx` (deploy.sh nginx не пересоздаёт).

## Marketing site (`argonautica-systems.ru`)

The apex domain is **not** the platform — it's the static marketing одностраничник, served by the *same* prod gateway.

- **Content + container:** the page's own files live on the server in `/root/argonautica-site` (**outside this repo** — separate site, separate release rhythm), mounted read-only into an `nginx:alpine` container `argonautica-site`. The container is declared in `docker/argonautica-site.compose.yml` as its **own compose project**, so `deploy.sh` never sees it and a blue-green deploy of the platform cannot restart or break it. Its nginx config is tracked here: `docker/argonautica-site/nginx.conf`. Bring it up (from `/opt/platform`, `SITE_ROOT` overrides the content path):

  ```bash
  docker compose -p argonautica-site -f docker/argonautica-site.compose.yml up -d
  ```
- **Static only.** The page has PHP files next to it (`send.php`, `poll.php`, `lead_ingest.php`, `config*.php`), but no PHP runtime is installed and the JS bundle calls none of them. The site's own nginx returns **404** for `*.php`, dotfiles, `*.db|sqlite|md|sh|log|ini|sql` — without that, `config*.php` (bot token) would be served as plain text.
- **Gateway block:** prod's template owns `server_name argonautica-systems.ru www.argonautica-systems.ru` with `resolver` + `set $site_upstream` lazy resolution, same pattern as staging. The domain is **hardcoded** there (unlike `${DOMAIN}`/`${STAGING_DOMAIN}`) because prod compose passes no variable for it; `make local-up` therefore self-signs a local `argonautica-systems.ru` cert so the block doesn't crash-loop the local nginx.
- **TLS:** own Let's Encrypt cert (`argonautica-systems.ru` + `www`), issued via webroot through prod's `:80`, renewed by `/root/renew-argo-cert.sh` (cron twice daily) which installs it into `docker/nginx/certs/` and **recreates prod nginx**.
- Failure mode to recognize: no apex block → apex falls into the `:443` catch-all, which answers with the **platform** cert and `return 444`. Browser shows «невозможно установить безопасное соединение» / HSTS warning, not a 404. This is what happened when a deploy re-rendered the template from the repo over a hand-added block.
- **Price sync:** the site's tariff cards read `/prices.json` (client-side `fetch`, own repo) so editing a plan's price in the platform admin reaches the site without a redeploy. The site container has no network path to the platform (only `gateway`, not `docker_default`), so `docker/argonautica-site/sync-prices.sh` runs **on the host** via cron, reads `plans` with `docker exec` into the Postgres container, and writes `prices.json` straight into `SITE_ROOT` (same volume nginx already serves) — no new port, no public API. Writes **every** tariff, not just active ones — each keyed by name to `{price, is_active}` — so the site can render a deactivated tariff as unavailable instead of the card just vanishing; the site's own code (separate repo) has to be updated to read this shape. Installed manually per environment, e.g.:
  ```bash
  * * * * * PG_CONTAINER=docker-postgres-1 SITE_ROOT=/root/argonautica-site /opt/platform/docker/argonautica-site/sync-prices.sh
  */2 * * * * PG_CONTAINER=platform-staging-postgres-1 SITE_ROOT=/root/argonautica-site-preview /opt/platform-staging/docker/argonautica-site/sync-prices.sh
  ```
  Site side keeps the last successfully fetched prices in `localStorage` as the fallback shown before the next fetch resolves (or if it fails) — so a stale hardcoded default is only ever the very first load.

## Local dev vs prod

- One codebase; only `.env` differs per environment. Names are fixed in `backend/app/core/config.py`; values are per-env. Dev compose (`docker/docker-compose.yml`) exposes ports and runs backend/frontend on the host (see CLAUDE.md commands).
- Key nuance: `MINIO_ENDPOINT` (internal, server-side calls) and `MINIO_PUBLIC_ENDPOINT` (browser-facing, used to sign presigned URLs) are **different addresses** in prod.

## Video/audio transcode worker

Server-side video (see [FILES.md](FILES.md) "Video transcode") and audio/voice-message (see "Audio transcode") transcoding share **one worker process** running the same backend image (ffmpeg is already in `backend/Dockerfile`) and the same Redis queue, dispatched by `kind`. It is a `transcode-worker` service in all three composes (dev, staging, prod), reusing the `&backend` anchor — same image/env/deps, no host ports, healthcheck disabled (not an HTTP server).

**`deploy.sh` does not touch it** (it is a singleton pulling from the Redis queue, outside blue-green), so on its own it would keep running the *old* image after every deploy. Since 16.08.2026 `deploy-prod.yml` restarts it as its own step after the script and **fails the deploy** if the container is not running afterwards (previously this was a manual step nobody could see was skipped — the class of bug that only shows up as "staging transcodes video, prod doesn't"). No `--force-recreate`: compose recreates only when the image ID actually changed, so an in-flight transcode is not cut off on a deploy that did not touch the backend image.

By hand (fresh server, rollback, or debugging):

```bash
cd /opt/platform && docker compose -f docker/docker-compose.prod.yml --env-file .env up -d --no-deps transcode-worker
```

Notes: one worker is enough (it processes one job at a time by design; scale with `--scale transcode-worker=N` only if the queue backs up). If the worker is missing entirely, uploads still succeed — videos/voice messages just queue forever and the original is served, **silently, with no error surfaced** (for voice this means WebM/Opus recordings keep failing to play on iPhone with no visible cause). If ffmpeg is missing from the image, jobs fail and videos/audio fall back to the original (never lost).

## HTTP/3 (QUIC) + host network tuning

Aimed at the slow/far last mile (mobile, Москва↔ЕС): QUIC removes head-of-line blocking and
cuts handshake round-trips, which matters most for **media** — the measured bottleneck
(see [FILES.md](FILES.md), and note it is the *uplink*, not the backend).

**Host sysctl** (applied, `/etc/sysctl.d/90-argonautica-net.conf` — a drop-in; `/etc/sysctl.conf`
is left alone):

```
net.core.default_qdisc = fq          # was fq_codel; fq pairs with BBR's pacing
net.ipv4.tcp_congestion_control = bbr # was already on, set in /etc/sysctl.conf:70
net.core.rmem_max = 16777216         # was 212992 — far too small for QUIC
net.core.wmem_max = 16777216         # QUIC's UDP path has no kernel autotuning like TCP
```

Apply with `sysctl --system`. The big UDP buffers are the part that actually matters for h3:
unlike TCP, QUIC gets no kernel receive-buffer autotuning, so the 208 KB default caps throughput.

**nginx** (`docker/nginx/templates/` only — `docker/nginx-staging/templates/` has no `:443`
block at all, it's plain HTTP behind prod): each `:443` server block gains `listen 443 quic`
next to `listen 443 ssl` (h3 is *additive* — h2/h1 keep working), plus `ssl_protocols TLSv1.2
TLSv1.3` (TLSv1.3 is mandatory for QUIC) and an `Alt-Svc` header that tells the browser to
re-connect over UDP. Two rules that will bite:

- **`reuseport` exactly once per address:port** in the whole config. Prod has four `:443`
  blocks (app, media, staging, catch-all), so it lives only in the catch-all `default_server`;
  the others declare bare `quic`.
- **`Alt-Svc` must sit where it is actually emitted.** nginx drops inherited `add_header`s in
  any location that defines its own — so the media `location /` (which sets `Cache-Control`)
  needs its own `Alt-Svc`, or that origin never advertises h3.

**Firewall:** nothing to open by hand. The host has `ufw` inactive and `iptables` `INPUT ACCEPT`
with no UDP rules; publishing the port in compose is what installs Docker's DNAT.

Only **prod** nginx publishes the UDP port (`"443:443/udp"`) — staging-nginx publishes
nothing at all (it's internal-only, proxied by prod, see "Environments" above), so it
neither terminates TLS nor advertises h3 itself; `Alt-Svc 'h3=":443"'` for the staging
domain is emitted by prod's staging-facing server block, same port as everything else.

**`deploy.sh` alone cannot apply an nginx change.** It only runs `nginx -s reload`, which:
- **cannot change published ports** — that needs the container recreated;
- **does not re-render the template** — `envsubst` runs only in the image entrypoint at
  container *start*, so a reload re-reads the previously rendered `conf.d/`, not your edit.

So after any change to `docker/nginx/templates/` or the nginx ports, recreate the container
(a couple of seconds of downtime — do it deliberately, not as part of a routine deploy):

```bash
cd /opt/platform && docker compose -f docker/docker-compose.prod.yml --env-file .env up -d --no-deps --force-recreate nginx
```

Always `nginx -t` the candidate **before** recreating — a running nginx holds its old config,
so a broken template on disk is harmless until restart, but a restart with one takes prod down.
Validate in a throwaway container, without touching the running nginx:

```bash
# upload the candidate to /tmp/h3check/templates/ first
docker run --rm --network docker_default \
  -e DOMAIN=... -e MEDIA_DOMAIN=... \
  -v /tmp/h3check/templates:/etc/nginx/templates:ro \
  -v /opt/platform/docker/nginx/active_backend.conf:/etc/nginx/active_backend.conf:ro \
  -v /opt/platform/docker/nginx/certs:/etc/nginx/certs:ro \
  --entrypoint /bin/sh nginx:1.27 -c \
  "/docker-entrypoint.d/20-envsubst-on-templates.sh >/dev/null 2>&1; nginx -t"
```

The `--network docker_default` matters: without it `nginx -t` fails on
`host not found in upstream "backend"`, which is a DNS artifact, not a config error.
On prod `DOMAIN == MEDIA_DOMAIN`, so `conflicting server name ... ignored` warnings are
expected — the separate media vhost is shadowed there (media is served path-style by the app
vhost) and exists for the split-domain setup.

Verify (system `curl` on the host has no HTTP/3 support; use an image that does):

```bash
curl -sSI --http2 https://<host>/ | grep -i alt-svc
docker run --rm ymuski/curl-http3 curl -sSI --http3-only https://<host>/   # expect: HTTP/3 200
```

## Наблюдаемость: VictoriaMetrics (ARG-82)

Бэкенд отдаёт `GET /metrics` в формате Prometheus, рендеря его прямо из тех же
Redis-агрегатов (`metrics:*`), что читает админский свод `/api/metrics/*`
(`backend/app/core/metrics.py` → `render_prometheus()`) — цифры совпадают по
построению, скрейп на любой из воркеров/цветов blue-green даёт одну и ту же картину.
`/metrics` **не публикуется наружу**: backend-контейнеры не объявляют host-портов
(наружу торчит только nginx, а в его локациях `/metrics` нет) — топология сама
закрывает доступ, отдельного правила файрвола не требуется.

Хранилище — **VictoriaMetrics single-node** (не Prometheus — компактнее, тот же
протокол scrape/PromQL).

**С 2026-08-18** (после апгрейда сервера до 4 ГБ RAM) **Grafana ставится и на сервер**,
за прод-nginx на поддомене `${METRICS_DOMAIN}` (`metrics.argonautica-systems.ru`).
Авторизация — только встроенный логин Grafana (`GF_AUTH_ANONYMOUS_ENABLED=false`,
`GF_SECURITY_ADMIN_PASSWORD` в `.env`), без basic auth перед ней: один админ, второй
слой добавлял бы только лишний логин без реального выигрыша в защите. До этого (ARG-82)
Grafana сознательно держали только локально — на 2 ГБ без свопа (~250 МБ свободно)
Prometheus/Grafana не влезали; это ограничение снято. Локальный путь через SSH-туннель
(ниже) остаётся рабочим как запасной, не обязателен.

**Фрагмент — отдельные файлы, `docker-compose.prod.yml` не редактируется по составу
сервисов** (только окружение/volume у `nginx`, см. ниже): `docker/docker-compose.observability.yml`
(сервисы `victoriametrics` + `grafana`) + `docker/victoriametrics/scrape.yml` (конфиг
скрейпа, интервал 30с, ретенция 15д).

Развёртывание на прод:

```bash
cd /opt/platform
docker compose -p docker -f docker/docker-compose.prod.yml -f docker/docker-compose.observability.yml \
  --env-file .env up -d victoriametrics grafana
```

Тот же **project name** (`docker`), что у прод-стека — обязательно, иначе сервисы
попадут в свою собственную сеть и не увидят `backend-blue`/`backend-green`/друг друга
по имени. `victoriametrics` публикует порт только на `127.0.0.1:8428` (для SSH-туннеля
ниже) — с публичного адреса недоступен; `grafana` вообще не публикует host-порт, вход
только через nginx.

**TLS для `${METRICS_DOMAIN}`** — тот же webroot-путь через `:80` прода, что у стенда;
скрипт продления `docker/nginx/renew-metrics-cert.sh` (аналог `renew-staging-cert.sh`),
cron на сервере. Первичная выдача — тем же `certbot/certbot` контейнером с `certonly`
(см. `renew-staging-cert.sh` для точного паттерна volume/webroot), затем nginx recreate.

**Доступ к сырым данным в обход Grafana — SSH-туннель**, если нужно потыкать PromQL
локально:

```bash
ssh -L 8428:127.0.0.1:8428 <прод-сервер>   # алиас: platform-new
```

### Дашборд (ARG-18)

JSON-модель дашборда и provisioning-конфиг лежат в репозитории, а не только в чьём-то
браузере: `docker/grafana/dashboards/platform-overview.json` (сами панели, общие для
серверной и локальной Grafana). Provisioning **раздвоен** только из-за разного адреса
datasource: `docker/grafana/provisioning-server/` (datasource `http://victoriametrics:8428`
по имени сервиса — монтируется в серверный контейнер `grafana`) vs
`docker/grafana/provisioning/` (datasource `http://localhost:8428` — для локальной
Grafana оператора через SSH-туннель, инструкция ниже). Не путать при правке панелей —
менять только `docker/grafana/dashboards/platform-overview.json`, он общий.

Локальная Grafana (опционально, вместо/в дополнение к серверной), после того как
туннель из раздела выше уже открыт:

```bash
docker run -d --name grafana --network host \
  -e GF_AUTH_ANONYMOUS_ENABLED=true -e GF_AUTH_ANONYMOUS_ORG_ROLE=Admin \
  -v "$(pwd)/docker/grafana/provisioning:/etc/grafana/provisioning:ro" \
  -v "$(pwd)/docker/grafana/dashboards:/etc/grafana/dashboards:ro" \
  grafana/grafana:11.4.0
```

`--network host` — самый простой способ достучаться до туннеля на `localhost:8428` с
Linux-хоста. На Docker Desktop (Mac/Windows), где `--network host` не работает,
замените `url` в `docker/grafana/provisioning/datasources/victoriametrics.yaml` на
`http://host.docker.internal:8428` и пробросьте порт `-p 3000:3000` вместо
`--network host`. Открыть `http://localhost:3000` — дашборд «Argonautica — состояние
платформы» подхватится автоматически из provisioning, без ручного импорта.

Известный пробел (осознанно вне границ ARG-18, см. задачу «Границы»): CPU, память и
сеть по сервисам/хосту, а также «когда сервис последний раз перезапускался» —
`GET /metrics` их не отдаёт, потому что их вообще никто не собирает (нет node-exporter
или cAdvisor рядом с VictoriaMetrics). «Живой ли сервис» на дашборде показано только
как `up{job="backend"}` — доступность backend-blue/backend-green по скрейпу; nginx,
Postgres, Redis, MinIO в это не включены. Если эти цифры понадобятся — заводить как
отдельную задачу сбора (`/idea`), не дорисовывать здесь на месте.

## Веб-доступ к прод-Postgres: pgAdmin (ARG-125)

Тот же класс задачи, что и `/metrics` выше — «посмотреть/поправить руками, не по
ssh-психу» — только для базы, а не метрик. До этого единственный способ был
`ssh <прод-сервер>` → `docker exec -it docker-postgres-1 psql`.

pgAdmin ставится за прод-nginx на поддомене `${PGADMIN_DOMAIN}` (`db.argonautica-systems.ru`),
тем же паттерном, что Grafana: отдельный compose-фрагмент, `docker-compose.prod.yml`
по составу сервисов не редактируется. Авторизация — только встроенный логин pgAdmin
(`PGADMIN_DEFAULT_EMAIL`/`PGADMIN_DEFAULT_PASSWORD` в `.env`), без basic auth перед
ней — один админ, второй слой не даёт реального выигрыша. Доступ к БД — полный (тот
же уровень, что даёт `psql` сейчас), отдельной read-only роли нет.

**Фрагмент** — `docker/docker-compose.pgadmin.yml` (сервис `pgadmin`).

Развёртывание на прод:

```bash
cd /opt/platform
docker compose -p docker -f docker/docker-compose.prod.yml -f docker/docker-compose.pgadmin.yml \
  --env-file .env up -d pgadmin
```

Тот же **project name** (`docker`), что у прод-стека — обязательно, иначе pgAdmin
попадёт в свою собственную сеть и не увидит `postgres` по имени. Контейнер не
публикует host-порт — вход только через nginx, как у Grafana.

**TLS для `${PGADMIN_DOMAIN}`** — тот же webroot-путь через `:80` прода; скрипт
продления `docker/nginx/renew-pgadmin-cert.sh` (аналог `renew-metrics-cert.sh`), cron
на сервере. Первичная выдача — тем же `certbot/certbot` контейнером с `certonly`
(см. `renew-staging-cert.sh` для точного паттерна volume/webroot), затем nginx recreate.

**Подключение к БД добавляется вручную** при первом логине в pgAdmin (Host `postgres`,
Port `5432`, Username/DB — значения `POSTGRES_USER`/`POSTGRES_DB` из `.env`) — сервер
намеренно не предзаполнен через `servers.json`, чтобы пароль от прод-БД не хранился
вторым способом рядом с `.env`.

Известный риск: pgAdmin тяжелее Grafana по памяти (~200+ МБ) — на 4 ГБ без свопа
(см. заметку про свободный бюджет прод-сервера) стоит проверить `free -m` перед
разворачиванием, если сервис поднимается одновременно с чем-то ещё непривычно тяжёлым.

## Backups

`docker/backup.sh` (cron, daily) — `pg_dump | gzip` → MinIO bucket `backups`, 30-day retention. Runbook in archived DEPLOY §6.
