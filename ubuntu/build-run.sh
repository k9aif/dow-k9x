#!/usr/bin/env bash
# K9-AIF DAS — Podman build and deploy helper
# Run from any directory on the Podman host (no sudo needed — script handles it).
#
# Commands:
#   clone        — pull latest on this repo
#   build        — build the k9-aif-das container image
#   secret       — store secrets (Neo4j + Postgres passwords)
#   up           — deploy k9-dow-pod (3 containers)
#   down         — stop and remove the pod
#   status       — show pod and container status
#   logs         — tail app-backend logs
#   logs-router  — tail das-router logs
#   logs-orch    — tail das-orchestrator logs
#   all          — clone + build + secret + up in one step
#   vectors      — start the corpus database (pgvector container das-vectors, port VECTORDB_PORT)
#   seed         — load the synthetic corpus into it, from inside the running pod

set -euo pipefail

# `podman play kube`'s secretKeyRef resolution reads the Podman secret's
# raw content and unmarshals it as a full Kubernetes Secret manifest (not
# a bare value) — a secret created via `podman secret create name -` with
# just the plaintext password fails at deploy time with "not valid
# JSON/YAML ... cannot unmarshal string into Go value of type v1.Secret".
# This builds the actual expected shape instead.
json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '%s' "$s"
}

create_k8s_secret() {
  local name="$1" key="$2" value="$3"
  if sudo podman secret exists "$name" 2>/dev/null; then
    sudo podman secret rm "$name"
  fi
  printf '{"apiVersion":"v1","kind":"Secret","metadata":{"name":"%s"},"type":"Opaque","stringData":{"%s":"%s"}}' \
    "$(json_escape "$name")" "$(json_escape "$key")" "$(json_escape "$value")" \
    | sudo podman secret create "$name" -
}

