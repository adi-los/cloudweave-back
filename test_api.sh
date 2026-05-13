#!/usr/bin/env bash
# =============================================================================
# Procia Cloud — API Test Suite
# Tests every backend endpoint using a real kubeconfig so k8s calls work.
#
# Usage:
#   ./test_api.sh                              # localhost:8000, reads .env kubeconfig
#   ./test_api.sh http://host:8000             # custom base URL
#   KUBECONFIG_PATH=/my/kubeconfig ./test_api.sh
# =============================================================================

BASE_URL="${1:-http://localhost:8000}"
API="$BASE_URL/api"

# Load KUBECONFIG_PATH from .env if not set in environment
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ -z "$KUBECONFIG_PATH" ]] && [[ -f "$SCRIPT_DIR/.env" ]]; then
  KUBECONFIG_PATH=$(grep -E '^DEFAULT_KUBECONFIG=' "$SCRIPT_DIR/.env" | cut -d= -f2 | tr -d ' ')
fi
# Fallback to default
KUBECONFIG_PATH="${KUBECONFIG_PATH:-$HOME/.kube/config}"

# ── colours ───────────────────────────────────────────────────────────────────
GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m';  BOLD='\033[1m';   RESET='\033[0m'

PASS=0; FAIL=0; SKIP=0

pass()    { echo -e "  ${GREEN}✓${RESET} $1"; ((PASS++)); }
fail()    { echo -e "  ${RED}✗${RESET} $1"; ((FAIL++)); }
skip()    { echo -e "  ${YELLOW}⊘${RESET} $1 (skipped)"; ((SKIP++)); }
section() { echo -e "\n${BOLD}${CYAN}── $1 ──${RESET}"; }

# check <label> <expected_code> <method> <url> [extra_curl_args...]
check() {
  local label="$1" expected="$2" method="$3" url="$4"
  shift 4
  local resp
  resp=$(curl -s -o /tmp/api_resp.json -w "%{http_code}" \
    -X "$method" "$url" \
    -H "Content-Type: application/json" \
    "$@")
  if [[ "$resp" == "$expected" ]]; then
    pass "$label → HTTP $resp"
  else
    fail "$label → expected HTTP $expected, got HTTP $resp"
    local body
    body=$(cat /tmp/api_resp.json 2>/dev/null | head -c 300)
    [[ -n "$body" ]] && echo -e "       ${YELLOW}$body${RESET}"
  fi
}

# ── wait for server ───────────────────────────────────────────────────────────
echo -e "${BOLD}Procia Cloud API Test Suite${RESET}"
echo -e "Target    : ${CYAN}$BASE_URL${RESET}"
echo -e "Kubeconfig: ${CYAN}$KUBECONFIG_PATH${RESET}"
echo -n "Waiting for server..."
for i in $(seq 1 10); do
  if curl -sf "$BASE_URL/health" > /dev/null 2>&1; then
    echo -e " ${GREEN}ready${RESET}"; break
  fi
  sleep 1
  if [[ $i == 10 ]]; then
    echo -e " ${RED}unreachable — aborting${RESET}"; exit 1
  fi
done

# Check kubeconfig exists
if [[ ! -f "$KUBECONFIG_PATH" ]]; then
  echo -e "${YELLOW}Warning: kubeconfig not found at $KUBECONFIG_PATH${RESET}"
  echo -e "${YELLOW}K8s-dependent tests will expect 503.${RESET}"
  K8S_OK=false
else
  K8S_OK=true
fi

# =============================================================================
# 1 — HEALTH
# =============================================================================
section "Health"
check "GET /health"   200 GET "$BASE_URL/health"
check "GET /"         200 GET "$BASE_URL/"

# =============================================================================
# 2 — SCENARIOS
# =============================================================================
section "Scenarios"

KUBECONFIG_CONTENT='apiVersion: v1\nclusters: []\ncontexts: []\nkind: Config\npreferences: {}\nusers: []'
check "POST /scenarios/validate-kubeconfig (empty)" 200 POST \
  "$API/scenarios/validate-kubeconfig" \
  -d "{\"kubeconfig_content\": \"$KUBECONFIG_CONTENT\"}"

if [[ "$K8S_OK" == true ]]; then
  KC_CONTENT=$(python3 -c "import json; print(json.dumps(open('$KUBECONFIG_PATH').read()))")
  check "POST /scenarios/validate-kubeconfig (real)" 200 POST \
    "$API/scenarios/validate-kubeconfig" \
    -d "{\"kubeconfig_content\": $KC_CONTENT}"
fi

check "POST /scenarios/validate-token (missing fields)" 422 POST \
  "$API/scenarios/validate-token" -d '{}'

check "POST /scenarios/test (missing access_method)" 422 POST \
  "$API/scenarios/test" -d '{}'

# =============================================================================
# 3 — CLUSTERS — register using kubeconfig_path
# =============================================================================
section "Clusters — register"

# Register with kubeconfig_path (real cluster)
if [[ "$K8S_OK" == true ]]; then
  PAYLOAD=$(python3 -c "
import json
print(json.dumps({
  'name': 'test-cluster',
  'access_method': 'kubeconfig_path',
  'kubeconfig_path': '$KUBECONFIG_PATH',
  'prometheus_url': 'http://prometheus:9090',
  'provider': 'self-hosted',
  'tags': {'env': 'test'}
}))
")
else
  PAYLOAD=$(python3 -c "
import json
print(json.dumps({
  'name': 'test-cluster',
  'access_method': 'kubeconfig_content',
  'kubeconfig_content': 'apiVersion: v1\nclusters: []\ncontexts: []\nkind: Config\npreferences: {}\nusers: []\n',
  'provider': 'self-hosted',
  'tags': {'env': 'test'}
}))
")
fi

REGISTER_RESP=$(curl -s -X POST "$API/clusters" \
  -H "Content-Type: application/json" \
  -d "$PAYLOAD")

CID=$(echo "$REGISTER_RESP" | python3 -c \
  "import sys,json; d=json.load(sys.stdin); print(d.get('id',''))" 2>/dev/null)

if [[ -n "$CID" && "$CID" != "null" ]]; then
  pass "POST /clusters → registered (id=$CID)"
else
  fail "POST /clusters → registration failed: $(echo "$REGISTER_RESP" | head -c 200)"
  CID=$(curl -s "$API/clusters" | python3 -c \
    "import sys,json; c=json.load(sys.stdin); print(c[0]['id'] if c else '')" 2>/dev/null)
fi

check "POST /clusters (duplicate name)" 409 POST "$API/clusters" \
  -H "Content-Type: application/json" \
  -d "$PAYLOAD"

check "POST /clusters (missing credential)" 422 POST "$API/clusters" \
  -H "Content-Type: application/json" \
  -d '{"name":"bad","access_method":"kubeconfig_content"}'

# =============================================================================
# 4 — CLUSTERS — read / update
# =============================================================================
section "Clusters — read / update"

check "GET /clusters"                200 GET "$API/clusters"
check "GET /clusters/:id"            200 GET "$API/clusters/$CID"
check "GET /clusters/nonexistent"    404 GET "$API/clusters/does-not-exist"
check "PATCH /clusters/:id"          200 PATCH "$API/clusters/$CID" \
  -d '{"display_name":"Test Renamed","prometheus_url":"http://prom:9090"}'

if [[ "$K8S_OK" == true ]]; then
  check "POST /clusters/:id/healthcheck" 200 POST "$API/clusters/$CID/healthcheck"
  check "GET /clusters/:id/version"      200 GET  "$API/clusters/$CID/version"
else
  check "POST /clusters/:id/healthcheck" 503 POST "$API/clusters/$CID/healthcheck"
  check "GET /clusters/:id/version"      503 GET  "$API/clusters/$CID/version"
fi

# =============================================================================
# 5 — NAMESPACES
# =============================================================================
section "Namespaces"
if [[ "$K8S_OK" == true ]]; then
  check "GET /clusters/:id/namespaces"              200 GET    "$API/clusters/$CID/namespaces"
  check "POST /clusters/:id/namespaces"             200 POST   "$API/clusters/$CID/namespaces" \
    -d '{"name":"infapilot-test"}'
  check "DELETE /clusters/:id/namespaces/:name"     200 DELETE "$API/clusters/$CID/namespaces/infapilot-test"
else
  check "GET /clusters/:id/namespaces"              503 GET    "$API/clusters/$CID/namespaces"
  check "POST /clusters/:id/namespaces"             503 POST   "$API/clusters/$CID/namespaces" \
    -d '{"name":"infapilot-test"}'
  check "DELETE /clusters/:id/namespaces/:name"     503 DELETE "$API/clusters/$CID/namespaces/infapilot-test"
fi

# =============================================================================
# 6 — NODES
# =============================================================================
section "Nodes"

# Resolve first node name if possible
NODE_NAME=""
if [[ "$K8S_OK" == true ]]; then
  NODE_NAME=$(curl -s "$API/clusters/$CID/nodes" | python3 -c \
    "import sys,json; n=json.load(sys.stdin); print(n[0]['name'] if n else '')" 2>/dev/null)
fi

if [[ "$K8S_OK" == true ]]; then
  check "GET /clusters/:id/nodes"                       200 GET  "$API/clusters/$CID/nodes"
  check "GET /clusters/:id/nodes/metrics"               200 GET  "$API/clusters/$CID/nodes/metrics"
  [[ -n "$NODE_NAME" ]] && \
    check "GET /clusters/:id/nodes/:name"               200 GET  "$API/clusters/$CID/nodes/$NODE_NAME" || \
    skip  "GET /clusters/:id/nodes/:name (no node found)"
  [[ -n "$NODE_NAME" ]] && \
    check "POST /clusters/:id/nodes/:name/cordon"       200 POST "$API/clusters/$CID/nodes/$NODE_NAME/cordon" || \
    skip  "POST cordon"
  [[ -n "$NODE_NAME" ]] && \
    check "POST /clusters/:id/nodes/:name/uncordon"     200 POST "$API/clusters/$CID/nodes/$NODE_NAME/uncordon" || \
    skip  "POST uncordon"
else
  check "GET /clusters/:id/nodes"                       503 GET  "$API/clusters/$CID/nodes"
  check "GET /clusters/:id/nodes/metrics"               503 GET  "$API/clusters/$CID/nodes/metrics"
  check "GET /clusters/:id/nodes/:name"                 503 GET  "$API/clusters/$CID/nodes/node-1"
  check "POST /clusters/:id/nodes/:name/cordon"         503 POST "$API/clusters/$CID/nodes/node-1/cordon"
  check "POST /clusters/:id/nodes/:name/uncordon"       503 POST "$API/clusters/$CID/nodes/node-1/uncordon"
fi

# =============================================================================
# 7 — PODS
# =============================================================================
section "Pods"

# Get first pod ns/name for targeted tests
POD_NS=""; POD_NAME=""
if [[ "$K8S_OK" == true ]]; then
  POD_INFO=$(curl -s "$API/clusters/$CID/pods?namespace=kube-system" | python3 -c \
    "import sys,json; p=json.load(sys.stdin); print(p[0]['namespace']+' '+p[0]['name'] if p else '')" 2>/dev/null)
  POD_NS=$(echo "$POD_INFO" | cut -d' ' -f1)
  POD_NAME=$(echo "$POD_INFO" | cut -d' ' -f2)
fi

if [[ "$K8S_OK" == true ]]; then
  check "GET /clusters/:id/pods"                        200 GET "$API/clusters/$CID/pods"
  check "GET /clusters/:id/pods (ns filter)"            200 GET "$API/clusters/$CID/pods?namespace=kube-system"
  check "GET /clusters/:id/pods/metrics"                200 GET "$API/clusters/$CID/pods/metrics"
  [[ -n "$POD_NAME" ]] && \
    check "GET /clusters/:id/pods/:ns/:name"            200 GET "$API/clusters/$CID/pods/$POD_NS/$POD_NAME" || \
    skip  "GET /clusters/:id/pods/:ns/:name"
  [[ -n "$POD_NAME" ]] && \
    check "GET /clusters/:id/pods/:ns/:name/logs"       200 GET "$API/clusters/$CID/pods/$POD_NS/$POD_NAME/logs" || \
    skip  "GET /clusters/:id/pods/:ns/:name/logs"
else
  check "GET /clusters/:id/pods"                        503 GET "$API/clusters/$CID/pods"
  check "GET /clusters/:id/pods (ns filter)"            503 GET "$API/clusters/$CID/pods?namespace=kube-system"
  check "GET /clusters/:id/pods/metrics"                503 GET "$API/clusters/$CID/pods/metrics"
  check "GET /clusters/:id/pods/:ns/:name"              503 GET "$API/clusters/$CID/pods/default/mypod"
  check "GET /clusters/:id/pods/:ns/:name/logs"         503 GET "$API/clusters/$CID/pods/default/mypod/logs"
fi

# =============================================================================
# 8 — WORKLOADS
# =============================================================================
section "Workloads"

EXPECT=$([[ "$K8S_OK" == true ]] && echo 200 || echo 503)

check "GET /clusters/:id/deployments"  $EXPECT GET "$API/clusters/$CID/deployments"
check "GET /clusters/:id/statefulsets" $EXPECT GET "$API/clusters/$CID/statefulsets"
check "GET /clusters/:id/daemonsets"   $EXPECT GET "$API/clusters/$CID/daemonsets"
check "GET /clusters/:id/jobs"         $EXPECT GET "$API/clusters/$CID/jobs"
check "GET /clusters/:id/cronjobs"     $EXPECT GET "$API/clusters/$CID/cronjobs"

check "PUT /clusters/:id/deployments/:ns/:name/scale" \
  $([[ "$K8S_OK" == true ]] && echo 404 || echo 503) \
  PUT "$API/clusters/$CID/deployments/default/nonexistent/scale" \
  -d '{"replicas": 1}'

check "POST /clusters/:id/deployments/:ns/:name/restart" \
  $([[ "$K8S_OK" == true ]] && echo 404 || echo 503) \
  POST "$API/clusters/$CID/deployments/default/nonexistent/restart"

# =============================================================================
# 9 — RESOURCES
# =============================================================================
section "Resources"

check "GET /clusters/:id/services"     $EXPECT GET "$API/clusters/$CID/services"
check "GET /clusters/:id/configmaps"   $EXPECT GET "$API/clusters/$CID/configmaps"
check "GET /clusters/:id/secrets"      $EXPECT GET "$API/clusters/$CID/secrets"
check "GET /clusters/:id/pvcs"         $EXPECT GET "$API/clusters/$CID/pvcs"
check "GET /clusters/:id/storageclasses" $EXPECT GET "$API/clusters/$CID/storageclasses"

# =============================================================================
# 10 — METRICS
# =============================================================================
section "Metrics"
check "GET /clusters/:id/metrics/summary"     200 GET "$API/clusters/$CID/metrics/summary"
check "GET /clusters/:id/metrics/cpu-history" 200 GET "$API/clusters/$CID/metrics/cpu-history?minutes=60"
check "GET /clusters/:id/metrics/ram-history" 200 GET "$API/clusters/$CID/metrics/ram-history?minutes=60"
check "GET /clusters/:id/metrics/nodes"       $EXPECT GET "$API/clusters/$CID/metrics/nodes"
check "GET /clusters/:id/metrics/pods"        $EXPECT GET "$API/clusters/$CID/metrics/pods"
check "GET /clusters/:id/metrics/prometheus"  200 GET "$API/clusters/$CID/metrics/prometheus?query=up"

# =============================================================================
# 11 — HELM
# =============================================================================
section "Helm"
check "GET /clusters/:id/helm/releases" \
  $([[ "$K8S_OK" == true ]] && echo 200 || echo 503) \
  GET "$API/clusters/$CID/helm/releases"
check "GET /clusters/:id/helm/repos"   200 GET "$API/clusters/$CID/helm/repos"
check "GET /clusters/:id/helm/search"  200 GET "$API/clusters/$CID/helm/search?keyword=nginx"

# =============================================================================
# 12 — CLEANUP
# =============================================================================
section "Cleanup"
if [[ -n "$CID" ]]; then
  check "DELETE /clusters/:id"          200 DELETE "$API/clusters/$CID"
fi
check "DELETE /clusters/nonexistent"    404 DELETE "$API/clusters/does-not-exist"

# =============================================================================
# SUMMARY
# =============================================================================
TOTAL=$((PASS + FAIL + SKIP))
echo -e "\n${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "${BOLD}Results: $TOTAL tests${RESET}"
echo -e "  ${GREEN}Passed : $PASS${RESET}"
echo -e "  ${RED}Failed : $FAIL${RESET}"
echo -e "  ${YELLOW}Skipped: $SKIP${RESET}"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
[[ $FAIL -eq 0 ]] && echo -e "${GREEN}${BOLD}All tests passed!${RESET}" && exit 0
echo -e "${RED}${BOLD}$FAIL test(s) failed.${RESET}" && exit 1
