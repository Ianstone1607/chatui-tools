#!/usr/bin/env bash
#
# fork_openwebui.sh — create a disposable full-copy fork of the live open-webui
# container WITHOUT touching the original container or its volumes.
#
# Usage: ./fork_openwebui.sh [tag]
#
# The fork runs as container  open-webui-fork-<tag>  on the next free host port
# above the original's published port, with the same image, a CLONE of the data
# volume (not a shared mount), the same env, and the image's built-in healthcheck.
#
set -euo pipefail

ORIG="open-webui"
TAG="${1:-$(date +%Y%m%d-%H%M%S)}"
FORK="open-webui-fork-${TAG}"
FORK_VOL="open-webui-fork-${TAG}-data"
HEALTH_PATH="/health"
HEALTH_TIMEOUT=180   # seconds to wait for the fork to become healthy

log()  { printf '\033[1m[fork]\033[0m %s\n' "$*"; }
err()  { printf '\033[31m[fork][ERROR]\033[0m %s\n' "$*" >&2; }
ok()   { printf '\033[32m[fork][OK]\033[0m %s\n' "$*"; }
fail() { printf '\033[31m[fork][FAIL]\033[0m %s\n' "$*"; }

# ---------------------------------------------------------------------------
# 0. Sanity: original must exist, run, and already be healthy (don't fork a
#    broken instance, and confirm we are not touching it).
# ---------------------------------------------------------------------------
if ! docker inspect "$ORIG" >/dev/null 2>&1; then
  err "original container '$ORIG' not found"; exit 1
fi
ORIG_STATE=$(docker inspect "$ORIG" --format '{{.State.Status}}')
ORIG_HEALTH=$(docker inspect "$ORIG" --format '{{.State.Health.Status}}' 2>/dev/null || echo "none")
if [[ "$ORIG_STATE" != "running" ]]; then
  err "original '$ORIG' is not running (state=$ORIG_STATE)"; exit 1
fi
if [[ "$ORIG_HEALTH" != "healthy" ]]; then
  err "original '$ORIG' is not healthy (health=$ORIG_HEALTH)"; exit 1
fi
ORIG_ID_BEFORE=$(docker inspect "$ORIG" --format '{{.Id}}')
log "original '$ORIG' is running & healthy (id ${ORIG_ID_BEFORE:0:12})."

# ---------------------------------------------------------------------------
# 1. Inspect original: image, env, source volume, published host port.
# ---------------------------------------------------------------------------
IMAGE=$(docker inspect "$ORIG" --format '{{.Config.Image}}')