# Self-locating paths — this script always operates on the repo it's part
# of, never on a separate hardcoded staging copy. Whatever directory this
# repo is checked out to (e.g. ~/ai/dow-k9-aif on one machine, ~/ai/dow-k9x
# on another), `build`/`secret`/`up`/`down` all follow it automatically.
# Set DAS_DEPLOY_DIR only to force a different parent dir for the build
# context (rare).
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DAS_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="${DAS_DEPLOY_DIR:-$(cd "$DAS_DIR/.." && pwd)}"
DAS_DIRNAME="$(basename "$DAS_DIR")"
# One DAS: pod k9-dow-pod, image k9-aif-das:latest, whatever .env says.
# DAS_INSTANCE (from the shell or .env) is passed to the containers and only names DAS's DATA: Kafka
# topics and groups, job queue, storage prefix (src/k9_dow/config/instance.py). The live DAS keeps
# DAS_INSTANCE=next because its job history (MinIO next/by-job/..., cited job records) is stored under
# that prefix; changing it is a data migration, not a rename. The pod/image used to carry the
# instance name (k9-dow-pod-next, k9-aif-das:next); `up` removes that old pod.
_envfile_val() { { grep -E "^$1=" "$DAS_DIR/.env" 2>/dev/null || true; } | tail -1 | cut -d= -f2- | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//'; }
DAS_INSTANCE="${DAS_INSTANCE:-$(_envfile_val DAS_INSTANCE)}"
VOLUMES_DIR="${HOME}/containers/volumes/dow"
IMAGE="k9-aif-das:latest"
POD_NAME="k9-dow-pod"
LEGACY_POD="${DAS_INSTANCE:+k9-dow-pod-${DAS_INSTANCE}}"
HOST_PORT="${DAS_PORT:-$(_envfile_val DAS_PORT)}"; HOST_PORT="${HOST_PORT:-8000}"
DAS_PUBLIC_URL="${DAS_PUBLIC_URL:-$(_envfile_val DAS_PUBLIC_URL)}"; DAS_PUBLIC_URL="${DAS_PUBLIC_URL:-https://das.k9x.ai}"

cmd="${1:-help}"

case "$cmd" in

  clone)
    # DAS consumes the framework as the k9-aif[s3] PyPI package (see
    # requirements.txt) — no sibling k9-aif-framework checkout needed for
    # the build. This just pulls latest on the repo itself.
    echo "Pulling latest for $DAS_DIRNAME at $DAS_DIR ..."
    git -C "$DAS_DIR" pull

    # Create volume dirs (same pattern as EOC)
    mkdir -p "$VOLUMES_DIR"/{config,data,logs,runtime}
    echo ""
    echo "Pull complete."
    echo "  $DAS_DIR/"
    echo "  $VOLUMES_DIR/ (config, data, logs, runtime)"
    ;;

  build)
    # --no-cache: requirements.txt pins k9-aif[s3] with a floor (>=1.4.0),
    # not an exact version — an unchanged requirements.txt hashes to the
    # same cached pip-install layer, so Podman would silently keep
    # whatever PyPI release was current the *first* time this built,
    # even after a newer release ships real fixes (bit us for real: the
    # 1.10.5 llm_invoke retry fix never reached a running container until
    # a forced rebuild). Slower every time, but correctness > speed here.
    echo "Building $IMAGE from $REPO_ROOT (context dir: $DAS_DIRNAME, no cache) ..."
    cd "$REPO_ROOT"
    COMMIT=$(git -C "$DAS_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)
    BUILT=$(date +%Y-%m-%d)
    sudo podman build --no-cache -t "$IMAGE" \
      -f "$DAS_DIRNAME/ubuntu/Containerfile" \
      --build-arg "DAS_SRC_DIR=$DAS_DIRNAME" \
      --build-arg "DAS_COMMIT=$COMMIT" --build-arg "DAS_BUILT=$BUILT" \
      .
    echo "DAS $(cat "$DAS_DIR/VERSION" 2>/dev/null || echo dev) · build $COMMIT · $BUILT"
    echo "Build complete: $IMAGE"
    ;;

  secret)
    ENV_FILE="$DAS_DIR/.env"
    [[ -f "$ENV_FILE" ]] || { echo "Error: $ENV_FILE not found."; exit 1; }

    # Neo4j password
    NEO4J_PW=$(grep -E '^NEO4J_PASSWORD=' "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
    create_k8s_secret neo4j-password neo4j-password "$NEO4J_PW"
    echo "Secret 'neo4j-password' stored."

    # Postgres password
    PG_PW=$(grep -E '^K9_PG_PASSWORD=' "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
    if [[ -n "$PG_PW" ]]; then
      create_k8s_secret pg-password pg-password "$PG_PW"
      echo "Secret 'pg-password' stored."
    else
      echo "Warning: K9_PG_PASSWORD not found in .env"
    fi

    # S3/MinIO access key + secret key
    S3_AKID=$(grep -E '^AWS_ACCESS_KEY_ID=' "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
    if [[ -n "$S3_AKID" ]]; then
      create_k8s_secret das-s3-access-key das-s3-access-key "$S3_AKID"
      echo "Secret 'das-s3-access-key' stored."
    else
      echo "Warning: AWS_ACCESS_KEY_ID not found in .env"
    fi

    S3_SECRET=$(grep -E '^AWS_SECRET_ACCESS_KEY=' "$ENV_FILE" | cut -d= -f2- | tr -d '[:space:]')
    if [[ -n "$S3_SECRET" ]]; then
      create_k8s_secret das-s3-secret-key das-s3-secret-key "$S3_SECRET"
      echo "Secret 'das-s3-secret-key' stored."
    else
      echo "Warning: AWS_SECRET_ACCESS_KEY not found in .env"
    fi
    ;;

  up)
    # <PODMAN_HOST_IP> is substituted into a throwaway rendered copy on
    # every deploy, never into the tracked das-pod.yaml — a one-time
    # manual `sed` on the tracked file is an uncommitted local edit that
    # a fresh clone/pull/reset can silently wipe out (this bit us
    # repeatedly). PODMAN_HOST_IP env var overrides auto-detection.
    PODMAN_HOST_IP="${PODMAN_HOST_IP:-$(hostname -I | awk '{print $1}')}"
    RENDERED_YAML="$(mktemp /tmp/das-pod.XXXXXX.yaml)"
    trap 'rm -f "$RENDERED_YAML"' EXIT
    # OLLAMA_MODEL: the model every DAS agent uses (and the UI/ICD report), from .env (default qwen3.8:27b)
    # Missing keys fall back to defaults: `|| true` keeps grep's "no match"
    # exit status from stopping the script under `set -euo pipefail`.
    envval() { { grep -E "^$1=" "$DAS_DIR/.env" 2>/dev/null || true; } | tail -1 | cut -d= -f2- | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//'; }
    # A model exported in the shell wins over .env; say which one is used and why.
    ENV_MODEL="$(envval OLLAMA_MODEL)"
    if [ -n "${OLLAMA_MODEL:-}" ]; then
      MODEL_SRC="shell environment"
      [ -n "$ENV_MODEL" ] && [ "$ENV_MODEL" != "$OLLAMA_MODEL" ] && \
        echo "WARNING: OLLAMA_MODEL=$OLLAMA_MODEL from the shell overrides .env ($ENV_MODEL). Run 'unset OLLAMA_MODEL' to use .env."
    elif [ -n "$ENV_MODEL" ]; then OLLAMA_MODEL="$ENV_MODEL"; MODEL_SRC=".env"
    else OLLAMA_MODEL="qwen3.8:27b"; MODEL_SRC="default (not set in .env)"; fi
    # Login + resume settings from .env (src/k9_dow/api/auth.py, gates/hil_gateway.py)
    DAS_RESUME_MODE="$(envval DAS_RESUME_MODE)"; DAS_RESUME_MODE="${DAS_RESUME_MODE:-manual}"
    DAS_MAINTENANCE_MODE="$(envval DAS_MAINTENANCE_MODE)"; DAS_MAINTENANCE_MODE="${DAS_MAINTENANCE_MODE:-off}"
    DAS_ADMIN_USER="$(envval DAS_ADMIN_USER)"; DAS_ADMIN_USER="${DAS_ADMIN_USER:-admin}"
    DAS_ADMIN_PASSWORD="$(envval DAS_ADMIN_PASSWORD)"
    DAS_SESSION_SECRET="$(envval DAS_SESSION_SECRET)"
    GRADER_MODEL="$(envval GRADER_MODEL)"; GRADER_MODEL="${GRADER_MODEL:-deepseek-r1:32b}"
    OLLAMA_NUM_CTX="$(envval OLLAMA_NUM_CTX)"; OLLAMA_NUM_CTX="${OLLAMA_NUM_CTX:-32768}"
    OLLAMA_DISPLAY_NAME="$(envval OLLAMA_DISPLAY_NAME)"; OLLAMA_DISPLAY_NAME="${OLLAMA_DISPLAY_NAME:-powerAI-5090}"
    VECTORDB_PORT="$(envval VECTORDB_PORT)"; VECTORDB_PORT="${VECTORDB_PORT:-5433}"
    VECTORDB_PASSWORD="$(envval VECTORDB_PASSWORD)"
    [ -n "$VECTORDB_PASSWORD" ] || echo "Note: VECTORDB_PASSWORD not set in .env -- run '$0 vectors' first, or retrieval is recorded as unavailable."
    # OLLAMA_HOST from .env (or the shell), used as written. Only when it is unset or points at
    # localhost/127.0.0.1 -- which inside a container is the container itself -- use this host's IP.
    OLLAMA_HOST_CFG="${OLLAMA_HOST:-$(envval OLLAMA_HOST)}"
    case "$OLLAMA_HOST_CFG" in
      ""|*localhost*|*127.0.0.1*)
        OLLAMA_HOST="http://${PODMAN_HOST_IP}:11434"
        OLLAMA_SRC="this host's IP: .env OLLAMA_HOST is ${OLLAMA_HOST_CFG:-unset}, not reachable from a container" ;;
      *)
        OLLAMA_HOST="$OLLAMA_HOST_CFG"; OLLAMA_SRC=".env" ;;
    esac
    sed -e "s/<PODMAN_HOST_IP>/${PODMAN_HOST_IP}/g" -e "s|<OLLAMA_MODEL>|${OLLAMA_MODEL}|g" \
        -e "s|<POD_NAME>|${POD_NAME}|g" -e "s|<IMAGE>|${IMAGE}|g" -e "s|<HOST_PORT>|${HOST_PORT}|g" \
        -e "s|<DAS_INSTANCE>|${DAS_INSTANCE}|g" -e "s|<DAS_PUBLIC_URL>|${DAS_PUBLIC_URL}|g" \
        -e "s|<DAS_RESUME_MODE>|${DAS_RESUME_MODE}|g" -e "s|<DAS_MAINTENANCE_MODE>|${DAS_MAINTENANCE_MODE}|g" -e "s|<DAS_ADMIN_USER>|${DAS_ADMIN_USER}|g" \
        -e "s|<DAS_ADMIN_PASSWORD>|${DAS_ADMIN_PASSWORD}|g" -e "s|<DAS_SESSION_SECRET>|${DAS_SESSION_SECRET}|g" -e "s|<GRADER_MODEL>|${GRADER_MODEL}|g" -e "s|<OLLAMA_NUM_CTX>|${OLLAMA_NUM_CTX}|g" -e "s|<OLLAMA_HOST>|${OLLAMA_HOST}|g" -e "s|<OLLAMA_DISPLAY_NAME>|${OLLAMA_DISPLAY_NAME}|g" \
        -e "s|<VECTORDB_PORT>|${VECTORDB_PORT}|g" -e "s|<VECTORDB_PASSWORD>|${VECTORDB_PASSWORD}|g" \
      "$DAS_DIR/ubuntu/das-pod.yaml" > "$RENDERED_YAML"
    [ -n "$DAS_ADMIN_PASSWORD" ] || echo "Note: DAS_ADMIN_PASSWORD not set in .env -- no admin login (nobody can start the next stage in manual mode)."
    echo "Deploying pod: $POD_NAME (3 containers, port ${HOST_PORT}, data namespace '${DAS_INSTANCE:-none}', ${DAS_PUBLIC_URL}, host IP ${PODMAN_HOST_IP}, model ${OLLAMA_MODEL}, num_ctx ${OLLAMA_NUM_CTX}) ..."
    echo "Ollama: ${OLLAMA_HOST} (from ${OLLAMA_SRC})"
    echo "Model: ${OLLAMA_MODEL} (from ${MODEL_SRC})"
    case "${DAS_MAINTENANCE_MODE,,}" in 1|on|true|yes) echo "MAINTENANCE MODE ON: no runs start; Start Demo and Upload are greyed out (DAS_MAINTENANCE_MODE in .env)";; esac
    # The old instance-named pod holds the same port and consumer groups: remove it first.
    if [[ -n "$LEGACY_POD" ]] && sudo podman pod exists "$LEGACY_POD" 2>/dev/null; then
      echo "Removing old pod $LEGACY_POD (replaced by $POD_NAME; data unchanged) ..."
      sudo podman pod rm -f "$LEGACY_POD"
    fi
    sudo podman play kube "$RENDERED_YAML" --replace
    echo ""
    echo "Pod running. Containers:"
    sudo podman ps --filter "pod=$POD_NAME" --format "table {{.Names}}\t{{.Status}}\t{{.Command}}"
    echo ""
    HOST_IP=$(hostname -I | awk '{print $1}')
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo "  DAS — Defense Acquisition System"
    echo "  Web UI:  http://${HOST_IP}:${HOST_PORT}/   (public: ${DAS_PUBLIC_URL})"
    echo "  Health:  http://${HOST_IP}:${HOST_PORT}/health"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo ""
    echo "Logs:"
    echo "  sudo podman logs -f ${POD_NAME}-app-backend"
    echo "  sudo podman logs -f ${POD_NAME}-das-router"
    echo "  sudo podman logs -f ${POD_NAME}-das-orchestrator"
    ;;

  demo)
    ENV_FILE="$DAS_DIR/.env"
    [[ -f "$ENV_FILE" ]] || { echo "Error: $ENV_FILE not found."; exit 1; }
    PODMAN_HOST_IP="${PODMAN_HOST_IP:-$(hostname -I | awk '{print $1}')}"
    echo "Starting DAS in demo mode (app-backend only, no router/orchestrator) ..."
    sudo podman run -d --rm \
      --name das-demo \
      -p 8000:8000 \
      --add-host "rhel-host:${PODMAN_HOST_IP}" \
      --env-file "$ENV_FILE" \
      "$IMAGE" \
      uvicorn k9_dow.api.app:app --host 0.0.0.0 --port 8000 --log-level info
    HOST_IP=$(hostname -I | awk '{print $1}')
    echo ""
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo "  DAS — Demo Mode (static sample output)"
    echo "  Web UI:  http://${HOST_IP}:8000/"
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    echo ""
    echo "  Stop:  sudo podman stop das-demo"
    ;;

  down)
    echo "Stopping pod: $POD_NAME ..."
    sudo podman stop das-demo 2>/dev/null || true
    sudo podman pod rm -f "$POD_NAME" 2>/dev/null || true
    [[ -n "$LEGACY_POD" ]] && { sudo podman pod rm -f "$LEGACY_POD" 2>/dev/null || true; }
    echo "Pod stopped."
    ;;

  status)
    echo "=== Pod ==="
    sudo podman pod ps --filter "name=$POD_NAME"
    echo ""
    echo "=== Containers ==="
    sudo podman ps -a --filter "pod=$POD_NAME" \
      --format "table {{.Names}}\t{{.Status}}\t{{.RestartCount}}\t{{.Command}}"
    ;;

  logs)
    sudo podman logs -f "${POD_NAME}-app-backend"
    ;;

  logs-router)
    sudo podman logs -f "${POD_NAME}-das-router"
    ;;

  logs-orch)
    sudo podman logs -f "${POD_NAME}-das-orchestrator"
    ;;

  vectors)
    # The retriever's corpus lives in its own pgvector database, so the shared Postgres (routing
    # state, K9X HIL) needs no extension. Data persists in the named volume das-vectors-data.
    ENV_FILE="$DAS_DIR/.env"
    envval() { { grep -E "^$1=" "$ENV_FILE" 2>/dev/null || true; } | tail -1 | cut -d= -f2-; }
    VPORT="$(envval VECTORDB_PORT)"; VPORT="${VPORT:-5433}"
    VPW="$(envval VECTORDB_PASSWORD)"
    if [ -z "$VPW" ]; then
      VPW="$(openssl rand -hex 16)"
      printf '\nVECTORDB_PASSWORD=%s\n' "$VPW" >> "$ENV_FILE"
      echo "Generated VECTORDB_PASSWORD and added it to $ENV_FILE."
    fi
    if sudo podman container exists das-vectors 2>/dev/null; then
      sudo podman start das-vectors >/dev/null; echo "das-vectors already exists; started."
    else
      sudo podman run -d --name das-vectors --restart=always -p "${VPORT}:5432" \
        -e POSTGRES_PASSWORD="$VPW" -e POSTGRES_DB=dow_corpus \
        -v das-vectors-data:/var/lib/postgresql/data docker.io/pgvector/pgvector:0.8.0-pg16 >/dev/null
      echo "Started das-vectors (pgvector 0.8.0, Postgres 16) on port ${VPORT}."
    fi
    echo "Next: '$0 up' (so the pod gets the password), then '$0 seed'."
    ;;

  seed)
    # Embeds data/synthetic_corpus/ with nomic-embed-text through the pod's own settings.
    sudo podman exec "${POD_NAME}-das-orchestrator" python experiments/seed_synthetic_corpus.py
    ;;

  all)
    "$0" clone
    "$0" build
    "$0" secret
    "$0" up
    ;;

  help|*)
    echo "Usage: $0 <command>"
    echo ""
    echo "Commands:"
    echo "  clone        — pull latest on this repo"
    echo "  build        — build the Podman image ($IMAGE)"
    echo "  secret       — store passwords from .env as Podman secrets"
    echo "  up           — deploy $POD_NAME (3 containers)"
    echo "  down         — stop and remove the pod"
    echo "  status       — show pod and container status"
    echo "  logs         — tail app-backend logs"
    echo "  logs-router  — tail das-router logs"
    echo "  logs-orch    — tail das-orchestrator logs"
    echo "  all          — clone + build + secret + up in one step"
    ;;

esac
