set shell := ["bash", "-cu"]

# Operator-specific paths and endpoints. Override per environment, e.g.:
#   COMPOSE_DIR=/srv/observability EXPORTER_URL=http://exporter.lan:9101/metrics just status
compose_dir := env_var_or_default("COMPOSE_DIR", "../observability")
service := env_var_or_default("EXPORTER_SERVICE", "android-adb-exporter")
test_image := env_var_or_default("TEST_IMAGE", "python:3.11-slim")
exporter_url := env_var_or_default("EXPORTER_URL", "http://127.0.0.1:9101/metrics")
loki_url := env_var_or_default("LOKI_URL", "http://127.0.0.1:3100")
loki_tenant := env_var_or_default("LOKI_TENANT_ID", "")

# Default: list available recipes.
default:
    @just --list

# Run the unit-test suite in a throwaway python container.
test:
    docker run --rm -v "$PWD:/app" -w /app {{test_image}} sh -c '\
        pip install -q pytest pycryptodome aiofiles "async_timeout>=5,<6" "adb-shell[async]>=0.4.4,<0.5" && \
        python -m pytest -v'

# Faster reruns: keep the prepared image around between calls.
test-cached:
    docker build -q -f - -t adb-exporter-test . <<EOF
    FROM {{test_image}}
    RUN pip install --no-cache-dir pytest pycryptodome aiofiles "async_timeout>=5,<6" "adb-shell[async]>=0.4.4,<0.5"
    EOF
    docker run --rm -v "$PWD:/app" -w /app adb-exporter-test python -m pytest -v

# Rebuild the container image and restart the running service via compose.
deploy:
    cd {{compose_dir}} && docker compose up -d --build {{service}}

# Tail the running container's logs.
logs:
    docker logs -f {{service}}

# Filter logs to drain/push/Loki lines only — handy after a deploy.
logs-drain:
    docker logs {{service}} 2>&1 | grep -iE 'drain|push|loki' | tail -30

# Print the drain-liveness metric and the most recent push lines.
status:
    @echo "=== drain liveness ==="
    @curl -fsS {{exporter_url}} | grep -E 'android_log_drain_last_success_timestamp|android_up' || echo "(metrics endpoint unreachable at {{exporter_url}})"
    @echo
    @echo "=== last drain log lines ==="
    @just logs-drain

# Verify Loki has streams from this exporter in the last 5 minutes.
# Pass tenant as positional arg or set LOKI_TENANT_ID. Multi-tenant Loki only.
verify-loki tenant=loki_tenant:
    @NOW=$(date +%s); START=$((NOW-300)); \
    HEADER=""; \
    if [ -n "{{tenant}}" ]; then HEADER="-H X-Scope-OrgID:{{tenant}}"; fi; \
    curl -sG '{{loki_url}}/loki/api/v1/label/device/values' $HEADER \
        --data-urlencode "start=${START}000000000" \
        --data-urlencode "end=${NOW}000000000"

# Safe-deploy gate: tests must pass before deploy.
ship: test deploy status
