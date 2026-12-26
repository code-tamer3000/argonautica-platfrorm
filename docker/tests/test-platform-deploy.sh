#!/usr/bin/env bash
set -euo pipefail
implementation=$(cd "$(dirname "$0")/../.." && pwd)
export DOCKER_CONTEXT=default
unset DOCKER_HOST
fixture=$(mktemp -d "${PLATFORM_TEST_TMP_DIR:-$HOME}/arg213-release-test.XXXXXXXX")
project="arg213-verify-${fixture##*.}"
project=${project,,}
proxy_project="$project-proxy"
app="$fixture/app"
proxy="$fixture/proxy"
image='nginx@sha256:6784fb0834aa7dbbe12e3d7471e69c290df3e6ba810dc38b34ae33d3c1c05f7d'
export PLATFORM_APP_DIR="$app" PLATFORM_PROXY_DIR="$proxy" PLATFORM_APP_PROJECT="$project"
export PLATFORM_PROXY_PROJECT="$proxy_project"
export PLATFORM_FRONTEND_IMAGE="$project-frontend"
app_dc=(docker compose -p "$project" -f "$app/docker/docker-compose.prod.yml")
proxy_dc=(docker compose -p "$proxy_project" --project-directory "$proxy" -f "$proxy/docker-compose.platform-proxy.yml")
probe_pid=
cleanup() {
    if [[ -n $probe_pid ]]; then
        kill "$probe_pid" 2>/dev/null || true
        wait "$probe_pid" 2>/dev/null || true
    fi
    "${proxy_dc[@]}" -f "$proxy/local.yml" down >/dev/null 2>&1 || true
    "${app_dc[@]}" down >/dev/null 2>&1 || true
    for tag in latest "$sha_blue" "$sha_green" "$sha_unready" "$sha_bad"; do
        docker image rm "$PLATFORM_FRONTEND_IMAGE:$tag" >/dev/null 2>&1 || true
    done
    docker image rm "$project-backend" >/dev/null 2>&1 || true
    rm -rf -- "$fixture"
}
sha_blue=1111111111111111111111111111111111111111
sha_green=2222222222222222222222222222222222222222
sha_bad=3333333333333333333333333333333333333333
sha_unready=4444444444444444444444444444444444444444
trap cleanup EXIT
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
mkdir -p "$app/docker" "$app/backend" "$app/frontend/html/assets" "$proxy"
touch "$app/.env"
cp "$implementation/docker/docker-compose.platform-proxy.yml" "$proxy/"
cp -r "$implementation/docker/nginx-platform" "$proxy/"
printf 'PLATFORM_PROXY_DOMAIN=localhost\nPLATFORM_PROXY_NETWORK=%s_default\n' "$project" > "$proxy/.env"
cat > "$proxy/local.yml" <<'YAML'
services:
  platform-app-proxy:
    ports:
      - "127.0.0.1::80"
YAML
cat > "$app/backend/Dockerfile" <<DOCKER
FROM $image
COPY default.conf.template /etc/nginx/templates/
DOCKER
cat > "$app/backend/default.conf.template" <<'NGINX'
server {
    listen 8000;
    location = /api/health {
        add_header X-Platform-Release "${PLATFORM_DEPLOY_RELEASE}";
        return 200 'healthy';
    }
}
NGINX
cat > "$app/frontend/Dockerfile" <<DOCKER
FROM $image
COPY html /usr/share/nginx/html
DOCKER
printf 'bootstrap html\n' > "$app/frontend/html/index.html"
printf 'bootstrap asset\n' > "$app/frontend/html/assets/bootstrap.js"
cat > "$app/docker/docker-compose.prod.yml" <<YAML
x-backend: &backend
  build: ../backend
  image: $project-backend
  environment:
    PLATFORM_DEPLOY_RELEASE: \${PLATFORM_DEPLOY_RELEASE:-}
  healthcheck:
    test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/health"]
    interval: 1s
    timeout: 2s
    retries: 5
