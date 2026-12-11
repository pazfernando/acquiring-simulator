#!/usr/bin/env bash
# Offline, isolated launcher for the read-only H1 fixture.
set -euo pipefail

die() { printf 'H1 BLOCKED: %s\n' "$*" >&2; exit 1; }

run_isolated() {
    local work=$1 host_namespace=$2 suite=$3 namespace routes listener response attempt
    [[ $$ == 1 ]] || die "missing private PID namespace"
    namespace=$(readlink /proc/self/ns/net)
    [[ $namespace != "$host_namespace" ]] || die "missing private network namespace"
    ip link set lo up
    [[ $(ip -o link show | awk -F': ' '{print $2}') == lo ]] || die "unexpected network interface"
    routes=$(ip -4 route show table all; ip -6 route show table all)
    if grep -Ev '^(local|broadcast) .* dev lo ' <<< "$routes"; then
        die "unexpected route in private network namespace"
    fi
    printf 'H1 network namespace: %s (host %s)\n' "$namespace" "$host_namespace"
    ip -br addr
    printf '%s\n' "$routes"

    (
        cd "$work/dynamo"
        exec "$JAVA_HOME/bin/java" -Djava.net.preferIPv4Stack=true \
            -Djava.library.path=DynamoDBLocal_lib -jar DynamoDBLocal.jar \
            -inMemory -disableTelemetry -port 8000
    ) > "$work/dynamo.log" 2>&1 &
    local database_pid=$!
    for ((attempt = 0; attempt < 100; attempt++)); do
        kill -0 "$database_pid" 2>/dev/null || break
        listener=$(ss -H -lntp 'sport = :8000')
        response=$(curl --silent --noproxy '*' --max-time 1 http://127.0.0.1:8000/ || true)
        if [[ $listener == *"pid=$database_pid,"* && $response == *MissingAuthenticationToken* ]]; then
            printf 'H1 DynamoDB Local listener: %s\n' "$listener"
            printf 'H1 DynamoDB Local readiness: expected MissingAuthenticationToken on loopback\n'
            cat "$work/dynamo.log"
            cd "$work/source"
            export H1_NETWORK_NAMESPACE=$namespace
            "$H1_MAVEN" -B -o -s "$work/settings.xml" -gs "$work/settings.xml" \
                "-Dmaven.repo.local=$H1_MAVEN_REPO" \
                "-Dtest=$suite" test
            return
        fi
        sleep 0.1
    done
    cat "$work/dynamo.log" >&2
    die "isolated DynamoDB Local did not become ready"
}

if [[ ${1:-} == --isolated ]]; then
    run_isolated "$2" "$3" "$4"
    exit
fi
case "${1:-}" in
    "") suite=ConsoleHistoryRouteDynamoIntegrationTest ;;
    --purchase) suite=ConsolePurchaseBrowserIT ;;
    --notifier) suite=WsNotifierHandlerIT ;;
    *) die "expected no arguments, --purchase or --notifier" ;;
