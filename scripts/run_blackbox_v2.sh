#!/usr/bin/env bash
set -euo pipefail

# Unified tiered runner for CKB Black-Box V2 test suites and static gates.
# Usage:
#   scripts/run_blackbox_v2.sh <command> [domain]
#
# Commands:
#   matrix            Validate test-design matrix & decisions.tsv with --strict --require-full-coverage
#   lint              Run black --check and pylint (10.00/10 gate) across all V2 code
#   foundation        Run framework & per-domain foundation suites
#   l0 [domain]       Run L0 Smoke suite across all 6 V2 domains (or a single domain)
#   l1 [domain]       Run L0 + L1 Core suite across all 6 V2 domains (or a single domain)
#   l2 [domain]       Run L0 + L1 + L2 Full suite across all 6 V2 domains (or a single domain)
#   legacy-decoupled  Run all 20 decoupled lightweight legacy suites (light_dev_node)
#   all               Run matrix -> lint -> foundation -> l2 -> legacy-decoupled sequentially
#
# Environment overrides (optional):
#   CKB_BIN_PATH      Path to ckb binary or directory containing ckb (passed through to pytest)
#   PYTHON            Python 3 executable (default: python3)
#   BLACK             black executable or invocation (default: black)
#   PYLINT            pylint executable (default: pylint)
#   PYTEST_ARGS       Extra arguments forwarded to pytest (e.g. "-o addopts= -k foo")

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

PYTHON_CMD="${PYTHON:-python3}"
BLACK_CMD="${BLACK:-black}"
PYLINT_CMD="${PYLINT:-pylint}"
EXTRA_PYTEST_ARGS=()
if [[ -n "${PYTEST_ARGS:-}" ]]; then
  # shellcheck disable=SC2206
  EXTRA_PYTEST_ARGS=(${PYTEST_ARGS})
fi

if [[ -n "${CKB_BIN_PATH:-}" ]]; then
  export CKB_BIN_PATH
fi

export PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"

V2_DOMAINS=(
  "test_cases/chain_v2"
  "test_cases/tx_pool_v2"
  "test_cases/indexer_v2"
  "test_cases/net_v2"
  "test_cases/subscription_v2"
  "test_cases/config_v2"
)

V2_FOUNDATION_FILES=(
  "test_cases/rpc/test_framework_foundation.py"
  "test_cases/framework/test_chain_foundation.py"
  "test_cases/framework/test_indexer_foundation.py"
  "test_cases/framework/test_net_foundation.py"
  "test_cases/framework/test_subscription_foundation.py"
)

V2_LINT_TARGETS=(
  "test_cases/chain_v2"
  "test_cases/tx_pool_v2"
  "test_cases/indexer_v2"
  "test_cases/net_v2"
  "test_cases/subscription_v2"
  "test_cases/config_v2"
  "test_cases/rpc/test_framework_foundation.py"
  "test_cases/framework/test_chain_foundation.py"
  "test_cases/framework/test_indexer_foundation.py"
  "test_cases/framework/test_net_foundation.py"
  "test_cases/framework/test_subscription_foundation.py"
  "framework/boundary_cases.py"
  "framework/light_fixture.py"
  "framework/chain_asserter.py"
  "framework/tx_pool_asserter.py"
  "framework/indexer_asserter.py"
  "framework/net_asserter.py"
  "framework/subscription_asserter.py"
  "framework/subscription_client.py"
  "framework/config_asserter.py"
  "framework/helper/chain_builder.py"
  "framework/helper/tx_pool_builder.py"
  "framework/helper/indexer_builder.py"
  "scripts/check_test_design_matrix.py"
  "scripts/check_atomic_cases.py"
)