services:
  backend-blue:
    <<: *backend
  backend-green:
    <<: *backend
  frontend:
    build: ../frontend
    image: $PLATFORM_FRONTEND_IMAGE:\${PLATFORM_FRONTEND_TAG:-latest}
  migrate:
    image: $image
    entrypoint: ["/bin/true"]
    profiles: [migrate]
  transcode-worker:
    image: $image
YAML
deploy="$implementation/docker/deploy.sh"
if bash "$deploy" "$sha_blue"; then
    echo "Expected the production activation guard to reject the deployment." >&2
    exit 1
fi
echo 'PASS: deployment blocked before activation'
"${app_dc[@]}" up -d --wait --wait-timeout 20 backend-green frontend
bash "$deploy" --bootstrap green
"${proxy_dc[@]}" -f "$proxy/local.yml" up -d
address=$("${proxy_dc[@]}" -f "$proxy/local.yml" port platform-app-proxy 80)
export PLATFORM_RELEASE_URL="http://localhost:${address##*:}"
curl --retry 5 --retry-connrefused --retry-delay 1 -fsS "$PLATFORM_RELEASE_URL/" | grep -Fx 'bootstrap html'
touch "$proxy/production-ready"
(
    while true; do
        curl -fsS --max-time 2 --output /dev/null "$PLATFORM_RELEASE_URL/api/health" 2>>"$fixture/probe-failures" || true
        sleep 0.2
    done
) &
probe_pid=$!
for target in blue green; do
    if [[ $target == blue ]]; then
        sha=$sha_blue
    else
        sha=$sha_green
    fi
    printf '%s html\n' "$target" > "$app/frontend/html/index.html"
    printf '%s asset\n' "$target" > "$app/frontend/html/assets/$target.js"
    if [[ $target == green ]]; then
        mkdir "$fixture/incoming"
        rsync -a --exclude='/.env' "$app/" "$fixture/incoming/"
        bash "$deploy" "$sha" "$fixture/incoming"
        test -f "$app/.env"
    else
        bash "$deploy" "$sha"
    fi
    curl -fsS "$PLATFORM_RELEASE_URL/" | grep -Fx "$target html"
    curl -fsS "$PLATFORM_RELEASE_URL/assets/bootstrap.js" | grep -Fx 'bootstrap asset'
    curl -fsS "$PLATFORM_RELEASE_URL/assets/blue.js" | grep -Fx 'blue asset'
    echo "PASS: $target serves matching API and frontend and retains old assets"
done
cp "$app/backend/default.conf.template" "$fixture/backend-good.template"
sed -i 's/return 200/return 503/' "$app/backend/default.conf.template"
if bash "$deploy" "$sha_unready"; then
    echo "Expected an unhealthy backend to block the switch." >&2
    exit 1
fi
grep -Fx "# active green $sha_green-green" "$proxy/runtime/route.conf"
curl -fsS "$PLATFORM_RELEASE_URL/" | grep -Fx 'green html'
echo 'PASS: failed readiness leaves the previous route live'
cp "$fixture/backend-good.template" "$app/backend/default.conf.template"
sed -i 's/${PLATFORM_DEPLOY_RELEASE}/wrong-release/' "$app/backend/default.conf.template"
if bash "$deploy" "$sha_bad"; then
    echo "Expected deployment of incorrect backend identity to fail." >&2
    exit 1
fi
grep -Fx "# active green $sha_green-green" "$proxy/runtime/route.conf"
curl -fsS "$PLATFORM_RELEASE_URL/" | grep -Fx 'green html'
curl -fsS -D - -o /dev/null "$PLATFORM_RELEASE_URL/api/health" |
  tr -d '\r' | grep -iFx "X-Platform-Release: $sha_green-green"
echo 'PASS: rejected mismatched backend version and restored old API and frontend'

kill "$probe_pid"
wait "$probe_pid" 2>/dev/null || true
probe_pid=
if [[ -s $fixture/probe-failures ]]; then
    cat "$fixture/probe-failures" >&2
    exit 1
fi
echo 'PASS: repeated API requests stayed successful during the rehearsal'