esac
[[ $# -le 1 ]] || die "unexpected arguments"

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd -P)
cd "$root"

# Use only existing local dependencies. No environment-selected Docker endpoint or context.
# Resolve the same repository digest CI pulled; a bare digest is looked up as an image ID.
image=amazon/dynamodb-local@sha256:1856c05cc66a0e49dc1099e483ad2851477eeebe2135250ac11a1d1227db54b1
java_home=${JAVA_HOME:-"$HOME/.local/opt/jdk-25"}
maven=${H1_MAVEN:-"$HOME/.local/opt/maven/bin/mvn"}
maven_repo=${H1_MAVEN_REPO:-"$HOME/.m2/repository"}
playwright=${PLAYWRIGHT_MODULE:?Set PLAYWRIGHT_MODULE to the approved cached playwright directory}
browsers=${PLAYWRIGHT_BROWSERS_PATH:-"$HOME/.cache/ms-playwright"}
node=$(command -v node)
for path in "$java_home" "$maven" "$maven_repo" "$playwright" "$browsers" "$node"; do
    [[ $path == /* ]] || die "dependency paths must be absolute"
done
[[ -x $java_home/bin/java && -x $maven && -d $maven_repo ]] || die "offline Java/Maven cache unavailable"
[[ $("$node" --version) == v24.22.2 ]] || die "expected cached Node v24.22.2"

pin_tree() (
    cd "$1" || die "missing cached dependency: $1"
    [[ -z $(find . -type l -print -quit) ]] || die "unexpected symlink in $1"
    local actual
    actual=$(find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum)
    [[ ${actual%% *} == "$2" ]] || die "cached dependency hash mismatch: $1"
    printf 'H1 dependency SHA-256: %s  %s\n' "$2" "$1"
)
pin_tree "$playwright" 5db68bfe1a6a7ddc205b346785724e493912044a0dba4d93b0466f9b6a107665
pin_tree "$(dirname "$playwright")/playwright-core" dd75e191a6c0ac9804e8ec57b1213cebe39be6df27f1aecc9201a3f65b5e598b
pin_tree "$browsers/chromium_headless_shell-1255" 0f7b7f069403e3c8e06a358e289f90ea878a4b7cacf4f62c21964966260b6785

host_namespace=$(readlink /proc/self/ns/net)
isolate=(unshare --user --map-root-user --net --pid --fork --kill-child --mount-proc)
"${isolate[@]}" true || die "private namespace unavailable"
work=$(mktemp -d /tmp/opencode/h1-loopback.XXXXXXXX)
docker_local=(env -i PATH=/usr/bin:/bin docker --config "$work" --host unix:///var/run/docker.sock)
cleanup() {
    local status=$?
    if [[ -s $work/container-id ]]; then
        "${docker_local[@]}" rm "$(< "$work/container-id")" >/dev/null || status=1
    fi
    rm -r -- "$work" || status=1
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -p "$work"/{dynamo,home,source}
printf '<settings/>\n' > "$work/settings.xml"
"${docker_local[@]}" image inspect --format '{{.Id}}' "$image" || die "pinned local image unavailable"

# Build from fresh copies, so a prior class file or Surefire report cannot supply the result.
vectors=docs/ai-sdlc/work-items/WI-ACQ-OBS-001/vectors/event-vectors.json
find src console-ui -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > "$work/source.sha256"
sha256sum pom.xml "$vectors" >> "$work/source.sha256"
cp -a --parents pom.xml src console-ui "$vectors" "$work/source"
[[ -z $(find "$work/source" -type l -print -quit) ]] || die "unexpected symlink in copied sources"
(cd "$work/source" && sha256sum --strict -c "$work/source.sha256")
(
    cd "$work/source"
    printf 'H1 full copied source tree SHA-256: '
    find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum
)

# Create a stopped, networkless container solely to read the pinned image's files.
container=$("${docker_local[@]}" create --pull never --network none \
    --cidfile "$work/container-id" "$image")
state=$("${docker_local[@]}" inspect \
    --format '{{.State.Status}} {{.HostConfig.NetworkMode}} {{json .HostConfig.PortBindings}}' "$container")
[[ $state == 'created none null' || $state == 'created none {}' ]] || die "unexpected extraction container state"
printf 'H1 cached image extraction container: %s\n' "$state"
"${docker_local[@]}" cp "$container:/home/dynamodblocal/DynamoDBLocal.jar" "$work/dynamo/"
"${docker_local[@]}" cp "$container:/home/dynamodblocal/DynamoDBLocal_lib" "$work/dynamo/"
"${docker_local[@]}" rm "$container" >/dev/null
rm -- "$work/container-id"

env -i PATH="$java_home/bin:$(dirname "$node"):/usr/bin:/bin" HOME="$work/home" \
    LANG=C.UTF-8 JAVA_HOME="$java_home" H1_MAVEN="$maven" H1_MAVEN_REPO="$maven_repo" \
    JAVA_TOOL_OPTIONS="-Duser.home=$work/home" \
    PLAYWRIGHT_MODULE="$playwright" PLAYWRIGHT_BROWSERS_PATH="$browsers" \
    "${isolate[@]}" /bin/bash "$work/source/src/test/h1/run-loopback.sh" --isolated "$work" "$host_namespace" "$suite"
printf 'H1 private PID/network namespace exited; extraction container removed.\n'