LEGACY_DECOUPLED_FILES=(
  "test_cases/rpc/test_get_transaction.py"
  "test_cases/rpc/test_tx_pool_info.py"
  "test_cases/rpc/test_get_pool_tx_detail_info.py"
  "test_cases/rpc/test_get_consensus.py"
  "test_cases/rpc/test_get_deployments_info.py"
  "test_cases/rpc/test_generate_epochs.py"
  "test_cases/rpc/test_transaction_proof_indices.py"
  "test_cases/rpc/test_get_cells.py"
  "test_cases/rpc/test_get_cells_capacity.py"
  "test_cases/rpc/test_get_transactions.py"
  "test_cases/rpc/test_rich_indexer_prefix_boundary.py"
  "test_cases/config/test_listen_address.py"
  "test_cases/config/test_request_limit.py"
  "test_cases/feature/test_generate_epochs.py"
  "test_cases/feature/test_get_live_cell.py"
  "test_cases/replace_rpc/test_4309.py"
  "test_cases/replace_rpc/test_rpc.py"
  "test_cases/tx_pool_refactor/test_15_fee_estimator_user_behavior.py"
  "test_cases/tx_pool_refactor/test_16_relayer_retry_after_full_verify_queue.py"
  "test_cases/tx_pool_refactor/test_17_relay_backpressure_fail_fast.py"
)

usage() {
  cat <<'EOF'
Usage: scripts/run_blackbox_v2.sh <command> [domain]

Commands:
  matrix            Run check_test_design_matrix.py --strict --require-full-coverage
  lint              Run black --check and pylint across all V2 suites, frameworks, and scripts
  foundation        Run framework and domain foundation suites
  l0 [domain]       Run L0 Smoke tests across all 6 V2 domains (or one domain, e.g. chain_v2)
  l1 [domain]       Run L0 + L1 Core tests across all 6 V2 domains (or one domain)
  l2 [domain]       Run L0 + L1 + L2 Full tests across all 6 V2 domains (or one domain)
  legacy-decoupled  Run all 20 decoupled lightweight legacy test files
  all               Run matrix, lint, foundation, l2, and legacy-decoupled in sequence

Environment variables:
  CKB_BIN_PATH      Optional path to ckb binary or directory containing ckb
  PYTHON            Python executable (default: python3)
  BLACK             black command (default: black)
  PYLINT            pylint command (default: pylint)
  PYTEST_ARGS       Optional extra pytest CLI arguments
EOF
}

