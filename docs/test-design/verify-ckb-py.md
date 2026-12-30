# CKB-Py Integration Test Verification Handbook (`verify-ckb-py`)

This runbook defines the repeatable **Launch / Doctor / Drive / Evidence / Cleanup** workflow for running black-box CKB integration tests locally or in CI without relying on global ports, blanket `pkill`, or heavy 4-node 1100-block fixtures.

---

## 1. Launch

### 1.1 Prepare the CKB Binary

Choose **either** the standard repository `download/` layout **or** an environment-variable override (never commit binaries or machine-specific paths to git):

- **Option A — Standard `download/current/` layout** (used by `CkbNodeConfigPath.CURRENT_TEST`):
  ```bash
  # Download official release binaries configured in download.py
  python3 -m download

  # Or link/copy an already-built local binary into download/current/
  mkdir -p download/current
  ln -sf /path/to/your/ckb download/current/ckb
  ```
- **Option B — Environment override via `CKB_BIN_PATH`** (supported by `framework/light_fixture.py`):
  ```bash
  # Point to either the `ckb` executable or the directory containing `ckb`
  export CKB_BIN_PATH=/path/to/your/ckb
  ```

### 1.2 Launch an Isolated Dev Node & Readiness Criteria

Use `framework/light_fixture.py` (`light_dev_node` / `LightDevNode`) instead of hardcoding ports `8114`/`8115` or waiting for 1100 blocks. When used inside a pytest `yield` fixture, pass pytest's `request` fixture so real test assertion failures trigger automatic log archiving:

```python
import pytest
from framework.light_fixture import LightNodeOptions, light_dev_node


@pytest.fixture(scope="module")
def dev_node(request):
    options = LightNodeOptions(name="smoke", premine_blocks=15)
    with light_dev_node(options=options, keep_logs_on_error=True, request=request) as node:
        yield node
```

