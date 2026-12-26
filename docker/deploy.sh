#!/usr/bin/env bash
set -euo pipefail

app_dir=${PLATFORM_APP_DIR:-/opt/platform}
proxy_dir=${PLATFORM_PROXY_DIR:-/opt/platform-proxy}
release_url=${PLATFORM_RELEASE_URL:-https://platform.argonautica-systems.ru}
app=(docker compose -p "${PLATFORM_APP_PROJECT:-docker}" --env-file "$app_dir/.env" -f "$app_dir/docker/docker-compose.prod.yml")
proxy=(docker compose -p "${PLATFORM_PROXY_PROJECT:-platform-production-proxy}" --project-directory "$proxy_dir" -f "$proxy_dir/docker-compose.platform-proxy.yml")
route="$proxy_dir/runtime/route.conf"
frontend="$proxy_dir/frontend"
probe=(curl --noproxy '*' --fail --silent --show-error --max-time 8)
if [[ -n ${PLATFORM_RELEASE_CONNECT_TO:-} ]]; then
    probe+=(--connect-to "$PLATFORM_RELEASE_CONNECT_TO")
fi

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

write_route() {
    local output=$1 color=$2 release=$3
    cat > "$output" <<ROUTE
# active $color $release
upstream platform_api {
    zone platform_api 64k;
    server backend-$color:8000 resolve;
    keepalive 32;
}
map \$host \$platform_route {
    default $release;
}
map \$host \$platform_frontend_root {
    default /srv/platform-frontend/releases/$release;
}
ROUTE
}

fetch_health() {
    local expected_route=$1 expected_backend=$2 headers
    headers=$("${probe[@]}" --dump-header - --output /dev/null "$release_url/api/health") || return 1
    printf '%s\n' "$headers" | awk -v route="$expected_route" -v backend="$expected_backend" '
        { sub(/\r$/, "") }
        tolower($1) == "x-platform-route:" { matched_route = ($2 == route) }
        tolower($1) == "x-platform-release:" { matched_backend = ($2 == backend) }
        END { exit !(matched_route && (backend == "bootstrap" || matched_backend)) }
    '
}

wait_for_health() {
    local expected_route=$1 expected_backend=$2 attempt
    for attempt in {1..15}; do
        if fetch_health "$expected_route" "$expected_backend"; then
            return 0
        fi
        sleep 1
    done
    return 1
}

publish_assets() {
    local build_dir=$1
    test -s "$build_dir/index.html" && test -d "$build_dir/assets" ||
        fail "Frontend image has no index.html or assets."
    mkdir -p "$frontend/shared/assets"
    rsync -a --ignore-existing "$build_dir/assets/" "$frontend/shared/assets/"
    rsync -rcn --itemize-changes "$build_dir/assets/" "$frontend/shared/assets/" |
        awk 'NF { print "Asset content differs: " $0 > "/dev/stderr"; failed=1 } END { exit failed }'
}

# This operation uses the running frontend container and creates the first route once.
if [[ ${1:-} == --bootstrap ]]; then
    [[ ${2:-} == blue || ${2:-} == green ]] || fail "Usage: $0 --bootstrap blue|green"
    mkdir -p "$proxy_dir/runtime" "$frontend/releases"
    exec 9>"$proxy_dir/deploy.lock"
    flock 9
    [[ ! -e $route ]] || fail "An active route already exists."
    active_backend=$("${app[@]}" ps -q "backend-$2")
    [[ -n $active_backend ]] &&
        [[ $(docker inspect -f '{{.State.Health.Status}}' "$active_backend") == healthy ]] ||
        fail "The selected bootstrap backend must be healthy."
    original_frontend=$("${app[@]}" ps -q frontend)
    [[ -n $original_frontend ]] || fail "The legacy frontend must be running."
    bootstrap_dir=$(mktemp -d "$frontend/releases/.bootstrap.XXXXXXXX")
    trap 'rm -rf -- "$bootstrap_dir"' EXIT
    docker cp "$original_frontend:/usr/share/nginx/html/." "$bootstrap_dir/"
    publish_assets "$bootstrap_dir"
    if [[ -d $frontend/releases/bootstrap ]]; then
        diff -qr "$bootstrap_dir" "$frontend/releases/bootstrap" >/dev/null ||
            fail "The existing bootstrap bundle differs from the running frontend."
    else
        chmod 755 "$bootstrap_dir"
        mv -T -- "$bootstrap_dir" "$frontend/releases/bootstrap"
    fi
    write_route "$route.tmp" "$2" bootstrap
    mv -T -- "$route.tmp" "$route"
    exit
fi

mode=deploy
if [[ ${1:-} == --rollback ]]; then
    mode=rollback
    shift
fi
release=${1:-}
source_dir=${2:-}
[[ $release =~ ^[0-9a-f]{40}$ ]] || fail "Usage: $0 <release commit SHA> [uploaded source directory]"
[[ -f $proxy_dir/production-ready && -f $route ]] ||
    fail "Independent production edge has not been enabled."

exec 9>"$proxy_dir/deploy.lock"
flock 9

read -r comment state current current_release extra < "$route"
[[ $comment == '#' && $state == active && -z $extra ]] &&
    [[ $current == blue || $current == green ]] &&
    [[ $current_release == bootstrap || $current_release =~ ^[0-9a-f]{40}-(blue|green)$ ]] ||
    fail "Invalid active route metadata."
previous_route="$proxy_dir/runtime/previous.conf"
worker_snapshot="$proxy_dir/runtime/previous-worker-image"
if [[ $mode == rollback ]]; then
    if [[ $current_release != "$release-$current" ]]; then
        printf 'The requested release is no longer active.\n'
        exit 0
    fi
    read -r comment state previous_color previous_release extra < "$previous_route"
    [[ $comment == '#' && $state == active && -z $extra ]] &&
        [[ $previous_color == blue || $previous_color == green ]] &&
        [[ $previous_color != "$current" ]] &&
        [[ $previous_release == bootstrap || $previous_release =~ ^[0-9a-f]{40}-(blue|green)$ ]] ||
        fail "Invalid previous route metadata."
    previous_backend=$("${app[@]}" ps -q "backend-$previous_color")
    [[ -n $previous_backend && $(docker inspect -f '{{.State.Health.Status}}' "$previous_backend") == healthy ]] ||
        fail "The previous backend is not healthy."
    restore_route=$(mktemp "$proxy_dir/runtime/.restore.XXXXXXXX")
    cp -p -- "$previous_route" "$restore_route"
    mv -T -- "$restore_route" "$route"
    "${proxy[@]}" exec -T platform-app-proxy nginx -t
    "${proxy[@]}" exec -T platform-app-proxy nginx -s reload
    wait_for_health "$previous_release" "$previous_release" ||
        fail "The previous route did not pass health verification."
    if [[ -s $worker_snapshot ]]; then
        previous_worker_image=$(cat "$worker_snapshot")
        worker=$("${app[@]}" ps -q transcode-worker)
        if [[ -z $worker || $(docker inspect -f '{{.Image}}' "$worker") != "$previous_worker_image" ]]; then
            docker tag "$previous_worker_image" platform-backend:latest
            "${app[@]}" up -d --no-build --no-deps transcode-worker
        fi
    fi
    printf 'Restored route %s.\n' "$previous_release"
    exit 0
fi

fetch_health "$current_release" "$current_release" ||
    fail "Health verification did not reach the active internal proxy."
if [[ -n $source_dir ]]; then
    rsync -a --delete \
        --exclude='/.env' --exclude='/.git/' --exclude='/.claude/' \
        --exclude='__pycache__/' --exclude='*.pyc' \
        --exclude='/frontend/node_modules/' --exclude='/backend/.venv/' \
        --exclude='/letsencrypt-*/' \
        --exclude='/docker/nginx/certs/' --exclude='/docker/nginx/active_backend.conf' \
        "$source_dir/" "$app_dir/"
fi

target=blue
if [[ $current == blue ]]; then
    target=green
fi
target_release="$release-$target"
export PLATFORM_DEPLOY_RELEASE="$target_release" PLATFORM_FRONTEND_TAG="$release"
export PLATFORM_FRONTEND_IMAGE="${PLATFORM_FRONTEND_IMAGE:-platform-frontend}"

build_dir=$(mktemp -d "$frontend/releases/.build.XXXXXXXX")
next_route=$(mktemp "$proxy_dir/runtime/.route.XXXXXXXX")
backup_route=$(mktemp "$proxy_dir/runtime/.previous.XXXXXXXX")
image_container=
switch_pending=false
cleanup() {
    local status=$?
    trap - EXIT
    if [[ $switch_pending == true ]]; then
        if cp -p -- "$previous_route" "$next_route" && mv -T -- "$next_route" "$route" &&
            "${proxy[@]}" exec -T platform-app-proxy nginx -t &&
            "${proxy[@]}" exec -T platform-app-proxy nginx -s reload &&
            wait_for_health "$current_release" "$current_release"; then
            printf 'Restored route %s.\n' "$current_release" >&2
        else
            printf 'ERROR: failed to verify rollback to %s. Both backends were retained.\n' "$current_release" >&2
        fi
    fi
    if [[ -n $image_container ]]; then
        docker rm "$image_container" >/dev/null || true
    fi
    rm -rf -- "$build_dir"
    rm -f -- "$next_route" "$backup_route"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

worker=$("${app[@]}" ps -q transcode-worker)
previous_worker_image=
if [[ -n $worker ]]; then
    previous_worker_image=$(docker inspect -f '{{.Image}}' "$worker")
    docker tag "$previous_worker_image" platform-backend:rollback
fi

"${app[@]}" build frontend
"${app[@]}" build "backend-$target"
image_container=$(docker create "$PLATFORM_FRONTEND_IMAGE:$release")
docker cp "$image_container:/usr/share/nginx/html/." "$build_dir/"
publish_assets "$build_dir"
if [[ -d $frontend/releases/$target_release ]]; then
    diff -qr "$build_dir" "$frontend/releases/$target_release" >/dev/null ||
        fail "The stored frontend for $target_release differs from the built image."
else
    chmod 755 "$build_dir"
    mv -T -- "$build_dir" "$frontend/releases/$target_release"
fi

"${app[@]}" run --rm --no-deps migrate
"${app[@]}" up -d --no-build --no-deps --wait --wait-timeout 120 "backend-$target"

# Keep the old backend running through verification and until the next deployment.
cp -p -- "$route" "$backup_route"
mv -T -- "$backup_route" "$previous_route"
printf '%s\n' "$previous_worker_image" > "$worker_snapshot"
write_route "$next_route" "$target" "$target_release"
chmod 644 "$next_route"
switch_pending=true
mv -T -- "$next_route" "$route"
"${proxy[@]}" exec -T platform-app-proxy nginx -t
"${proxy[@]}" exec -T platform-app-proxy nginx -s reload
wait_for_health "$target_release" "$target_release" ||
    fail "The public API did not confirm $target_release."
"${probe[@]}" "$release_url/index.html" |
    cmp -s - "$frontend/releases/$target_release/index.html" ||
    fail "The public frontend did not serve the expected index.html."
switch_pending=false

# The worker is a singleton. Update it after the web release is verified.
"${app[@]}" up -d --no-build --no-deps transcode-worker
worker=$("${app[@]}" ps -q transcode-worker)
sleep 3
[[ -n $worker && $(docker inspect -f '{{.State.Running}}' "$worker") == true ]] ||
    fail "The application is serving $target_release, but the transcode worker exited."
printf 'Serving %s. Previous backend %s remains running.\n' "$target_release" "$current"