# Capture env as a JSON array, then materialise into a bash array safely.
ENV_JSON=$(docker inspect "$ORIG" --format '{{json .Config.Env}}')
mapfile -t ENV_ARGS < <(python3 -c '
import json, sys
for e in json.load(sys.stdin):
    print("\x1f" + e)
' <<<"$ENV_JSON" | tr -d "\x1f" | sed 's/^/-e /')
# ENV_ARGS now holds: "-e KEY=VAL" "-e ..."  (one per element)

# Source volume mount (the /app/backend/data bind).
SRC_VOL=$(docker inspect "$ORIG" --format '{{range .Mounts}}{{if eq .Destination "/app/backend/data"}}{{.Name}}{{end}}{{end}}')
if [[ -z "$SRC_VOL" ]]; then
  err "could not find /app/backend/data volume on '$ORIG'"; exit 1
fi

# Original published host port (container port 8080).
ORIG_HOST_PORT=$(docker port "$ORIG" 8080/tcp 2>/dev/null | awk -F: '{print $NF}' | head -n1)
if [[ -z "$ORIG_HOST_PORT" ]]; then
  ORIG_HOST_PORT=8080
fi
log "original image=$IMAGE  data-volume=$SRC_VOL  host-port=$ORIG_HOST_PORT"

# ---------------------------------------------------------------------------
# 2. Find next free host port strictly above the original's.
# ---------------------------------------------------------------------------
port_free() {  # port_free <port> -> returns 0 if free, 1 if in use
  python3 - "$1" <<'PY'
import socket, sys
p = int(sys.argv[1])
for fam, typ in ((socket.AF_INET, socket.SOCK_STREAM), (socket.AF_INET6, socket.SOCK_STREAM)):
    s = socket.socket(fam, typ)
    try:
        s.bind(("::" if fam==socket.AF_INET6 else "0.0.0.0", p))
    except OSError:
        sys.exit(1)
    finally:
        s.close()
sys.exit(0)
PY
}

CHOSEN_PORT=""
P=$((ORIG_HOST_PORT + 1))
while :; do
  if port_free "$P"; then
    CHOSEN_PORT="$P"; break
  fi
  P=$((P + 1))
  (( P > 65535 )) && { err "no free port above $ORIG_HOST_PORT"; exit 1; }
done
ok "chosen free host port: $CHOSEN_PORT"

# ---------------------------------------------------------------------------
# 3. Clone the original data volume into a brand-new volume (read-only source
#    mount guarantees we never touch the live volume).
# ---------------------------------------------------------------------------
if docker volume inspect "$FORK_VOL" >/dev/null 2>&1; then
  err "target volume '$FORK_VOL' already exists; refusing to overwrite"; exit 1
fi
log "cloning volume $SRC_VOL -> $FORK_VOL (source mounted read-only)"
docker volume create "$FORK_VOL" >/dev/null
docker run --rm \
  -v "${SRC_VOL}:/src:ro" \
  -v "${FORK_VOL}:/dst" \
  --workdir /src \
  alpine:3 \
  sh -c 'cp -a /src/. /dst/' >/dev/null
ok "volume cloned."

# ---------------------------------------------------------------------------
# 4. Launch the fork: same image, cloned volume, same env, new name + port.
#    restart=no so the disposable fork does not linger across reboots.
# ---------------------------------------------------------------------------
if docker inspect "$FORK" >/dev/null 2>&1; then
  err "container '$FORK' already exists; remove it first:" \
      "docker rm -f $FORK && docker volume rm $FORK_VOL"; exit 1
fi
log "starting fork container '$FORK' on port ${CHOSEN_PORT}:8080"
docker run -d \
  --name "$FORK" \
  --restart no \
  -p "${CHOSEN_PORT}:8080" \
  -v "${FORK_VOL}:/app/backend/data" \
  "${ENV_ARGS[@]}" \
  "$IMAGE" >/dev/null
ok "fork container started."

# ---------------------------------------------------------------------------
# 5. Health probe the fork's /health endpoint.
# ---------------------------------------------------------------------------
log "probing http://localhost:${CHOSEN_PORT}${HEALTH_PATH} (up to ${HEALTH_TIMEOUT}s)"
HEALTH_RESULT="FAIL"
DEADLINE=$(( $(date +%s) + HEALTH_TIMEOUT ))
while :; do
  if docker inspect "$FORK" --format '{{.State.Status}}' 2>/dev/null | grep -q running; then
    if curl --silent --fail --max-time 5 "http://localhost:${CHOSEN_PORT}${HEALTH_PATH}" \
        | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    sys.exit(1)
sys.exit(0 if d.get("status") is True else 1)' 2>/dev/null; then
      HEALTH_RESULT="PASS"; break
    fi
  else
    err "fork container '$FORK' stopped running during health probe"; break
  fi
  [[ $(date +%s) -ge $DEADLINE ]] && break
  sleep 2
done

if [[ "$HEALTH_RESULT" == "PASS" ]]; then ok "health: PASS"; else fail "health: FAIL"; fi

# ---------------------------------------------------------------------------
# 6. Verify the original was left untouched (same container id).
# ---------------------------------------------------------------------------
ORIG_ID_AFTER=$(docker inspect "$ORIG" --format '{{.Id}}')
if [[ "$ORIG_ID_BEFORE" == "$ORIG_ID_AFTER" ]]; then
  ok "original untouched (id unchanged: ${ORIG_ID_BEFORE:0:12})."
else
  err "original container id changed — original may have been touched!"; exit 1
fi

# ---------------------------------------------------------------------------
# 7. Self-report.
# ---------------------------------------------------------------------------
echo
echo "==================== FORK REPORT ===================="
echo "Script path : $(readlink -f "$0")"
echo "Fork name   : $FORK"
echo "Fork volume : $FORK_VOL"
echo "Chosen port : $CHOSEN_PORT  (-> container 8080)"
echo "Image       : $IMAGE"
echo "Health      : $HEALTH_RESULT"
echo "----------------------------------------------------"
echo "docker ps (both containers):"
docker ps --filter "name=open-webui" --filter "name=open-webui-fork" \
  --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"
echo "----------------------------------------------------"
echo "Remove the fork later with:"
echo "  docker rm -f $FORK && docker volume rm $FORK_VOL"
echo "===================================================="

# Non-zero exit only on health failure so callers can detect it.
[[ "$HEALTH_RESULT" == "PASS" ]]