**Readiness & safety guarantees** enforced automatically by `LightDevNode.start()`:
1. Isolated workspace created under `tmp/light_dev/<name>_<rpc_port>_<uid>/` (unique per-instance suffix + `_owns_node_dir` guard so a failed contender never deletes another node's directory) with dynamically allocated free `rpc_port` and `p2p_port` (retrying up to `max_bind_retries=3` on dynamic-port bind races; explicit port conflicts fail immediately with `PortInUseError`).
2. `ckb_config_overrides` RPC listen overrides (`ckb_rpc_listen_address`, or aliases `rpc_listen_address` / `listen_address`) synchronize `rpc_url`, client endpoint, and port checks automatically (conflicting overrides raise `ValueError`).
3. Child liveness (`proc.poll() is None`) and log-level-independent node ownership (OS-level `lsof` PID-to-port check, falling back to `data/network/secret_key` + `node.log`, plus P2P port match in `local_node_info` when `Net` RPC is enabled) are verified before any RPC probe or mining runs—working even under `ckb_logger_filter = "warn"` and preventing accidental connection to a foreign node.
4. Any exception or interrupt (`BaseException`, including `KeyboardInterrupt` / `SystemExit`) during `start()` immediately terminates the child process, closes log handles, and cleans only this instance's owned `tmp/light_dev/...` directory before re-raising.
5. Chain tip reaches `premine_blocks` (default `15`, satisfying dev `cellbase_maturity`) and indexer tip (`get_indexer_tip`) catches up when `wait_indexer=True`.

---

## 2. Doctor

Run this single read-only command from the repository root to verify the local toolchain, binary resolution, port availability, and design matrix integrity before running tests:

```bash
python3 - <<'PY'
import os, shutil, socket, subprocess, sys
from pathlib import Path

root = Path.cwd()
print("repo_root :", root)
print("python    :", sys.version.split()[0], f"({sys.executable})")

for tool in ("pytest", "black", "pylint"):
    path = shutil.which(tool)
    print(f"{tool:<10}: {path or 'MISSING'}")

bin_env = os.getenv("CKB_BIN_PATH")
candidates = [Path(bin_env)] if bin_env else [root / "download/current/ckb"]
ckb_bin = next((p / "ckb" if p.is_dir() else p for p in candidates if p.exists()), None)
if ckb_bin and ckb_bin.is_file():
    ver = subprocess.check_output([str(ckb_bin), "--version"], text=True).strip()
    print("ckb       :", ver)
else:
    print("ckb       : MISSING (set CKB_BIN_PATH or populate download/current/ckb)")

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print("free_port :", sock.getsockname()[1])
PY
python3 scripts/check_test_design_matrix.py --strict
```

> **Note on `.pylintrc`:** `.pylintrc` enforces `max-line-length=100` and `max-args=5`. If `pylint_django` is not installed in your local environment, run `pylint --rcfile=.pylintrc --disable=bad-plugin-value <files>`.

---

## 3. Drive

All test tiers and coverage markers are registered in `pytest.ini` so marker filters run with zero unknown-marker warnings.

### 3.1 Explicit Atomic Test Point Coverage Annotations

For the **static ID inventory** only, to map tests back to `docs/test-design/` atomic IDs cleanly (without counting ordinary string constants, arbitrary `.atomic_ids(...)` method calls, or legacy comments), annotate tests using **either**:
- Pytest decorator on a test function or class: `@pytest.mark.atomic_ids("GT-IN-01", "GT-IN-02")` (or `from pytest import mark; @mark.atomic_ids(...)`)
- Structured Python comment: `# atomic-ids: GT-IN-01, GT-IN-02`

`scripts/check_test_design_matrix.py --strict` parses only these two explicit forms (via `ast` `decorator_list` and `tokenize` `COMMENT` tokens) and validates them against `docs/test-design/{rpc,domains}/*.md` even when 0 IDs are defined.

<a id="case-links"></a>

#### Executable V2 case links

Run `PYTHON=python3.12 make test-v2-matrix` from the repository root with the test
dependencies installed. No node is started. The first stage checks the inventory;
`--require-full-coverage` means **at least one annotation per ID**. It cannot tell
that another test of the same point lost its marker. The second stage runs a full
six-domain pytest collection with `scripts.check_atomic_cases`.

- In the **definition row** of each RPC card, link every contributing test, including
  auxiliary fixtures. Example: `- [x]` followed by
  `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_01_malformed_json_and_utf8`
  `[truncated_json]` `[empty_body]` `[invalid_utf8]` → `http_resp.status_code == 200` + `assert_jsonrpc_error(-32700)`.
  Use backticks as in the cards. Append each suffix separately to the base nodeid;
  a class name belongs in the base. Group only branches with the same checks. Use
  `<br>` between links. A check is an assert predicate (Python AST spelling), a
  reachable assertion helper, or `assert_jsonrpc_error(code)` naming its code argument.
- In Python, put one `# TEST-MAP: GT-IN-01` per ID above the outermost decorator and
  repeat the same atomic IDs in `@pytest.mark.atomic_ids(...)`. Do not attach the
  union of unrelated parameters to every branch. Split tests if the IDs differ.
  Invariants (`INV-*`) and fixture groups are not point IDs. Only framework-only
  `test_unit_*` checks marked `foundation` may have no point. A helper call is not a test node.
- The checkbox records an **association**, not a passing result. The gate compares
  both directions and checks the named predicates/calls against the test and local
  helpers. Static lookup cannot establish branch execution, oracle independence or
  protocol effects. For each changed branch run the linked nodeid on real CKB,
  inspect the observed effect and record unobservable subcases as gaps, not passes.

### 3.2 By Tier Marker (`L0` / `L1` / `L2` / `foundation`)

```bash
# L0 fast smoke suite (PR & local sanity)
python3 -m pytest -m l0_smoke -v --durations=10

# Framework foundation verification (unit + real CKB single-node smoke)
python3 -m pytest -m foundation -v --durations=10 test_cases/rpc/test_framework_foundation.py

# L1 core black-box functional & boundary suite
python3 -m pytest -m l1_core -v --durations=10

# L2 full matrix, stress, and long-running suite
python3 -m pytest -m l2_full -v --durations=10
```

### 3.3 By Domain Marker

```bash
python3 -m pytest -m domain_chain -v --durations=10
python3 -m pytest -m domain_tx_pool -v --durations=10
python3 -m pytest -m domain_indexer -v --durations=10
python3 -m pytest -m domain_p2p -v --durations=10
python3 -m pytest -m domain_subscription -v --durations=10
```

### 3.4 Targeted File / Parametrized Case Execution

```bash
# Run a single file without HTML report overhead during rapid iteration
python3 -m pytest -o addopts="" -v test_cases/rpc/test_framework_foundation.py

# Filter a specific parametrized boundary case by ID
python3 -m pytest -v -k "call_raw or invalid_h256" test_cases/rpc/test_framework_foundation.py
```

### 3.5 Code Quality & Design Matrix Gates

```bash
black --check framework/ scripts/ test_cases/rpc/test_framework_foundation.py
pylint --rcfile=.pylintrc --errors-only framework/rpc.py framework/boundary_cases.py framework/light_fixture.py scripts/check_test_design_matrix.py test_cases/rpc/test_framework_foundation.py
python3 scripts/check_test_design_matrix.py --strict
```

---

## 4. Evidence

### 4.1 Failure Logs & Artifacts

- **Lightweight fixture failure backup**: `test_cases/conftest.py` records per-item/session test failure status in `pytest_runtest_makereport`, and `light_dev_node(..., keep_logs_on_error=True, request=request)` monitors both raised exceptions and `request.session.testsfailed`. When any test using the fixture fails, `node.log`, `ckb.toml`, `ckb-miner.toml`, and `dev.toml` are archived automatically to:
  ```text
  report/light_dev_failures/<name>_<YYYYMMDD_HHMMSS>/
  ```
- **Resilient teardown**: Archiving errors (e.g., read-only or blocked `report/` directory) log a diagnostic via `logging` (never `warnings.warn`, so `-W error` stays safe) and **never** mask the original test exception or skip cleaning `tmp/light_dev/...`.
- **Pytest HTML report**: Generated by default at `report/report.html` (via `pytest.ini` `addopts`).
- **Timing breakdown**: Always pass `--durations=10` when capturing PR verification output so fixture setup/teardown and test execution times are explicitly visible (`explain-the-number`).

### 4.2 PR Acceptance Checklist

Every PR touching `framework/`, `scripts/`, or `test_cases/` should include:
1. Exact CKB binary version (`ckb --version`).
2. `black --check` pass output on all modified/added Python files.
3. `pylint` (0 errors, respecting `.pylintrc` `max-line-length=100`, `max-args=5`) pass output.
4. `make test-v2-matrix` output (both the static inventory and collected case links, exit `0`).
5. `pytest -v --durations=10 ...` pass output with exact wall-clock runtime.
6. Clean `git status` (no binaries, no `tmp/`, no `report/`, no `.DS_Store` or `._*` files).

---

## 5. Cleanup

`LightDevNode.stop()` terminates **only** its own spawned PID (`SIGTERM`, then `SIGKILL` after 10s), closes log file handles, and removes only its own self-created `tmp/light_dev/<name>_<rpc_port>_<uid>/` directory while preserving `report/`.

If an interrupted run leaves an orphan test node behind, clean up **surgically** (never run blanket `pkill ckb`, which could terminate unrelated nodes):

```bash
# 1. Inspect listening CKB processes and identify the exact test port/PID
lsof -nP -iTCP -sTCP:LISTEN | grep ckb

# 2. Terminate only the specific test node listening on <RPC_PORT>
kill -TERM $(lsof -tiTCP:<RPC_PORT> -sTCP:LISTEN)

# 3. Remove only temporary node runtime directories (keeps report/ evidence intact)
rm -rf tmp/light_dev
```
