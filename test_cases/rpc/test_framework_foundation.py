"""L0 smoke and foundation verification for the black-box test framework.

Covers:
1. Pure unit tests (no CKB binary required):
   - `framework/boundary_cases.py` pool integrity and factories
   - `scripts/check_test_design_matrix.py` validation and `--strict` exit codes
   - `RPCClient.call_raw` / `RPCClient.call_full` and assertion helpers
2. Real CKB node smoke tests (using `light_dev_node`, pre-mining 15 blocks):
   - `call_raw`: malformed JSON (`-32700`), invalid UTF-8, HTTP `GET` (405),
     and JSON-RPC Batch requests
   - `call_full`: omitted `params` (`-32602`), `Params::Map` (`-32602`),
     valid `get_tip_block_number`, and valid `get_transaction`
"""

import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from framework.boundary_cases import (
    INVALID_BOOL_CASES,
    INVALID_ENUM_CASES,
    INVALID_H256_CASES,
    INVALID_JSON_BYTES_CASES,
    INVALID_UINT32_CASES,
    INVALID_UINT64_CASES,
    JSONRPC_FRAME_CASES,
    RUST_PLUS_SIGN_UINT_CASES,
    VALID_H256_EDGE_CASES,
    make_jsonrpc_frame_cases,
    make_range_boundary_cases,
)
from framework.light_fixture import (
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    light_dev_node,
)
from framework.rpc import RPCClient, UNSET
from framework.util import get_project_root

pytestmark = [pytest.mark.l0_smoke, pytest.mark.foundation]

MATRIX_SCRIPT = Path(get_project_root()) / "scripts" / "check_test_design_matrix.py"


def _assert_unique_case_ids(cases):
    ids = [case[0] for case in cases]
    assert ids, "Boundary case pool must not be empty"
    assert len(ids) == len(set(ids)), f"Duplicate case IDs found: {ids}"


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

    h256_values = dict(INVALID_H256_CASES)
    assert len(h256_values["len_62_hex"]) == 64
    assert len(h256_values["len_63_hex"]) == 65
    assert len(h256_values["len_65_hex"]) == 67
    assert len(h256_values["len_66_hex"]) == 68
    assert len(h256_values["oversized_10kb"]) == 10242
    assert h256_values["only_0x"] == "0x"
    assert h256_values["empty_string"] == ""

    u32_values = dict(INVALID_UINT32_CASES)
    u64_values = dict(INVALID_UINT64_CASES)
    assert u32_values["overflow_u32_max_plus_1"] == "0x100000000"
    assert u64_values["overflow_u64_max_plus_1"] == "0x10000000000000000"
    assert RUST_PLUS_SIGN_UINT_CASES == ["0x+1"]

    range_cases = make_range_boundary_cases(10, 20)
    _assert_unique_case_ids(range_cases)
    range_map = dict(range_cases)
    assert range_map["zero_zero"] == ["0x0", "0x0"]
    assert range_map["equal_bounds"] == ["0xa", "0xa"]
    assert range_map["single_step"] == ["0xa", "0xb"]
    assert range_map["inverted_single_step"] == ["0xb", "0xa"]
    assert range_map["missing_second_element"] == ["0xa"]
    assert range_map["null_first_element"] == [None, "0x14"]

    enum_cases = INVALID_ENUM_CASES(["asc", "desc"])
    _assert_unique_case_ids(enum_cases)
    enum_values = [val for _, val in enum_cases]
    assert "ASC" in enum_values
    assert "" in enum_values
    assert None not in enum_values
    assert "asc" not in enum_values
    assert "desc" not in enum_values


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
    proc = subprocess.run(
        [sys.executable, str(MATRIX_SCRIPT), "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "Test Design Matrix Check" in proc.stdout


def test_matrix_script_detects_tsv_and_id_defects(tmp_path):
    design_dir = tmp_path / "docs" / "test-design"
    rpc_dir = design_dir / "rpc"
    tests_dir = tmp_path / "test_cases"
    rpc_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)

    # 1. Valid 6-column decisions.tsv + valid design doc + covered test -> pass
    (design_dir / "decisions.tsv").write_text(
        "ts\tid\tscope\tdecision\trationale\tstatus\n"
        "2026-12-23T00:00:00Z\tDEC-01\trpc\tuse call_full\tkeep errors\taccepted\n",
        encoding="utf-8",
    )
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n| --- | --- |\n| `GT-IN-01` | valid hash |\n",
        encoding="utf-8",
    )
    (tests_dir / "test_sample.py").write_text(
        "# Covers GT-IN-01\ndef test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    ok_proc = subprocess.run(
        [sys.executable, str(MATRIX_SCRIPT), "--root", str(tmp_path), "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout
    assert "1/1 (100.0%)" in ok_proc.stdout

    # 2. Malformed decisions.tsv (only 5 columns) -> fail
    (design_dir / "decisions.tsv").write_text(
        "ts\tid\tscope\tdecision\trationale\tstatus\n"
        "2026-12-23T00:00:00Z\tDEC-01\trpc\tmissing col\tonly5\n",
        encoding="utf-8",
    )
    bad_tsv = subprocess.run(
        [sys.executable, str(MATRIX_SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_tsv.returncode == 1
    assert "expected 6 columns" in bad_tsv.stdout

    # 3. Restore valid TSV, inject duplicate definition + dangling test ref -> fail
    (design_dir / "decisions.tsv").write_text(
        "ts\tid\tscope\tdecision\trationale\tstatus\n"
        "2026-12-23T00:00:00Z\tDEC-01\trpc\tuse call_full\tkeep errors\taccepted\n",
        encoding="utf-8",
    )
    (rpc_dir / "sample.md").write_text(
        "| ID | Desc |\n| --- | --- |\n"
        "| `GT-IN-01` | first |\n"
        "| `GT-IN-01` | duplicate |\n",
        encoding="utf-8",
    )
    (tests_dir / "test_sample.py").write_text(
        "# Covers GT-IN-01 and STX-OUT-99\n",
        encoding="utf-8",
    )
    bad_ids = subprocess.run(
        [sys.executable, str(MATRIX_SCRIPT), "--root", str(tmp_path), "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_ids.returncode == 1
    assert "Duplicate atomic ID definition 'GT-IN-01'" in bad_ids.stdout
    assert "Dangling atomic ID 'STX-OUT-99'" in bad_ids.stdout


# ---------------------------------------------------------------------------
# 2. Real CKB single-node smoke tests (15 pre-mined blocks)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="foundation_node")
def fixture_foundation_node():
    options = LightNodeOptions(name="foundation_smoke", premine_blocks=15)
    with light_dev_node(options=options, keep_logs_on_error=True) as node:
        yield node


@pytest.mark.parametrize("case_id,payload,expected_code", JSONRPC_FRAME_CASES)
def test_real_node_jsonrpc_frame_cases(
    foundation_node, case_id, payload, expected_code
):
    client = foundation_node.getClient()
    resp = client.call_raw(payload)
    if case_id == "invalid_utf8_bytes":
        assert resp.status_code in (200, 400)
        if resp.status_code == 200:
            assert_jsonrpc_error(resp.json(), expected_code)
    else:
        assert resp.status_code == 200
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
    assert resp.status_code in (200, 400)
    if resp.status_code == 200:
        assert_jsonrpc_error(resp.json(), -32700)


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
    assert_jsonrpc_error(omitted, -32602)

    mapped = client.call_full(
        "get_transaction",
        params={"hash": "0x" + "0" * 64},
        req_id=202,
    )
    assert mapped["id"] == 202
    assert_jsonrpc_error(mapped, -32602)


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