resolve_targets() {
  local domain_filter="${1:-}"
  if [[ -z "${domain_filter}" ]]; then
    printf '%s\n' "${V2_DOMAINS[@]}"
    return 0
  fi
  local candidate="${domain_filter}"
  if [[ "${candidate}" != test_cases/* ]]; then
    candidate="test_cases/${candidate}"
  fi
  local known
  for known in "${V2_DOMAINS[@]}"; do
    if [[ "${candidate}" == "${known}" ]]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  echo "[ERROR] Unknown V2 domain '${domain_filter}'. Expected one of: chain_v2, tx_pool_v2, indexer_v2, net_v2, subscription_v2, config_v2" >&2
  return 2
}

run_timed() {
  local label="$1"
  shift
  local start_ts end_ts elapsed rc=0
  start_ts="$(date +%s)"
  echo "============================================================"
  echo "[V2] Stage: ${label}"
  if [[ -n "${CKB_BIN_PATH:-}" ]]; then
    echo "[V2] CKB_BIN_PATH is set"
  fi
  echo "============================================================"
  "$@" || rc=$?
  end_ts="$(date +%s)"
  elapsed=$((end_ts - start_ts))
  echo "[V2] Stage '${label}' finished in ${elapsed}s (exit=${rc})"
  return "${rc}"
}

run_python() {
  # Allow PYTHON env var with optional wrapper words (e.g. "python3")
  local py_parts=()
  # shellcheck disable=SC2206
  py_parts=(${PYTHON_CMD})
  "${py_parts[@]}" "$@"
}

run_black() {
  local black_parts=()
  # shellcheck disable=SC2206
  black_parts=(${BLACK_CMD})
  "${black_parts[@]}" "$@"
}

run_pylint() {
  local pylint_parts=()
  # shellcheck disable=SC2206
  pylint_parts=(${PYLINT_CMD})
  "${pylint_parts[@]}" "$@"
}

cmd_matrix() {
  run_timed "matrix" run_python scripts/check_test_design_matrix.py --strict --require-full-coverage || return $?
  run_timed "atomic cases" run_python -m pytest -o addopts= --collect-only -qq -p scripts.check_atomic_cases "${V2_DOMAINS[@]}" || return $?
}

cmd_lint() {
  run_timed "lint:black" run_black --check "${V2_LINT_TARGETS[@]}" || return $?
  run_timed "lint:pylint" run_pylint --rcfile=.pylintrc --disable=bad-plugin-value "${V2_LINT_TARGETS[@]}" || return $?
}

cmd_foundation() {
  run_timed "foundation" run_python -m pytest -v --durations=10 ${EXTRA_PYTEST_ARGS[@]+"${EXTRA_PYTEST_ARGS[@]}"} "${V2_FOUNDATION_FILES[@]}" || return $?
}

cmd_tier() {
  local tier_name="$1"
  local marker_expr="$2"
  local domain_filter="${3:-}"
  local targets_raw
  targets_raw="$(resolve_targets "${domain_filter}")" || return $?
  local targets=()
  local line
  while IFS= read -r line; do
    if [[ -n "${line}" ]]; then
      targets+=("${line}")
    fi
  done <<< "${targets_raw}"
  if [[ "${#targets[@]}" -eq 0 ]]; then
    echo "[ERROR] No test targets resolved for domain '${domain_filter}'" >&2
    return 2
  fi
  local label="${tier_name}"
  if [[ -n "${domain_filter}" ]]; then
    label="${tier_name}:${domain_filter}"
  fi
  run_timed "${label}" run_python -m pytest -v --durations=10 -m "${marker_expr}" ${EXTRA_PYTEST_ARGS[@]+"${EXTRA_PYTEST_ARGS[@]}"} "${targets[@]}" || return $?
}

cmd_legacy_decoupled() {
  run_timed "legacy-decoupled" run_python -m pytest -v --durations=10 ${EXTRA_PYTEST_ARGS[@]+"${EXTRA_PYTEST_ARGS[@]}"} "${LEGACY_DECOUPLED_FILES[@]}" || return $?
}

cmd_all() {
  local stages=("matrix" "lint" "foundation" "l2" "legacy-decoupled")
  local stage_status=()
  local stage_elapsed=()
  local overall_rc=0
  local st s_start s_end rc

  for st in "${stages[@]}"; do
    s_start="$(date +%s)"
    rc=0
    case "${st}" in
      matrix) cmd_matrix || rc=$? ;;
      lint) cmd_lint || rc=$? ;;
      foundation) cmd_foundation || rc=$? ;;
      l2) cmd_tier "l2" "l0_smoke or l1_core or l2_full" || rc=$? ;;
      legacy-decoupled) cmd_legacy_decoupled || rc=$? ;;
    esac
    s_end="$(date +%s)"
    stage_elapsed+=("$((s_end - s_start))")
    stage_status+=("${rc}")
    if [[ "${rc}" -ne 0 ]]; then
      overall_rc="${rc}"
      break
    fi
  done

  echo "============================================================"
  echo "[V2] Tiered Run Summary"
  echo "============================================================"
  local i
  for i in "${!stage_status[@]}"; do
    local result_label="PASS"
    if [[ "${stage_status[$i]}" -ne 0 ]]; then
      result_label="FAIL (exit=${stage_status[$i]})"
    fi
    printf "  %-18s %-16s %ss\n" "${stages[$i]}" "${result_label}" "${stage_elapsed[$i]}"
  done
  return "${overall_rc}"
}

main() {
  if [[ $# -lt 1 ]]; then
    usage
    exit 2
  fi
  local subcmd="$1"
  shift
  case "${subcmd}" in
    -h|--help|help)
      usage
      ;;
    matrix)
      cmd_matrix
      ;;
    lint)
      cmd_lint
      ;;
    foundation)
      cmd_foundation
      ;;
    l0)
      cmd_tier "l0" "l0_smoke" "${1:-}"
      ;;
    l1)
      cmd_tier "l1" "l0_smoke or l1_core" "${1:-}"
      ;;
    l2)
      cmd_tier "l2" "l0_smoke or l1_core or l2_full" "${1:-}"
      ;;
    legacy-decoupled)
      cmd_legacy_decoupled
      ;;
    all)
      cmd_all
      ;;
    *)
      echo "[ERROR] Unknown command: ${subcmd}" >&2
      usage >&2
      exit 2
      ;;
  esac
}

main "$@"
