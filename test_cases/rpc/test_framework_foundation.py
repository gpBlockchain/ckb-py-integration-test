# pylint: disable=too-many-lines
"""L0 smoke and foundation verification for the black-box test framework.

Covers:
1. Pure unit tests (no CKB binary required):
   - `framework/boundary_cases.py` pool integrity across all 7 CKB type classes
     (Uint32/64, H256, JsonBytes, Option<T>, Enum, Range, Vec<T>/Struct) + Bool
     and JSON-RPC 2.0 framing
   - `scripts/check_test_design_matrix.py` validation and `--strict` negative tests
     (0-def dangling check, malformed ID format, declared-total mismatch,
     no fake coverage from plain constants, multi-layer markdown, TSV & duplicates)
   - `RPCClient.call_raw` / `RPCClient.call_full` and assertion helpers
   - `LightDevNode` override validation, failure cleanup, and resilient archiving
2. Real CKB node smoke & safety tests (using `light_dev_node`, pre-mining 15 blocks):
   - `call_raw`: malformed JSON (`-32700`), invalid UTF-8 (HTTP 200 & `-32700`),
     HTTP `GET` (405), and JSON-RPC Batch requests
   - `call_full`: exact error message distinction for omitted `params`
     (`Missing required parameter`) vs `Params::Map` (`invalid type map`),
     valid `get_tip_block_number`, and valid `get_transaction`
   - Port contention refusal (never connects to or pre-mines a foreign node),
     RPC listen address override sync, and real pytest failure log archiving
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import Mock
import warnings

import pytest
import yaml

from framework.boundary_cases import (
    INVALID_BOOL_CASES,
    INVALID_ENUM_CASES,
    INVALID_H256_CASES,
    INVALID_JSON_BYTES_CASES,
    INVALID_OPTION_TYPE_CASES,
    INVALID_STRUCT_TYPE_CASES,
    INVALID_UINT32_CASES,
    INVALID_UINT64_CASES,
    INVALID_VEC_TYPE_CASES,
    JSONRPC_FRAME_CASES,
    OPTION_OMIT,
    RUST_PLUS_SIGN_UINT_CASES,
    VALID_H256_EDGE_CASES,
    make_jsonrpc_frame_cases,
    make_option_boundary_cases,
    make_option_trailing_param_cases,
    make_range_boundary_cases,
    make_struct_boundary_cases,
    make_vec_boundary_cases,
)
from framework.light_fixture import (
    ChildProcessExitedError,
    LightDevNode,
    LightNodeOptions,
    PortInUseError,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    light_dev_node,
    wait_rpc_ready,
)
from framework.rpc import RPCClient, UNSET
from framework.util import get_project_root

pytestmark = [pytest.mark.l0_smoke, pytest.mark.foundation]

MATRIX_SCRIPT = Path(get_project_root()) / "scripts" / "check_test_design_matrix.py"
VALID_H256_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
VALID_HEX_UINT_RE = re.compile(r"^0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)$")
VALID_JSON_BYTES_RE = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")


def _assert_unique_case_ids(cases):
    ids = [case[0] for case in cases]
    assert ids, "Boundary case pool must not be empty"
    assert len(ids) == len(set(ids)), f"Duplicate case IDs found: {ids}"


def _is_valid_uint(value, max_val):
    if not isinstance(value, str) or not VALID_HEX_UINT_RE.match(value):
        return False
    return int(value, 16) <= max_val


def _run_matrix(root_dir, strict=True, require_full_coverage=False):
    cmd = [sys.executable, str(MATRIX_SCRIPT), "--root", str(root_dir)]
    if strict:
        cmd.append("--strict")
    if require_full_coverage:
        cmd.append("--require-full-coverage")
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)


# ---------------------------------------------------------------------------
# 1. Pure unit tests (no CKB node needed)
# ---------------------------------------------------------------------------


def test_boundary_case_pools_integrity():
    _assert_unique_case_ids(JSONRPC_FRAME_CASES)
    _assert_unique_case_ids(VALID_H256_EDGE_CASES)
    _assert_unique_case_ids(INVALID_H256_CASES)
    _assert_unique_case_ids(INVALID_UINT32_CASES)
    _assert_unique_case_ids(INVALID_UINT64_CASES)
    _assert_unique_case_ids(INVALID_JSON_BYTES_CASES)
    _assert_unique_case_ids(INVALID_OPTION_TYPE_CASES)
    _assert_unique_case_ids(INVALID_VEC_TYPE_CASES)
    _assert_unique_case_ids(INVALID_STRUCT_TYPE_CASES)
    _assert_unique_case_ids(INVALID_BOOL_CASES)

    frame_ids = {case_id for case_id, _, _ in JSONRPC_FRAME_CASES}
    assert {
        "malformed_json",
        "invalid_utf8_bytes",
        "params_map",
        "params_scalar_int",
    }.issubset(frame_ids)
    assert make_jsonrpc_frame_cases("get_transaction")[0][1].endswith(
        '"get_transaction"'
    )

    # Valid H256 pool satisfies strict H256 regex; invalid pool contains zero valid H256s
    for _, h256 in VALID_H256_EDGE_CASES:
        assert VALID_H256_RE.match(h256), f"Invalid H256 in valid pool: {h256!r}"
    for case_id, bad_h256 in INVALID_H256_CASES:
        assert not (
            isinstance(bad_h256, str) and VALID_H256_RE.match(bad_h256)
        ), f"Valid H256 leaked into INVALID_H256_CASES[{case_id}]: {bad_h256!r}"

    h256_values = dict(INVALID_H256_CASES)
    assert len(h256_values["len_62_hex"]) == 64
    assert len(h256_values["len_63_hex"]) == 65
    assert len(h256_values["len_65_hex"]) == 67
    assert len(h256_values["len_66_hex"]) == 68
    assert len(h256_values["oversized_10kb"]) == 10242
    assert h256_values["only_0x"] == "0x"
    assert h256_values["empty_string"] == ""

    # Invalid Uint32 / Uint64 / JsonBytes / Bool pools contain zero valid values
    for case_id, bad_u32 in INVALID_UINT32_CASES:
        assert not _is_valid_uint(bad_u32, 0xFFFFFFFF), f"Valid u32 leaked: {case_id}"
    for case_id, bad_u64 in INVALID_UINT64_CASES:
        assert not _is_valid_uint(
            bad_u64, 0xFFFFFFFFFFFFFFFF
        ), f"Valid u64 leaked: {case_id}"
    assert dict(INVALID_UINT32_CASES)["overflow_u32_max_plus_1"] == "0x100000000"
    assert (
        dict(INVALID_UINT64_CASES)["overflow_u64_max_plus_1"] == "0x10000000000000000"
    )
    assert RUST_PLUS_SIGN_UINT_CASES == ["0x+1"]

    for case_id, bad_bytes in INVALID_JSON_BYTES_CASES:
        assert not (
            isinstance(bad_bytes, str) and VALID_JSON_BYTES_RE.match(bad_bytes)
        ), f"Valid JsonBytes leaked: {case_id}"
    for case_id, bad_bool in INVALID_BOOL_CASES:
        assert not isinstance(bad_bool, bool), f"Valid bool leaked: {case_id}"


def test_boundary_option_enum_and_range_factories():
    # Option<T>
    opt_cases = make_option_boundary_cases("0x2", invalid_value="0x3")
    _assert_unique_case_ids(opt_cases)
    opt_map = dict(opt_cases)
    assert opt_map["omitted"] is OPTION_OMIT
    assert opt_map["explicit_null"] is None
    assert opt_map["some_valid"] == "0x2"
    assert opt_map["some_invalid"] == "0x3"
    assert "wrong_type_dict" in opt_map

    trailing_cases = make_option_trailing_param_cases(["0x" + "0" * 64], "0x2", True)
    _assert_unique_case_ids(trailing_cases)
    trailing_map = dict(trailing_cases)
    assert len(trailing_map["omit_all_optionals"]) == 1
    assert trailing_map["null_then_trailing_some"][1:] == [None, True]
    assert len(trailing_map["extra_positional_arg"]) == 4

    # Enum
    enum_cases = INVALID_ENUM_CASES(["asc", "desc"])
    _assert_unique_case_ids(enum_cases)
    enum_values = [val for _, val in enum_cases]
    assert "ASC" in enum_values
    assert "" in enum_values
    assert None not in enum_values
    assert "asc" not in enum_values
    assert "desc" not in enum_values

    # Range
    range_cases = make_range_boundary_cases(10, 20)
    _assert_unique_case_ids(range_cases)
    range_map = dict(range_cases)
    assert range_map["zero_zero"] == ["0x0", "0x0"]
    assert range_map["equal_bounds"] == ["0xa", "0xa"]
    assert range_map["single_step"] == ["0xa", "0xb"]
    assert range_map["inverted_single_step"] == ["0xb", "0xa"]
    assert range_map["missing_second_element"] == ["0xa"]
    assert range_map["null_first_element"] == [None, "0x14"]


def test_boundary_vec_and_struct_factories():
    # Vec<T>
    vec_cases = make_vec_boundary_cases("0xaa", second_item="0xbb", oversized_len=16)
    _assert_unique_case_ids(vec_cases)
    vec_map = dict(vec_cases)
    assert isinstance(vec_map["empty_vec"], list) and not vec_map["empty_vec"]
    assert vec_map["single_item"] == ["0xaa"]
    assert vec_map["multi_items"] == ["0xaa", "0xbb"]
    assert vec_map["duplicate_items"] == ["0xaa", "0xaa"]
    assert len(vec_map["oversized_vec"]) == 16
    assert isinstance(vec_map["wrong_type_dict"], dict)

    # Struct
    sample_struct = {"tx_hash": "0x" + "0" * 64, "index": "0x0"}
    struct_cases = make_struct_boundary_cases(sample_struct)
    _assert_unique_case_ids(struct_cases)
    struct_map = dict(struct_cases)
    assert (
        isinstance(struct_map["empty_object"], dict) and not struct_map["empty_object"]
    )
    assert struct_map["missing_tx_hash"] == {"index": "0x0"}
    assert struct_map["null_index"] == {"tx_hash": "0x" + "0" * 64, "index": None}
    assert "__unknown_field__" in struct_map["extra_unknown_key"]
    assert isinstance(struct_map["invalid_field_tx_hash"]["tx_hash"], int)
    assert isinstance(struct_map["wrong_type_list"], list)


def test_call_full_omits_params_when_unset(monkeypatch):
    fake_resp = Mock()
    fake_resp.raise_for_status = Mock()
    fake_resp.json = Mock(return_value={"jsonrpc": "2.0", "id": 7, "result": "0x0"})
    request_mock = Mock(return_value=fake_resp)
    monkeypatch.setattr("framework.rpc.requests.request", request_mock)

    client = RPCClient("http://127.0.0.1:9999")
    result = client.call_full("get_tip_block_number", params=UNSET, req_id=7, timeout=3)

    assert assert_jsonrpc_result(result) == "0x0"
    sent_payload = json.loads(request_mock.call_args.kwargs["data"].decode("utf-8"))
    assert sent_payload == {
        "id": 7,
        "jsonrpc": "2.0",
        "method": "get_tip_block_number",
    }
    assert "params" not in sent_payload


def test_jsonrpc_assertion_helpers():
    err_resp = {
        "jsonrpc": "2.0",
        "id": 42,
        "error": {"code": -32602, "message": "Invalid params: bad hex", "data": None},
    }
    err = assert_jsonrpc_error(err_resp, -32602, msg_contains="invalid params")
    assert err["code"] == -32602
    assert assert_jsonrpc_result({"jsonrpc": "2.0", "id": 1, "result": None}) is None


def test_matrix_script_runs_cleanly_on_repo():
    proc = _run_matrix(Path(get_project_root()), strict=True)
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "Test Design Matrix Check" in proc.stdout
    assert "warnings (" not in proc.stdout
    assert "errors (" not in proc.stdout


def test_matrix_script_positive_and_annotation_rules(tmp_path):
    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    tests_dir = tmp_path / "test_cases"
    rpc_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    # Neg-1: 0 defined IDs + explicit test annotation -> --strict MUST fail (exit 1)
    (tests_dir / "test_zero_defs.py").write_text(
        "import pytest\n@pytest.mark.atomic_ids('GT-IN-99')\ndef test_x(): pass\n",
        encoding="utf-8",
    )
    zero_def_proc = _run_matrix(tmp_path, strict=True)
    assert zero_def_proc.returncode == 1
    assert "Dangling atomic ID 'GT-IN-99'" in zero_def_proc.stdout
    (tests_dir / "test_zero_defs.py").unlink()

    # Positive-1: valid 6-col TSV + nested markdown `**`INV-CHAIN-01`**` + explicit annotations
    (design_dir / "decisions.tsv").write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-23T00:00:00Z\tphase-0\tuse call_full\tkeep errors\tPR#21\tadopted\n",
        encoding="utf-8",
    )
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n"
        "| --- | --- |\n"
        "| **`INV-CHAIN-01`** | chain invariant |\n"
        "| `GT-IN-01` | valid hash (`INV-CHAIN-01`) |\n"
        "| **`GT-IN-02`** | valid verbosity |\n"
        "\n"
        "**覆盖率统计汇总（共 2 个原子测试点）**：\n",
        encoding="utf-8",
    )
    (tests_dir / "test_sample.py").write_text(
        "import pytest\n"
        "# atomic-ids: GT-IN-02\n"
        "@pytest.mark.atomic_ids('GT-IN-01')\n"
        "def test_ok():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    ok_proc = _run_matrix(tmp_path, strict=True)
    assert ok_proc.returncode == 0, ok_proc.stdout
    assert "2/2 (100.0%)" in ok_proc.stdout

    # Neg-2: Plain constant & arbitrary .atomic_ids() call MUST NOT count as coverage (0/2)
    (tests_dir / "test_sample.py").write_text(
        'EXAMPLE = "GT-IN-01"\n'
        "class Tags:\n"
        "    def atomic_ids(self, *args): return args\n"
        'FAKE_CALL = Tags().atomic_ids("GT-IN-01", "GT-IN-02")\n'
        "def test_plain(): pass\n",
        encoding="utf-8",
    )
    plain_proc = _run_matrix(tmp_path, strict=True)
    assert plain_proc.returncode == 0, plain_proc.stdout
    assert "0/2 (0.0%)" in plain_proc.stdout

    # Positive-2: `from pytest import mark` decorator on class + function counts
    (tests_dir / "test_sample.py").write_text(
        "from pytest import mark\n"
        "@mark.atomic_ids('GT-IN-01')\n"
        "class TestGroup:\n"
        "    @mark.atomic_ids('GT-IN-02')\n"
        "    def test_one(self): pass\n",
        encoding="utf-8",
    )
    alias_proc = _run_matrix(tmp_path, strict=True)
    assert alias_proc.returncode == 0, alias_proc.stdout
    assert "2/2 (100.0%)" in alias_proc.stdout


def test_matrix_script_rejects_format_count_tsv_and_duplicate_defects(tmp_path):
    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    tests_dir = tmp_path / "test_cases"
    rpc_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_sample.py").write_text(
        "def test_noop(): pass\n", encoding="utf-8"
    )

    # Malformed ID format in table cell, heading, and bullet -> exit 1
    for bad_md in (
        "| ID | Desc |\n| --- | --- |\n| `GT-IN-1` | bad digits |\n",
        "### GT-IN-1\nMalformed heading ID\n",
        "- **`GT-IN-1`**: malformed bullet ID\n",
    ):
        (rpc_dir / "sample.md").write_text(bad_md, encoding="utf-8")
        bad_fmt = _run_matrix(tmp_path, strict=True)
        assert bad_fmt.returncode == 1, bad_fmt.stdout
        assert "Invalid atomic ID format 'GT-IN-1'" in bad_fmt.stdout

    # Declared totals with bold unit & table total mismatches -> exit 1
    for bad_total_md in (
        "| ID | Desc |\n| --- | --- |\n| `GT-IN-01` | a |\n共 **999 个** 原子测试点\n",
        "| ID | Desc |\n| --- | --- |\n| `GT-IN-01` | a |\n| 合计 | **999** |\n",
    ):
        (rpc_dir / "sample.md").write_text(bad_total_md, encoding="utf-8")
        bad_total = _run_matrix(tmp_path, strict=True)
        assert bad_total.returncode == 1, bad_total.stdout
        assert "999" in bad_total.stdout

    # Section subtotal vs whole-doc total separation
    (rpc_dir / "sample.md").write_text(
        "## 2. Inputs\n"
        "> 共 **2 个** 原子测试点（`GT-IN-01` ~ `GT-IN-02`）。\n"
        "| `GT-IN-01` | a |\n| `GT-IN-02` | b |\n"
        "## 3. Outputs\n"
        "> 共 **1 个** 原子测试点（`GT-OUT-01` ~ `GT-OUT-01`）。\n"
        "| `GT-OUT-01` | c |\n"
        "**覆盖率统计汇总（共 3 个原子测试点）**：\n",
        encoding="utf-8",
    )
    assert _run_matrix(tmp_path, strict=True).returncode == 0

    (rpc_dir / "sample.md").write_text(
        "## 2. Inputs\n"
        "> 共 **99 个** 原子测试点（`GT-IN-01` ~ `GT-IN-02`）。\n"
        "| `GT-IN-01` | a |\n| `GT-IN-02` | b |\n",
        encoding="utf-8",
    )
    sec_bad = _run_matrix(tmp_path, strict=True)
    assert sec_bad.returncode == 1
    assert "Declared section count (99)" in sec_bad.stdout

    # Malformed decisions.tsv (5 cols) -> exit 1
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n| --- | --- |\n| `GT-IN-01` | only one |\n",
        encoding="utf-8",
    )
    (design_dir / "decisions.tsv").write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-23T00:00:00Z\tphase-0\tmissing\tonly5\tcols\n",
        encoding="utf-8",
    )
    bad_tsv = _run_matrix(tmp_path, strict=False)
    assert bad_tsv.returncode == 1
    assert "expected 6 columns" in bad_tsv.stdout

    # Duplicate definition + dangling explicit annotation -> exit 1
    (design_dir / "decisions.tsv").write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-23T00:00:00Z\tphase-0\tok\tok\tok\tadopted\n",
        encoding="utf-8",
    )
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n| --- | --- |\n"
        "| `GT-IN-01` | first |\n"
        "| `GT-IN-01` | duplicate |\n",
        encoding="utf-8",
    )
    (tests_dir / "test_sample.py").write_text(
        "# atomic-ids: GT-IN-01, STX-OUT-99\n",
        encoding="utf-8",
    )
    bad_dup = _run_matrix(tmp_path, strict=True)
    assert bad_dup.returncode == 1
    assert "Duplicate atomic ID definition 'GT-IN-01'" in bad_dup.stdout
    assert "Dangling atomic ID 'STX-OUT-99'" in bad_dup.stdout


def test_matrix_script_domain_rollup_validation(tmp_path):
    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    domains_dir = design_dir / "domains"
    tests_dir = tmp_path / "test_cases"
    rpc_dir.mkdir(parents=True)
    domains_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    (rpc_dir / "alpha.md").write_text(
        "| ID | Desc |\n| --- | --- |\n"
        "| `ALP-IN-01` | a1 |\n| `ALP-IN-02` | a2 |\n"
        "**覆盖率统计汇总（共 2 个原子测试点）**：\n",
        encoding="utf-8",
    )
    (rpc_dir / "beta.md").write_text(
        "| ID | Desc |\n| --- | --- |\n"
        "| `BET-OUT-01` | b1 |\n"
        "**覆盖率统计汇总（共 1 个原子测试点）**：\n",
        encoding="utf-8",
    )

    # 1. Valid domain rollup doc defining INV-POOL-01 and summing alpha (2) + beta (1) = 3
    (domains_dir / "pool.md").write_text(
        "# Domain Pool\n"
        "- [`alpha.md`](../rpc/alpha.md)\n"
        "- [`beta.md`](../rpc/beta.md)\n"
        "共 **3 个原子测试点**（`ALP-IN-01`, `BET-OUT-01`）。\n"
        "| **`INV-POOL-01`** | invariant |\n"
        "| **总计** | **3** |\n",
        encoding="utf-8",
    )
    ok_proc = _run_matrix(tmp_path, strict=True)
    assert ok_proc.returncode == 0, ok_proc.stdout
    assert "atomic IDs defined    : 3" in ok_proc.stdout

    # 2. Fake rollup count in domain doc -> MUST fail (exit 1)
    (domains_dir / "pool.md").write_text(
        "# Domain Pool\n"
        "- [`alpha.md`](../rpc/alpha.md)\n"
        "- [`beta.md`](../rpc/beta.md)\n"
        "共 **999 个原子测试点**。\n"
        "| **总计** | **999** |\n",
        encoding="utf-8",
    )
    bad_rollup = _run_matrix(tmp_path, strict=True)
    assert bad_rollup.returncode == 1
    assert "actual rollup count (3)" in bad_rollup.stdout

    # 3. Missing referenced RPC doc link in domain doc -> MUST fail (exit 1)
    (domains_dir / "pool.md").write_text(
        "# Domain Pool\n"
        "- [`missing.md`](../rpc/missing.md)\n"
        "共 **0 个原子测试点**。\n",
        encoding="utf-8",
    )
    missing_link = _run_matrix(tmp_path, strict=True)
    assert missing_link.returncode == 1
    assert "docs/test-design/rpc/missing.md" in missing_link.stdout

    # 4. Unlinked domain doc claiming fake count -> MUST fail (exit 1)
    (domains_dir / "pool.md").write_text(
        "# Domain Pool\n共 **5 个原子测试点**。\n",
        encoding="utf-8",
    )
    unlinked_fake = _run_matrix(tmp_path, strict=True)
    assert unlinked_fake.returncode == 1
    assert "actual rollup count (0)" in unlinked_fake.stdout


def test_matrix_script_require_full_coverage_gate(tmp_path):
    # 0. Repository itself passes --strict --require-full-coverage at 100.0%
    repo_proc = _run_matrix(
        Path(get_project_root()), strict=True, require_full_coverage=True
    )
    assert repo_proc.returncode == 0, repo_proc.stdout
    assert "100.0%" in repo_proc.stdout

    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    tests_dir = tmp_path / "test_cases"
    rpc_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    decisions_file = design_dir / "decisions.tsv"
    decisions_file.write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-24T00:00:00Z\tphase-f2\tgate\tno blind spot\tPR\tadopted\n",
        encoding="utf-8",
    )

    # 1. Zero defined IDs under --require-full-coverage -> exit 1
    zero_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert zero_proc.returncode == 1, zero_proc.stdout
    assert "0 atomic IDs defined" in zero_proc.stdout

    # 2. Full 2/2 coverage + valid decisions.tsv -> exit 0
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n"
        "| --- | --- |\n"
        "| `GT-IN-01` | first |\n"
        "| `GT-IN-02` | second |\n"
        "**覆盖率统计汇总（共 2 个原子测试点）**：\n",
        encoding="utf-8",
    )
    test_file = tests_dir / "test_sample.py"
    test_file.write_text(
        "import pytest\n"
        "@pytest.mark.atomic_ids('GT-IN-01', 'GT-IN-02')\n"
        "def test_all(): pass\n",
        encoding="utf-8",
    )
    full_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert full_proc.returncode == 0, full_proc.stdout
    assert "2/2 (100.0%)" in full_proc.stdout

    # 3. Drop the sole coverage mark for GT-IN-02:
    #    --strict alone stays backward-compatible (exit 0),
    #    --require-full-coverage MUST fail (exit 1)
    test_file.write_text(
        "import pytest\n"
        "@pytest.mark.atomic_ids('GT-IN-01')\n"
        "def test_partial(): pass\n",
        encoding="utf-8",
    )
    compat_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=False)
    assert compat_proc.returncode == 0, compat_proc.stdout
    assert "1/2 (50.0%)" in compat_proc.stdout

    uncovered_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert uncovered_proc.returncode == 1, uncovered_proc.stdout
    assert "1/2 atomic ID(s) uncovered: GT-IN-02" in uncovered_proc.stdout

    # 4. Restore full coverage but delete decisions.tsv -> MUST fail (exit 1)
    test_file.write_text(
        "import pytest\n"
        "@pytest.mark.atomic_ids('GT-IN-01', 'GT-IN-02')\n"
        "def test_all(): pass\n",
        encoding="utf-8",
    )
    decisions_file.unlink()
    missing_ledger = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert missing_ledger.returncode == 1, missing_ledger.stdout
    assert "Missing required decisions ledger" in missing_ledger.stdout

    # 5. Header-only decisions.tsv (0 data rows):
    #    --strict alone stays backward-compatible (exit 0),
    #    --require-full-coverage MUST fail (exit 1)
    decisions_file.write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n",
        encoding="utf-8",
    )
    header_only_compat = _run_matrix(tmp_path, strict=True, require_full_coverage=False)
    assert header_only_compat.returncode == 0, header_only_compat.stdout
    header_only_strict = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert header_only_strict.returncode == 1, header_only_strict.stdout
    assert "Decisions ledger has 0 data rows" in header_only_strict.stdout


def test_matrix_collected_cases_require_each_branch_and_oracle(tmp_path):
    """1. 为同一点建立主场景与参数化辅助场景，确认完整映射通过。
    2. 移除辅助反标、错写参数或移除断言，确认旧门禁仍绿而新门禁拒绝。
    """
    # 1. 主场景和辅助场景共用 ID，辅助场景有两个独立分支。
    design = tmp_path / "docs" / "test-design"
    card = design / "rpc" / "sample.md"
    case = tmp_path / "test_cases" / "test_sample.py"
    card.parent.mkdir(parents=True)
    case.parent.mkdir()
    (design / "decisions.tsv").write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-30T00:00:00Z\tgate\tmap\tshared\ttest\tadopted\n",
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers = atomic_ids\n", encoding="utf-8"
    )
    prefix = "test_cases/test_sample.py::"
    row = (
        "| ID | Case |\n| --- | --- |\n"
        f"| `CMM-IN-17` | - [x] `{prefix}test_dummy` → `root == 1`<br>"
        f"- [x] `{prefix}test_eaglesong` `[1]` `[2]` → `nonce > 0` |\n"
    )
    mark = "# TEST-MAP: CMM-IN-17\n@pytest.mark.atomic_ids('CMM-IN-17')\n"
    main = (
        f"import pytest\n{mark}def test_dummy():\n    root = 1\n    assert root == 1\n"
    )
    aux = (
        "@pytest.mark.parametrize('nonce', [1, 2])\n"
        "def test_eaglesong(nonce):\n    assert nonce > 0\n"
    )

    # 2. 逐项变异；每次都保留主场景的 ID，让集合交集仍为 1/1。
    for doc, source, error in [
        (row, mark + aux, None),
        (row, aux, "unmarked V2 test"),
        (row, "@pytest.mark.foundation\n" + aux, "unmarked V2 test"),
        (row, mark.split("\n", 1)[1] + aux, "TEST-MAP"),
        (row.replace("[2]", "[3]"), mark + aux, "undocumented case"),
        (row, mark + aux.replace("assert nonce > 0", "pass"), "missing assertion"),
        (row, mark + aux + mark + "def helper(): pass\n", "unattached"),
        (
            row.replace("nonce > 0", "check_nonce"),
            mark
            + aux.replace(
                "assert nonce > 0", "check_nonce(nonce)\ndef check_nonce(nonce): pass"
            ),
            "missing assertion",
        ),
    ]:
        card.write_text(doc, encoding="utf-8")
        case.write_text(main + source, encoding="utf-8")
        static = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
        assert static.returncode == 0 and "1/1 (100.0%)" in static.stdout, static.stdout
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-p",
                "scripts.check_atomic_cases",
                "test_cases",
            ],
            cwd=tmp_path,
            env={
                **os.environ,
                "PYTHONPATH": str(get_project_root()),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        output = proc.stdout + proc.stderr
        if error:
            assert proc.returncode != 0 and error in output, output
        else:
            assert proc.returncode == 0 and "3 case links" in output, output


def test_matrix_script_legacy_handoff_consistency_gate(tmp_path):
    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    domains_dir = design_dir / "domains"
    legacy_dir = tmp_path / "test_cases" / "legacy"
    scripts_dir = tmp_path / "scripts"
    for directory in (rpc_dir, domains_dir, legacy_dir, scripts_dir):
        directory.mkdir(parents=True)

    (design_dir / "decisions.tsv").write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-28T00:00:00Z\tphase-f3\tgate\tlegacy handoff\tPR\tadopted\n",
        encoding="utf-8",
    )
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n| --- | --- |\n| `GT-IN-01` | ok |\n",
        encoding="utf-8",
    )
    (legacy_dir / "test_fee_legacy.py").write_text(
        "import pytest\n@pytest.mark.atomic_ids('GT-IN-01')\ndef test_fee(): pass\n",
        encoding="utf-8",
    )
    runner_sh = scripts_dir / "run_blackbox_v2.sh"
    runner_sh.write_text("LEGACY_DECOUPLED_FILES=(\n)\n", encoding="utf-8")

    # 1. Active fallback reference missing from LEGACY_DECOUPLED_FILES -> exit 1
    domain_doc = domains_dir / "pool.md"
    domain_doc.write_text(
        "# Pool\n"
        "- [`sample.md`](../rpc/sample.md)\n"
        "> - `estimate_fee_rate`：保留 `test_fee_legacy.py` 独立专项回归。\n",
        encoding="utf-8",
    )
    unwired_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert unwired_proc.returncode == 1, unwired_proc.stdout
    assert (
        "Unwired legacy handoff test 'test_cases/legacy/test_fee_legacy.py'"
        in unwired_proc.stdout
    )

    # 2. Wire the file into LEGACY_DECOUPLED_FILES -> exit 0
    runner_sh.write_text(
        'LEGACY_DECOUPLED_FILES=(\n  "test_cases/legacy/test_fee_legacy.py"\n)\n',
        encoding="utf-8",
    )
    wired_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert wired_proc.returncode == 0, wired_proc.stdout
    assert "legacy decoupled files: 1 (handoff refs=1)" in wired_proc.stdout

    # 3. Explicitly retired / legacy-only reference does NOT need to be wired -> exit 0
    domain_doc.write_text(
        "# Pool\n"
        "- [`sample.md`](../rpc/sample.md)\n"
        "- `test_cases/legacy/test_retired_only.py` 保留为独立旧套件 legacy-only（未纳入）。\n",
        encoding="utf-8",
    )
    retired_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert retired_proc.returncode == 0, retired_proc.stdout

    # 4. Missing file listed in LEGACY_DECOUPLED_FILES -> exit 1
    runner_sh.write_text(
        'LEGACY_DECOUPLED_FILES=(\n  "test_cases/legacy/test_missing.py"\n)\n',
        encoding="utf-8",
    )
    missing_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert missing_proc.returncode == 1, missing_proc.stdout
    assert "Missing file 'test_cases/legacy/test_missing.py'" in missing_proc.stdout


def test_matrix_script_v2_rpc_invocation_coverage_gate(tmp_path):
    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    domains_dir = design_dir / "domains"
    v2_dir = tmp_path / "test_cases" / "tx_pool_v2"
    legacy_dir = tmp_path / "test_cases" / "legacy"
    scripts_dir = tmp_path / "scripts"
    for directory in (rpc_dir, domains_dir, v2_dir, legacy_dir, scripts_dir):
        directory.mkdir(parents=True)

    (design_dir / "decisions.tsv").write_text(
        "ts\tphase\tdecision\twhy\tevidence\tresult\n"
        "2026-12-28T00:00:00Z\tphase-f3\tgate\trpc invocation\tPR\tadopted\n",
        encoding="utf-8",
    )
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n| --- | --- |\n| `STX-ST-08` | async send |\n",
        encoding="utf-8",
    )
    (domains_dir / "pool.md").write_text(
        "# Domain Pool\n"
        "### 1.1 Summary\n"
        "| No | Card | 覆盖主 RPC 接口 | Count |\n"
        "| :-: | --- | --- | :-: |\n"
        "| 1 | [`sample.md`](../rpc/sample.md) | `send_transaction` | 1 |\n"
        "> - `notify_transaction`（`IntegrationTest`）：已在 `STX-ST-08` 覆盖。\n",
        encoding="utf-8",
    )
    runner_sh = scripts_dir / "run_blackbox_v2.sh"
    runner_sh.write_text("LEGACY_DECOUPLED_FILES=(\n)\n", encoding="utf-8")

    # 1. Synthetic #132 regression: docstring/comment/plain string MUST NOT count -> exit 1
    v2_test = v2_dir / "test_pool.py"
    v2_test.write_text(
        "import pytest\n"
        'UNUSED_LABEL = "notify_transaction"\n'
        "@pytest.mark.atomic_ids('STX-ST-08')\n"
        "def test_async(client):\n"
        '    """Covers notify_transaction in prose only."""\n'
        "    # notify_transaction\n"
        '    client.call_full("send_transaction", [])\n',
        encoding="utf-8",
    )
    uninvoked_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert uninvoked_proc.returncode == 1, uninvoked_proc.stdout
    assert "Declared RPC 'notify_transaction'" in uninvoked_proc.stdout
    assert "has zero actual invocations" in uninvoked_proc.stdout

    # 2. Adding a real RPC call in test_cases/tx_pool_v2/ satisfies the gate -> exit 0
    v2_test.write_text(
        "import pytest\n"
        "@pytest.mark.atomic_ids('STX-ST-08')\n"
        "def test_async(client):\n"
        "    client.send_transaction({})\n"
        "    client.notify_transaction({})\n",
        encoding="utf-8",
    )
    invoked_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert invoked_proc.returncode == 0, invoked_proc.stdout
    assert "declared RPCs invoked : 2/2" in invoked_proc.stdout

    # 3. Call present only in an unwired legacy file fails; wiring it passes
    v2_test.write_text(
        "import pytest\n"
        "@pytest.mark.atomic_ids('STX-ST-08')\n"
        "def test_async(client):\n"
        "    client.send_transaction({})\n",
        encoding="utf-8",
    )
    (legacy_dir / "test_notify_legacy.py").write_text(
        'def test_notify(client):\n    client.call_full("notify_transaction", [{}])\n',
        encoding="utf-8",
    )
    unwired_rpc_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert unwired_rpc_proc.returncode == 1, unwired_rpc_proc.stdout
    assert "Declared RPC 'notify_transaction'" in unwired_rpc_proc.stdout

    runner_sh.write_text(
        'LEGACY_DECOUPLED_FILES=(\n  "test_cases/legacy/test_notify_legacy.py"\n)\n',
        encoding="utf-8",
    )
    wired_rpc_proc = _run_matrix(tmp_path, strict=True, require_full_coverage=True)
    assert wired_rpc_proc.returncode == 0, wired_rpc_proc.stdout
    assert "declared RPCs invoked : 2/2" in wired_rpc_proc.stdout


def test_blackbox_v2_tiered_ci_trigger_policy():
    workflow_path = (
        Path(get_project_root()) / ".github" / "workflows" / "blackbox-v2-tiered.yml"
    )
    raw_text = workflow_path.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw_text)
    assert isinstance(workflow, dict)

    # PyYAML 1.1 parses unquoted `on:` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert set(triggers.keys()) == {"push", "pull_request", "workflow_dispatch"}
    assert "schedule" not in triggers
    assert triggers["push"]["branches"] == ["rewrite/blackbox-v2"]
    assert triggers["pull_request"]["branches"] == ["rewrite/blackbox-v2"]

    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    assert dispatch_inputs["tier"]["options"] == ["l0", "l1", "l2", "all"]
    assert (
        dispatch_inputs["ckb_version"]["default"]
        == workflow["env"]["DEFAULT_CKB_VERSION"]
    )

    jobs = workflow["jobs"]
    for fast_job in ("static-gates", "foundation", "l0-smoke", "legacy-decoupled"):
        assert fast_job in jobs
        assert "if" not in jobs[fast_job]

    l1_if = jobs["l1-core"]["if"]
    l2_if = jobs["l2-full"]["if"]
    assert "workflow_dispatch" in l1_if and "schedule" not in l1_if
    assert "inputs.tier == 'l1'" in l1_if and "inputs.tier == 'all'" in l1_if
    assert "workflow_dispatch" in l2_if and "schedule" not in l2_if
    assert "inputs.tier == 'l2'" in l2_if and "inputs.tier == 'all'" in l2_if
    assert "github.event_name == 'schedule'" not in raw_text


def test_light_fixture_rejects_conflicting_rpc_overrides():
    with pytest.raises(ValueError, match="Conflicting RPC port"):
        LightDevNode(
            LightNodeOptions(
                name="conflict_port",
                rpc_port=18114,
                ckb_config_overrides={"ckb_rpc_listen_address": "127.0.0.1:18115"},
            )
        )

    with pytest.raises(ValueError, match="Conflicting RPC listen address overrides"):
        LightDevNode(
            LightNodeOptions(
                name="conflict_alias",
                ckb_config_overrides={
                    "ckb_rpc_listen_address": "127.0.0.1:18114",
                    "rpc_listen_address": "127.0.0.1:18115",
                },
            )
        )


def test_light_fixture_archive_error_does_not_mask_original_exception(monkeypatch):
    managed = LightDevNode(
        LightNodeOptions(name="archive_fail_unit", premine_blocks=0, wait_indexer=False)
    )
    assert managed.node is not None
    tmp_dir = Path(managed.node.ckb_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "node.log").write_text("dummy log", encoding="utf-8")

    def _fake_start(self, keep_logs_on_error=False):
        del keep_logs_on_error
        # pylint: disable=protected-access
        self._owns_node_dir = True
        return self.node

    monkeypatch.setattr("framework.light_fixture.LightDevNode.start", _fake_start)
    monkeypatch.setattr(
        "framework.light_fixture.LightDevNode.__init__",
        lambda self, options=None: self.__dict__.update(managed.__dict__),
    )

    def _raise_permission(_node, _label):
        raise PermissionError("report dir is read-only")

    monkeypatch.setattr("framework.light_fixture.backup_node_logs", _raise_permission)

    # Even under `-W error::RuntimeWarning`, original AssertionError must survive verbatim
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        with pytest.raises(AssertionError, match="original_assertion_error"):
            with light_dev_node(keep_logs_on_error=True):
                raise AssertionError("original_assertion_error")

    assert not tmp_dir.exists(), "Temp dir must be cleaned even when archiving fails"


# ---------------------------------------------------------------------------
# 2. Real CKB single-node smoke & safety tests (15 pre-mined blocks)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="foundation_node")
def fixture_foundation_node(request):
    options = LightNodeOptions(name="foundation_smoke", premine_blocks=15)
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


@pytest.mark.parametrize("case_id,payload,expected_code", JSONRPC_FRAME_CASES)
def test_real_node_jsonrpc_frame_cases(
    foundation_node, case_id, payload, expected_code
):
    client = foundation_node.getClient()
    resp = client.call_raw(payload)
    assert resp.status_code == 200, f"Unexpected HTTP status for {case_id}: {resp.text}"
    assert_jsonrpc_error(resp.json(), expected_code)


def test_real_node_call_raw_malformed_json(foundation_node):
    client = foundation_node.getClient()
    resp = client.call_raw(
        '{"jsonrpc": "2.0", "id": 1, "method": "get_tip_block_number"'
    )
    assert resp.status_code == 200
    assert_jsonrpc_error(resp.json(), -32700, msg_contains="parse error")


def test_real_node_call_raw_http_get_405(foundation_node):
    client = foundation_node.getClient()
    resp = client.call_raw(None, method="GET")
    assert resp.status_code == 405


def test_real_node_call_raw_invalid_utf8(foundation_node):
    client = foundation_node.getClient()
    resp = client.call_raw(b"\x80\x81\xfe\xff")
    assert resp.status_code == 200
    assert_jsonrpc_error(resp.json(), -32700, msg_contains="parse error")


def test_real_node_call_raw_jsonrpc_batch(foundation_node):
    client = foundation_node.getClient()
    batch_payload = [
        {"jsonrpc": "2.0", "id": 101, "method": "get_tip_block_number", "params": []},
        {"jsonrpc": "2.0", "id": 102, "method": "get_blockchain_info", "params": []},
    ]
    resp = client.call_raw(batch_payload)
    assert resp.status_code == 200
    items = resp.json()
    assert isinstance(items, list)
    assert len(items) == 2
    by_id = {item["id"]: item for item in items}
    assert int(assert_jsonrpc_result(by_id[101]), 16) == 15
    assert assert_jsonrpc_result(by_id[102])["chain"] == "ckb_dev"


def test_real_node_call_full_omitted_params_and_params_map(foundation_node):
    client = foundation_node.getClient()

    omitted = client.call_full("get_transaction", params=UNSET, req_id=201)
    assert omitted["id"] == 201
    assert_jsonrpc_error(omitted, -32602, msg_contains="Missing required parameter")

    mapped = client.call_full(
        "get_transaction",
        params={"hash": "0x" + "0" * 64},
        req_id=202,
    )
    assert mapped["id"] == 202
    assert_jsonrpc_error(mapped, -32602, msg_contains="invalid type map")


def test_real_node_call_full_valid_tip_and_get_transaction(foundation_node):
    client = foundation_node.getClient()

    tip_resp = client.call_full("get_tip_block_number", [], req_id=301)
    assert tip_resp["id"] == 301
    assert int(assert_jsonrpc_result(tip_resp), 16) == 15

    block_resp = client.call_full("get_block_by_number", ["0x1"], req_id=302)
    block = assert_jsonrpc_result(block_resp)
    cellbase_tx_hash = block["transactions"][0]["hash"]

    tx_resp = client.call_full("get_transaction", [cellbase_tx_hash], req_id=303)
    assert tx_resp["id"] == 303
    tx_result = assert_jsonrpc_result(tx_resp)
    assert tx_result["transaction"]["hash"] == cellbase_tx_hash
    assert tx_result["tx_status"]["status"] == "committed"


@pytest.mark.parametrize(
    "case_id,bad_hash",
    [
        case
        for case in INVALID_H256_CASES
        if case[0] in ("len_63_hex", "missing_0x_prefix", "only_0x", "wrong_type_int")
    ],
)
def test_real_node_boundary_invalid_h256_sample(foundation_node, case_id, bad_hash):
    client = foundation_node.getClient()
    resp = client.call_full("get_transaction", [bad_hash], req_id=case_id)
    assert_jsonrpc_error(resp, -32602)


def test_real_node_port_contention_refuses_foreign_node(foundation_node):
    occupied_rpc_port = int(foundation_node.rpcUrl.rsplit(":", 1)[1])
    tip_before = foundation_node.getClient().get_tip_block_number()
    running_dir = Path(foundation_node.ckb_dir)

    # Use the EXACT SAME fixture name as `foundation_node` to verify zero dir collision/deletion
    contender = LightDevNode(
        LightNodeOptions(
            name="foundation_smoke",
            rpc_port=occupied_rpc_port,
            premine_blocks=20,
            wait_indexer=False,
        )
    )
    assert contender.node is not None
    assert contender.node.ckb_dir != foundation_node.ckb_dir

    with pytest.raises(PortInUseError):
        contender.start()

    assert not os.path.exists(contender.node.ckb_dir)
    assert running_dir.is_dir(), "Contender must never delete running node's directory"
    assert (running_dir / "node.log").is_file()
    assert (running_dir / "ckb.toml").is_file()
    assert foundation_node.getClient().get_tip_block_number() == tip_before

    # Even if pre-check is bypassed and child exits 101, wait_rpc_ready refuses foreign RPC
    exited_proc = Mock(returncode=101)
    exited_proc.poll.return_value = 101
    with pytest.raises(ChildProcessExitedError) as exc_info:
        wait_rpc_ready(foundation_node, timeout=2.0, process=exited_proc)
    assert exc_info.value.returncode == 101


def test_real_node_warn_log_level_and_keyboard_interrupt_cleanup(monkeypatch):
    # 1. Legitimate `ckb_logger_filter = "warn"` suppresses INFO logs; node must still start
    warn_opts = LightNodeOptions(
        name="warn_logger",
        premine_blocks=0,
        wait_indexer=False,
        ckb_config_overrides={"ckb_logger_filter": "warn"},
    )
    with light_dev_node(options=warn_opts, keep_logs_on_error=False) as node:
        tip = assert_jsonrpc_result(
            node.getClient().call_full("get_tip_block_number", [])
        )
        assert int(tip, 16) == 0

    # 2. KeyboardInterrupt during direct start() cleans up spawned process, log fd, and tmp dir
    managed = LightDevNode(
        LightNodeOptions(name="sigint_cleanup", premine_blocks=1, wait_indexer=False)
    )

    def _interrupt(_node, _height):
        raise KeyboardInterrupt("simulated SIGINT")

    monkeypatch.setattr("framework.light_fixture.make_tip_height_number", _interrupt)

    with pytest.raises(KeyboardInterrupt, match="simulated SIGINT"):
        managed.start()

    assert managed.node is not None
    assert managed.node.ckb_pid == -1
    assert not os.path.exists(managed.node.ckb_dir)


def test_real_node_rpc_listen_override_and_direct_start_cleanup(monkeypatch):
    # 1. Overriding rpc_listen_address updates probe & client URL
    custom_port = find_free_port()
    options = LightNodeOptions(
        name="rpc_override",
        premine_blocks=0,
        wait_indexer=False,
        ckb_config_overrides={"rpc_listen_address": f"127.0.0.1:{custom_port}"},
    )
    with light_dev_node(options=options, keep_logs_on_error=False) as node:
        assert node.rpcUrl == f"http://127.0.0.1:{custom_port}"
        tip = assert_jsonrpc_result(
            node.getClient().call_full("get_tip_block_number", [])
        )
        assert int(tip, 16) == 0

    # 2. Direct start() failure terminates child process and removes tmp dir
    managed = LightDevNode(
        LightNodeOptions(name="direct_start_fail", premine_blocks=1, wait_indexer=False)
    )

    def _boom(_node, _height):
        raise RuntimeError("injected_premine_failure")

    monkeypatch.setattr("framework.light_fixture.make_tip_height_number", _boom)

    with pytest.raises(RuntimeError, match="injected_premine_failure"):
        managed.start()

    assert managed.node is not None
    assert managed.node.ckb_pid == -1
    assert not os.path.exists(managed.node.ckb_dir)


def test_real_pytest_module_fixture_archives_logs_on_assertion_failure(tmp_path):
    label = f"pytest_fail_archive_{os.getpid()}"
    nested_test = tmp_path / "test_nested_archive.py"
    nested_test.write_text(
        "import pytest\n"
        "from framework.light_fixture import LightNodeOptions, light_dev_node\n"
        "\n"
        "@pytest.fixture(scope='module')\n"
        "def dev_node(request):\n"
        f"    opts = LightNodeOptions(name={label!r}, premine_blocks=0, wait_indexer=False)\n"
        "    with light_dev_node(options=opts, keep_logs_on_error=True, request=request) as n:\n"
        "        yield n\n"
        "\n"
        "def test_intentional_failure(dev_node):\n"
        "    assert dev_node.rpcUrl.startswith('http://')\n"
        "    assert False, 'intentional failure to verify archive'\n",
        encoding="utf-8",
    )

    archive_root = Path(get_project_root()) / "report" / "light_dev_failures"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(get_project_root())
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", str(nested_test)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=60,
        )
        assert proc.returncode == 1, f"Expected nested test failure:\n{proc.stdout}"
        matches = list(archive_root.glob(f"{label}_*"))
        assert matches, f"Expected failure log archive under {archive_root}"
        assert (matches[0] / "node.log").is_file()
        assert (matches[0] / "ckb.toml").is_file()
    finally:
        for archived in archive_root.glob(f"{label}_*"):
            shutil.rmtree(archived, ignore_errors=True)
