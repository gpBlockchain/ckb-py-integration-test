# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-01 / 3.B.1) dual-backend protocol & input-boundary suite.

Covers the exact 31 L0 atomic test points assigned to `FG-IDX-01` in
`docs/test-design/domains/indexer.md` and
`docs/test-design/rpc/indexer_and_rich_indexer.md`:
- `IDX-IN-01` .. `IDX-IN-25` (25)
- `IDX-IN-27` .. `IDX-IN-32` (6)

Reuses the module-scoped `indexer_golden_pair` (RocksDB `Indexer` + SQLite
`RichIndexer` synced 15-block pair with `GoldenCellMatrix`) for dual-backend
parameterized execution, plus a single 0-block `backend="none"` sentinel node
for disabled-module precedence (`IDX-IN-32`). Zero bare `time.sleep()` calls.
"""

from contextlib import ExitStack
import struct
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from framework.boundary_cases import (
    INVALID_BOOL_CASES,
    INVALID_ENUM_CASES,
    INVALID_H256_CASES,
    INVALID_JSON_BYTES_CASES,
    INVALID_STRUCT_TYPE_CASES,
    INVALID_UINT32_CASES,
    INVALID_UINT64_CASES,
    RUST_PLUS_SIGN_UINT_CASES,
    VALID_H256_EDGE_CASES,
    make_jsonrpc_frame_cases,
)
from framework.indexer_asserter import (
    assert_cells_capacity_schema,
    assert_cells_page_schema,
    assert_indexer_tip_schema,
    assert_transactions_page_schema,
)
from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.rpc import RPCClient, UNSET
from test_cases.indexer_v2.conftest import (
    IndexerGoldenPair,
    IndexerNodeSpec,
    indexer_light_node,
)

pytestmark = [pytest.mark.l0_smoke, pytest.mark.domain_indexer]

BACKENDS: Tuple[str, str] = ("indexer", "rich_indexer")
ALL_INDEXER_METHODS: Tuple[str, ...] = (
    "get_indexer_tip",
    "get_cells",
    "get_transactions",
    "get_cells_capacity",
)
PAGINATED_METHODS: Tuple[str, str] = ("get_cells", "get_transactions")
SEARCH_KEY_METHODS: Tuple[str, ...] = (
    "get_cells",
    "get_transactions",
    "get_cells_capacity",
)
UNSUPPORTED_ROCKSDB_TX_FILTERS: Tuple[Tuple[str, Any], ...] = (
    ("script_len_range", ["0x0", "0x100"]),
    ("output_data", "0x"),
    ("output_data_len_range", ["0x0", "0x100"]),
    ("output_capacity_range", ["0x0", "0xffffffff"]),
)
INVALID_RANGE_CONTAINERS: Tuple[Tuple[str, Any], ...] = (
    ("empty_list", []),
    ("len_1_list", ["0x0"]),
    ("len_3_list", ["0x0", "0x1", "0x2"]),
    ("null_first", [None, "0x1"]),
    ("null_second", ["0x0", None]),
    ("both_null", [None, None]),
    ("scalar_str", "0x0"),
    ("scalar_int", 0),
    ("dict_obj", {"start": "0x0", "end": "0x1"}),
)
INVALID_HASH_TYPES: Tuple[Any, ...] = (
    "Data",
    "TYPE",
    "Data1",
    "data0",
    "data128",
    "data-1",
    "data255",
    "",
    None,
    0,
    1,
    True,
    [],
    {},
)
U64_MAX_HEX = "0xffffffffffffffff"
I64_MAX_HEX = "0x7fffffffffffffff"
HTTP_2MIB_LIMIT = 2 * 1024 * 1024


def _rpc_for(pair: IndexerGoldenPair, backend: str) -> RPCClient:
    return pair.indexer_rpc if backend == "indexer" else pair.rich_rpc


def _make_search_key(
    script: Dict[str, Any],
    script_type: str = "lock",
    **extras: Any,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {"script": dict(script), "script_type": script_type}
    key.update(extras)
    return key


def _call_search_method(
    rpc: RPCClient,
    method: str,
    search_key: Any,
    limit: str = "0x20",
) -> Dict[str, Any]:
    if method == "get_cells_capacity":
        return rpc.call_full(method, [search_key])
    return rpc.call_full(method, [search_key, "asc", limit])


def _assert_indexer_error(
    resp: Dict[str, Any],
    msg_contains: Optional[str] = None,
) -> Dict[str, Any]:
    err = assert_jsonrpc_error(resp, -1200, msg_contains)
    assert err.get("data") is None, f"Expected null error.data for -1200, got {err!r}"
    return err


def _assert_search_ok_schema(
    resp: Dict[str, Any],
    method: str,
    backend: str,
    grouped: bool = False,
) -> Any:
    result = assert_jsonrpc_result(resp)
    if method == "get_cells":
        return assert_cells_page_schema(result, backend=backend)
    if method == "get_transactions":
        return assert_transactions_page_schema(result, grouped=grouped, backend=backend)
    return assert_cells_capacity_schema(result, allow_null=backend == "rich_indexer")


def _assert_empty_search_result(result: Any, method: str, backend: str) -> None:
    if method == "get_cells":
        assert_cells_page_schema(result, backend=backend)
        assert result["objects"] == [], f"Expected empty objects, got {result!r}"
        return
    if method == "get_transactions":
        assert_transactions_page_schema(result, grouped=False, backend=backend)
        assert result["objects"] == [], f"Expected empty objects, got {result!r}"
        return
    if backend == "rich_indexer":
        assert (
            result is None
        ), f"RichIndexer empty capacity expected None, got {result!r}"
    else:
        cap = assert_cells_capacity_schema(result, allow_null=False)
        assert cap is not None and cap["capacity"] == "0x0"


def _assert_invalid_range_rejected(
    rpc: RPCClient,
    method: str,
    base_script: Dict[str, Any],
    field_name: str,
) -> None:
    for case_id, bad_container in INVALID_RANGE_CONTAINERS:
        key = _make_search_key(base_script, filter={field_name: bad_container})
        resp = _call_search_method(rpc, method, key)
        assert_jsonrpc_error(resp, -32602)
        assert case_id  # keep case_id referenced for diagnostics on failure
    for _, bad_uint in INVALID_UINT64_CASES:
        for bad_pair in ([bad_uint, "0x10"], ["0x0", bad_uint]):
            key = _make_search_key(base_script, filter={field_name: bad_pair})
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)


@pytest.fixture(scope="module", name="disabled_indexer_rpc")
def fixture_disabled_indexer_rpc(
    request: pytest.FixtureRequest,
) -> Iterator[RPCClient]:
    """Isolated 0-block node with both Indexer and RichIndexer disabled."""
    with ExitStack() as stack:
        node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="none",
                    name="idx_disabled_sentinel",
                    premine_blocks=0,
                    wait_indexer=False,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        yield node.getClient()


# ===========================================================================
# 2.1 JSON-RPC Protocol Framing & Macro-Layer Positional Parameter Boundaries
# ===========================================================================


# TEST-MAP: IDX-IN-01
@pytest.mark.atomic_ids("IDX-IN-01")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_01_protocol_framing_and_http_get(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-01: Framing errors (-32700/-32600), Params::Map (-32602), HTTP GET 405."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    sample_key = _make_search_key(indexer_golden_pair.matrix.locks["page_lock"])

    for method in ALL_INDEXER_METHODS:
        for case_id, payload, expected_code in make_jsonrpc_frame_cases(method):
            http_resp = rpc.call_raw(payload)
            assert (
                http_resp.status_code == 200
            ), f"{backend}/{method}/{case_id}: HTTP {http_resp.status_code}"
            assert_jsonrpc_error(http_resp.json(), expected_code)

        named_map = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": {"search_key": sample_key},
        }
        map_resp = rpc.call_raw(named_map)
        assert map_resp.status_code == 200
        assert_jsonrpc_error(map_resp.json(), -32602)

        get_resp = rpc.call_raw(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": []},
            method="GET",
        )
        assert get_resp.status_code == 405, (
            f"{backend}/{method}: expected HTTP 405 for GET, "
            f"got {get_resp.status_code}"
        )


# TEST-MAP: IDX-IN-02
@pytest.mark.atomic_ids("IDX-IN-02")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_02_get_indexer_tip_zero_param_contract(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-02: `get_indexer_tip` accepts omit/null/[] and rejects non-empty/map."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    expected_num = hex(indexer_golden_pair.tip_number)
    expected_hash = indexer_golden_pair.tip_hash

    valid_results: List[Dict[str, Any]] = []
    for params in (UNSET, None, []):
        tip = assert_indexer_tip_schema(
            assert_jsonrpc_result(rpc.call_full("get_indexer_tip", params)),
            allow_null=False,
        )
        assert tip is not None
        assert tip["block_number"] == expected_num
        assert tip["block_hash"] == expected_hash
        valid_results.append(tip)
    assert valid_results[0] == valid_results[1] == valid_results[2]

    for bad_params in ([None], [0], [""], [1, 2], {}):
        err = assert_jsonrpc_error(
            rpc.call_full("get_indexer_tip", bad_params),
            -32602,
        )
        assert (
            "No parameters were expected"
            in (f"{err.get('message', '')} {err.get('data', '')}")
            or err.get("code") == -32602
        )


# TEST-MAP: IDX-IN-03
@pytest.mark.atomic_ids("IDX-IN-03")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_03_get_cells_capacity_strict_single_param(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-03: `get_cells_capacity` enforces exact 1-tuple (rejects omit/extra)."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    valid_key = _make_search_key(indexer_golden_pair.matrix.locks["page_lock"])

    cap = assert_cells_capacity_schema(
        assert_jsonrpc_result(rpc.call_full("get_cells_capacity", [valid_key])),
        allow_null=False,
    )
    assert cap is not None and int(cap["capacity"], 16) > 0

    invalid_params = (
        UNSET,
        None,
        [],
        [None],
        {},
        [valid_key, "extra"],
        [valid_key, None],
        [valid_key, "asc", "0x1"],
    )
    for bad_params in invalid_params:
        assert_jsonrpc_error(
            rpc.call_full("get_cells_capacity", bad_params),
            -32602,
        )


# TEST-MAP: IDX-IN-04
@pytest.mark.atomic_ids("IDX-IN-04")
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("method", PAGINATED_METHODS)
def test_idx_in_04_paginated_macro_arity_and_extra_trailing_args(
    indexer_golden_pair: IndexerGoldenPair, backend: str, method: str
) -> None:
    """IDX-IN-04: Missing/null required args -> -32602; omit/null 4th & 5th+ extra ignored."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    key = _make_search_key(indexer_golden_pair.matrix.locks["page_lock"])

    invalid_calls = (
        UNSET,
        None,
        [],
        [key],
        [key, "asc"],
        [None, "asc", "0x2"],
        [key, None, "0x2"],
        [key, "asc", None],
        {"search_key": key, "order": "asc", "limit": "0x2"},
    )
    for bad_params in invalid_calls:
        assert_jsonrpc_error(rpc.call_full(method, bad_params), -32602)

    res_omit = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x2"]), method, backend
    )
    res_null = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x2", None]), method, backend
    )
    res_extra_5 = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x2", None, "extra"]), method, backend
    )
    res_extra_6 = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x2", None, "extra", 123]),
        method,
        backend,
    )
    assert res_omit == res_null == res_extra_5 == res_extra_6
    assert len(res_omit["objects"]) == 2


# ===========================================================================
# 2.2 `search_key` Core Field Boundaries
# ===========================================================================


# TEST-MAP: IDX-IN-05
@pytest.mark.atomic_ids("IDX-IN-05")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_05_search_key_top_level_and_unknown_keys(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-05: Invalid/incomplete `search_key` -> -32602; unknown top-level keys ignored."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]
    base_key = _make_search_key(script)
    key_with_unknown = {**base_key, "foo": 123, "unknown_nested": {"a": [1, 2]}}

    bad_keys: List[Any] = [val for _, val in INVALID_STRUCT_TYPE_CASES] + [
        {},
        {"script": script},
        {"script_type": "lock"},
        {"script": None, "script_type": "lock"},
        {"script": script, "script_type": None},
    ]
    for method in SEARCH_KEY_METHODS:
        for bad_key in bad_keys:
            assert_jsonrpc_error(_call_search_method(rpc, method, bad_key), -32602)

        baseline = _assert_search_ok_schema(
            _call_search_method(rpc, method, base_key), method, backend
        )
        with_extra = _assert_search_ok_schema(
            _call_search_method(rpc, method, key_with_unknown), method, backend
        )
        assert with_extra == baseline


# TEST-MAP: IDX-IN-06
@pytest.mark.atomic_ids("IDX-IN-06")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_06_script_struct_deny_unknown_fields(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-06: `Script` rejects non-objects, missing fields, and unknown keys (-32602)."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]

    bad_scripts: List[Any] = [val for _, val in INVALID_STRUCT_TYPE_CASES] + [
        {},
        {"hash_type": script["hash_type"], "args": script["args"]},
        {"code_hash": script["code_hash"], "args": script["args"]},
        {"code_hash": script["code_hash"], "hash_type": script["hash_type"]},
        {**script, "code_hash": None},
        {**script, "hash_type": None},
        {**script, "args": None},
        {**script, "extra": 1},
    ]
    for method in SEARCH_KEY_METHODS:
        for bad_script in bad_scripts:
            key = {"script": bad_script, "script_type": "lock"}
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)

        extra_key = {"script": {**script, "extra": 1}, "script_type": "lock"}
        assert_jsonrpc_error(
            _call_search_method(rpc, method, extra_key),
            -32602,
            "unknown field",
        )


# TEST-MAP: IDX-IN-07
@pytest.mark.atomic_ids("IDX-IN-07")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_07_script_code_hash_h256_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-07: `code_hash` case equivalence, valid H256 edges, and invalid rejections."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    base_script = indexer_golden_pair.matrix.locks["prefix_1"]
    lower_hash = base_script["code_hash"].lower()
    upper_hash = "0x" + lower_hash[2:].upper()
    mixed_hash = "0x" + "".join(
        ch.upper() if idx % 2 == 0 else ch.lower()
        for idx, ch in enumerate(lower_hash[2:])
    )

    for method in SEARCH_KEY_METHODS:
        res_lower = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key({**base_script, "code_hash": lower_hash})
            ),
            method,
            backend,
        )
        for variant_hash in (upper_hash, mixed_hash):
            res_var = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key({**base_script, "code_hash": variant_hash}),
                ),
                method,
                backend,
            )
            assert res_var == res_lower

        for _, edge_h256 in VALID_H256_EDGE_CASES:
            _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key({**base_script, "code_hash": edge_h256}),
                ),
                method,
                backend,
            )

    invalid_hashes = list(INVALID_H256_CASES) + [
        ("trailing_newline", lower_hash + "\n"),
        ("leading_tab", "\t" + lower_hash),
    ]
    for method in SEARCH_KEY_METHODS:
        for _, bad_hash in invalid_hashes:
            bad_key = _make_search_key({**base_script, "code_hash": bad_hash})
            assert_jsonrpc_error(_call_search_method(rpc, method, bad_key), -32602)


# TEST-MAP: IDX-IN-08
@pytest.mark.atomic_ids("IDX-IN-08")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_08_script_hash_type_variants_and_invalid(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-08: `hash_type` valid data/type/data1/data2/data3/data127 vs invalid -32602."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    matrix = indexer_golden_pair.matrix

    for lock_key in ("prefix_1", "alt_data1", "alt_data2"):
        script = matrix.locks[lock_key]
        cells = assert_cells_page_schema(
            assert_jsonrpc_result(
                rpc.call_full("get_cells", [_make_search_key(script), "asc", "0x10"])
            ),
            backend=backend,
        )
        assert cells["objects"], f"Expected non-empty cells for {script['hash_type']}"

    base_script = matrix.locks["prefix_1"]
    for method in SEARCH_KEY_METHODS:
        for hash_type in ("data", "data3", "data127"):
            probe_script = {
                "code_hash": matrix.contract.type_hash,
                "hash_type": hash_type,
                "args": "0xdeadbeef",
            }
            result = _assert_search_ok_schema(
                _call_search_method(rpc, method, _make_search_key(probe_script)),
                method,
                backend,
            )
            _assert_empty_search_result(result, method, backend)
        for bad_ht in INVALID_HASH_TYPES:
            key = _make_search_key({**base_script, "hash_type": bad_ht})
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)


# TEST-MAP: IDX-IN-09
@pytest.mark.atomic_ids("IDX-IN-09")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_09_script_args_jsonbytes_and_65535_limit(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-09: `args` hex normalization/invalid -32602 and 65535 vs 65536 divergence."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    base_script = indexer_golden_pair.matrix.locks["prefix_2"]

    for method in SEARCH_KEY_METHODS:
        lower_res = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(base_script)),
            method,
            backend,
        )
        upper_res = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key({**base_script, "args": "0xAABB"}),
            ),
            method,
            backend,
        )
        assert upper_res == lower_res

        for valid_args in ("0x", "0x00", "0xff", "0x" + "12" * 20, "0x" + "34" * 32):
            _assert_search_ok_schema(
                _call_search_method(
                    rpc, method, _make_search_key({**base_script, "args": valid_args})
                ),
                method,
                backend,
            )

        for _, bad_args in list(INVALID_JSON_BYTES_CASES) + [("null", None)]:
            assert_jsonrpc_error(
                _call_search_method(
                    rpc, method, _make_search_key({**base_script, "args": bad_args})
                ),
                -32602,
            )

    args_65535 = "0x" + "ab" * 65535
    args_65536 = "0x" + "ab" * 65536
    for method in SEARCH_KEY_METHODS:
        res_65535 = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key({**base_script, "args": args_65535})
            ),
            method,
            backend,
        )
        _assert_empty_search_result(res_65535, method, backend)

        resp_65536 = _call_search_method(
            rpc, method, _make_search_key({**base_script, "args": args_65536})
        )
        if backend == "indexer":
            _assert_indexer_error(
                resp_65536, "search_key.script.args len should be less than 65535"
            )
        else:
            res_65536 = _assert_search_ok_schema(resp_65536, method, backend)
            _assert_empty_search_result(res_65536, method, backend)


# TEST-MAP: IDX-IN-10
@pytest.mark.atomic_ids("IDX-IN-10")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_10_script_type_enum_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-10: `script_type` accepts lock/type only; all other variants -> -32602."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    matrix = indexer_golden_pair.matrix

    for method in SEARCH_KEY_METHODS:
        lock_res = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key(matrix.locks["prefix_2"], "lock")
            ),
            method,
            backend,
        )
        type_res = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key(matrix.types["type_prefix"], "type")
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert lock_res is not None and int(lock_res["capacity"], 16) > 0
            assert type_res is not None and int(type_res["capacity"], 16) > 0
        else:
            assert lock_res["objects"]
            assert type_res["objects"]

    invalid_types = [
        val for _, val in INVALID_ENUM_CASES(("lock", "type"), include_none=True)
    ] + ["both"]
    for method in SEARCH_KEY_METHODS:
        for bad_st in invalid_types:
            key = {"script": matrix.locks["prefix_2"], "script_type": bad_st}
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)


# TEST-MAP: IDX-IN-11
@pytest.mark.atomic_ids("IDX-IN-11")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_11_script_search_mode_prefix_exact_and_invalid(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-11: omit/null == prefix; exact narrows matches; invalid enums -> -32602."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["prefix_1"]

    for method in SEARCH_KEY_METHODS:
        res_omit = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(script)),
            method,
            backend,
        )
        res_null = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key(script, script_search_mode=None)
            ),
            method,
            backend,
        )
        res_prefix = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key(script, script_search_mode="prefix")
            ),
            method,
            backend,
        )
        res_exact = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key(script, script_search_mode="exact")
            ),
            method,
            backend,
        )
        assert res_omit == res_null == res_prefix
        if method == "get_cells_capacity":
            assert int(res_prefix["capacity"], 16) > int(res_exact["capacity"], 16) > 0
        else:
            assert len(res_prefix["objects"]) > len(res_exact["objects"]) >= 1

    invalid_modes = [
        val
        for _, val in INVALID_ENUM_CASES(
            ("prefix", "exact", "partial"), include_none=False
        )
    ] + ["fuzzy"]
    for method in SEARCH_KEY_METHODS:
        for bad_mode in invalid_modes:
            key = _make_search_key(script, script_search_mode=bad_mode)
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)


# TEST-MAP: IDX-IN-12
@pytest.mark.atomic_ids("IDX-IN-12")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_12_script_search_mode_partial_dual_backend_divergence(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-12: `partial` rejected (-1200) by RocksDB Indexer, supported by RichIndexer."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    partial_script = {
        "code_hash": indexer_golden_pair.matrix.contract.type_hash,
        "hash_type": "type",
        "args": "0xbb",
    }
    key = _make_search_key(partial_script, script_search_mode="partial")

    for method in SEARCH_KEY_METHODS:
        resp = _call_search_method(rpc, method, key)
        if backend == "indexer":
            _assert_indexer_error(
                resp,
                "doesn't support search_key.script_search_mode partial search mode",
            )
        else:
            result = _assert_search_ok_schema(resp, method, backend)
            if method == "get_cells_capacity":
                assert result is not None and int(result["capacity"], 16) > 0
            else:
                assert len(result["objects"]) >= 3


# TEST-MAP: IDX-IN-13
@pytest.mark.atomic_ids("IDX-IN-13")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_13_with_data_and_group_by_transaction_bool_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-13: Non-bool -> -32602; cross-method bool flags silently ignored."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]

    for method in SEARCH_KEY_METHODS:
        for field_name in ("with_data", "group_by_transaction"):
            for _, bad_bool in INVALID_BOOL_CASES:
                key = _make_search_key(script, **{field_name: bad_bool})
                assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)

    # `with_data` ignored by get_transactions & get_cells_capacity
    for method in ("get_transactions", "get_cells_capacity"):
        base = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(script)),
            method,
            backend,
        )
        for val in (False, True, None):
            got = _assert_search_ok_schema(
                _call_search_method(
                    rpc, method, _make_search_key(script, with_data=val)
                ),
                method,
                backend,
            )
            assert got == base

    # `group_by_transaction` ignored by get_cells & get_cells_capacity
    for method in ("get_cells", "get_cells_capacity"):
        base = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(script)),
            method,
            backend,
        )
        for val in (True, False, None):
            got = _assert_search_ok_schema(
                _call_search_method(
                    rpc, method, _make_search_key(script, group_by_transaction=val)
                ),
                method,
                backend,
            )
            assert got == base


# ===========================================================================
# 2.3 `search_key.filter` All 7 Subfield Boundaries
# ===========================================================================


# TEST-MAP: IDX-IN-14
@pytest.mark.atomic_ids("IDX-IN-14")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_14_filter_container_and_unknown_subkeys(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-14: omit/null/{}/unknown filter keys equivalent; non-object -> -32602."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]

    for method in SEARCH_KEY_METHODS:
        base = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(script)),
            method,
            backend,
        )
        for flt in (None, {}, {"unknown_filter": 1, "extra_list": [1, 2]}):
            got = _assert_search_ok_schema(
                _call_search_method(rpc, method, _make_search_key(script, filter=flt)),
                method,
                backend,
            )
            assert got == base

        for bad_flt in ([], "x", 1, True):
            assert_jsonrpc_error(
                _call_search_method(
                    rpc, method, _make_search_key(script, filter=bad_flt)
                ),
                -32602,
            )


def _assert_filter_script_65536_threshold(
    rpc: RPCClient,
    backend: str,
    lock_script: Dict[str, Any],
    dual_type: Dict[str, Any],
) -> None:
    script_65535 = {**dual_type, "args": "0x" + "cd" * 65535}
    script_65536 = {**dual_type, "args": "0x" + "cd" * 65536}
    for method in SEARCH_KEY_METHODS:
        res_ok = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(lock_script, filter={"script": script_65535}),
            ),
            method,
            backend,
        )
        _assert_empty_search_result(res_ok, method, backend)

        resp_65536 = _call_search_method(
            rpc,
            method,
            _make_search_key(lock_script, filter={"script": script_65536}),
        )
        if backend == "indexer" and method in ("get_cells", "get_cells_capacity"):
            _assert_indexer_error(
                resp_65536,
                "search_key.filter.script.args len should be less than 65535",
            )
        else:
            res_empty = _assert_search_ok_schema(resp_65536, method, backend)
            _assert_empty_search_result(res_empty, method, backend)


# TEST-MAP: IDX-IN-15
@pytest.mark.atomic_ids("IDX-IN-15")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_15_filter_script_deny_unknown_and_65536_threshold(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-15: `filter.script` validates Script schema & 65536B dual-backend rule."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    lock_script = indexer_golden_pair.matrix.locks["prefix_2"]
    dual_type = indexer_golden_pair.matrix.types["type_prefix"]
    bad_scripts: Tuple[Any, ...] = (
        [],
        "x",
        1,
        True,
        {},
        {"code_hash": dual_type["code_hash"], "hash_type": "type"},
        {**dual_type, "args": "0x1"},
        {**dual_type, "extra": 1},
    )

    for method in SEARCH_KEY_METHODS:
        base = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(lock_script)),
            method,
            backend,
        )
        assert (
            _assert_search_ok_schema(
                _call_search_method(
                    rpc, method, _make_search_key(lock_script, filter={"script": None})
                ),
                method,
                backend,
            )
            == base
        )
        matched = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(lock_script, filter={"script": dual_type}),
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert matched is not None and int(matched["capacity"], 16) > 0
        else:
            assert matched["objects"]

        for bad_s in bad_scripts:
            key = _make_search_key(lock_script, filter={"script": bad_s})
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)

    _assert_filter_script_65536_threshold(rpc, backend, lock_script, dual_type)


# TEST-MAP: IDX-IN-16
@pytest.mark.atomic_ids("IDX-IN-16")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_16_filter_script_len_range_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-16: `script_len_range` invalid -32602, 0x+1 passthrough, and valid edges."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    matrix = indexer_golden_pair.matrix
    lock_no_type = matrix.locks["empty"]
    lock_typed = matrix.locks["prefix_2"]
    methods = ("get_cells", "get_cells_capacity") + (
        ("get_transactions",) if backend == "rich_indexer" else ()
    )

    for method in methods:
        _assert_invalid_range_rejected(rpc, method, lock_no_type, "script_len_range")

        # Rust `+` sign pass-through: ["0x0", "0x+1"] == ["0x0", "0x1"]
        for plus_val in RUST_PLUS_SIGN_UINT_CASES:
            res_plain = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key(
                        lock_no_type, filter={"script_len_range": ["0x0", "0x1"]}
                    ),
                ),
                method,
                backend,
            )
            res_plus = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key(
                        lock_no_type, filter={"script_len_range": ["0x0", plus_val]}
                    ),
                ),
                method,
                backend,
            )
            assert res_plus == res_plain

        # Inverted range [53, 33] returns empty without error
        inv_res = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_typed, filter={"script_len_range": ["0x35", "0x21"]}
                ),
            ),
            method,
            backend,
        )
        _assert_empty_search_result(inv_res, method, backend)

        # Wide [0, u64::MAX] succeeds
        _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_typed, filter={"script_len_range": ["0x0", U64_MAX_HEX]}
                ),
            ),
            method,
            backend,
        )

    # [0, 0] on get_cells is strictly empty on both backends
    zero_cells = _assert_search_ok_schema(
        _call_search_method(
            rpc,
            "get_cells",
            _make_search_key(lock_no_type, filter={"script_len_range": ["0x0", "0x0"]}),
        ),
        "get_cells",
        backend,
    )
    assert zero_cells["objects"] == []


# TEST-MAP: IDX-IN-16
# TEST-MAP: IDX-OUT-29
@pytest.mark.atomic_ids("IDX-IN-16", "IDX-OUT-29")
@pytest.mark.known_ckb_bug("FIND-IDX-07")
def test_idx_in_16_find_idx_07_script_len_range_zero_zero_capacity_sentinel(
    indexer_golden_pair: IndexerGoldenPair,
) -> None:
    """IDX-IN-16 / FIND-IDX-07: RocksDB `get_cells_capacity` uses closed `[r0, r1]`.

    Source: `util/indexer/src/service.rs:780,790` checks `script_len > r1`
    instead of `>= r1`, so `[0, 0]` erroneously matches cells without a type
    script (`len == 0`) while RichIndexer strictly returns `null`. Once fixed
    upstream, RocksDB `get_cells_capacity` should return `capacity == "0x0"`.
    """
    key = _make_search_key(
        indexer_golden_pair.matrix.locks["empty"],
        filter={"script_len_range": ["0x0", "0x0"]},
    )
    rocksdb_cap = assert_cells_capacity_schema(
        assert_jsonrpc_result(
            indexer_golden_pair.indexer_rpc.call_full("get_cells_capacity", [key])
        ),
        allow_null=False,
    )
    assert rocksdb_cap is not None and int(rocksdb_cap["capacity"], 16) > 0

    rich_cap = assert_jsonrpc_result(
        indexer_golden_pair.rich_rpc.call_full("get_cells_capacity", [key])
    )
    assert rich_cap is None


def _assert_output_data_special_bytes_ok(
    rpc: RPCClient,
    method: str,
    backend: str,
    locks: Dict[str, Dict[str, str]],
) -> None:
    sql_lock, nul_lock = locks["sql_wild"], locks["nul_mid"]
    for target_lock, payload in (
        (sql_lock, "0x"),
        (sql_lock, "0x25"),
        (sql_lock, "0x5c"),
        (sql_lock, "0x5f"),
        (sql_lock, "0x255c5f"),
        (nul_lock, "0x00"),
        (nul_lock, "0x000100"),
    ):
        for mode in (None, "prefix", "exact", "partial"):
            flt: Dict[str, Any] = {"output_data": payload}
            if mode is not None:
                flt["output_data_filter_mode"] = mode
            _assert_search_ok_schema(
                _call_search_method(
                    rpc, method, _make_search_key(target_lock, filter=flt)
                ),
                method,
                backend,
            )


# TEST-MAP: IDX-IN-17
@pytest.mark.atomic_ids("IDX-IN-17")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_17_filter_output_data_and_mode_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-17: `output_data` special bytes/invalid hex & `output_data_filter_mode`."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    locks = indexer_golden_pair.matrix.locks
    sql_lock = locks["sql_wild"]
    methods = ("get_cells", "get_cells_capacity") + (
        ("get_transactions",) if backend == "rich_indexer" else ()
    )
    invalid_modes = [
        val
        for _, val in INVALID_ENUM_CASES(
            ("prefix", "exact", "partial"), include_none=False
        )
    ] + ["sub"]

    for method in methods:
        for _, bad_bytes in INVALID_JSON_BYTES_CASES:
            key = _make_search_key(sql_lock, filter={"output_data": bad_bytes})
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)
        for bad_mode in invalid_modes:
            key = _make_search_key(
                sql_lock,
                filter={"output_data": "0x25", "output_data_filter_mode": bad_mode},
            )
            assert_jsonrpc_error(_call_search_method(rpc, method, key), -32602)

        _assert_output_data_special_bytes_ok(rpc, method, backend, locks)

        baseline = _assert_search_ok_schema(
            _call_search_method(rpc, method, _make_search_key(sql_lock)),
            method,
            backend,
        )
        for mode in (None, "prefix", "exact", "partial"):
            got = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key(
                        sql_lock, filter={"output_data_filter_mode": mode}
                    ),
                ),
                method,
                backend,
            )
            assert got == baseline


# TEST-MAP: IDX-IN-18
@pytest.mark.atomic_ids("IDX-IN-18")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_18_filter_output_data_len_range_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-18: `output_data_len_range` invalid -32602 and [0,1)/[L,L+1)/[L,L)/inv/max."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    lock_2b = indexer_golden_pair.matrix.locks["prefix_1"]  # output_data="0x0102" (2B)
    lock_0b = indexer_golden_pair.matrix.locks["empty"]  # output_data="0x" (0B)
    methods = ("get_cells", "get_cells_capacity") + (
        ("get_transactions",) if backend == "rich_indexer" else ()
    )

    for method in methods:
        _assert_invalid_range_rejected(rpc, method, lock_2b, "output_data_len_range")

        # [0, 1) matches 0-byte data cell
        res_zero = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_0b,
                    script_search_mode="exact",
                    filter={"output_data_len_range": ["0x0", "0x1"]},
                ),
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert res_zero is not None and int(res_zero["capacity"], 16) > 0
        else:
            assert res_zero["objects"]

        # [2, 3) matches 2-byte data cell
        res_exact = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_2b,
                    script_search_mode="exact",
                    filter={"output_data_len_range": ["0x2", "0x3"]},
                ),
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert res_exact is not None and int(res_exact["capacity"], 16) > 0
        else:
            assert res_exact["objects"]

        # Equal [2, 2) and inverted [7, 2) silently return empty
        for empty_range in (["0x2", "0x2"], ["0x7", "0x2"]):
            res_empty = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key(
                        lock_2b,
                        script_search_mode="exact",
                        filter={"output_data_len_range": empty_range},
                    ),
                ),
                method,
                backend,
            )
            _assert_empty_search_result(res_empty, method, backend)

        # Wide [0, u64::MAX] succeeds
        _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_2b,
                    filter={"output_data_len_range": ["0x0", U64_MAX_HEX]},
                ),
            ),
            method,
            backend,
        )


# TEST-MAP: IDX-IN-19
@pytest.mark.atomic_ids("IDX-IN-19")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_19_filter_output_capacity_range_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-19: `output_capacity_range` invalid -32602, equal/inv/u64::MAX/i64::MAX."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    lock_script = indexer_golden_pair.matrix.locks["prefix_1"]  # 200 CKB
    cap_shannon = 200 * 10**8
    methods = ("get_cells", "get_cells_capacity") + (
        ("get_transactions",) if backend == "rich_indexer" else ()
    )

    for method in methods:
        _assert_invalid_range_rejected(
            rpc, method, lock_script, "output_capacity_range"
        )

        # Exact half-open [cap, cap + 1) hits
        res_hit = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_script,
                    script_search_mode="exact",
                    filter={
                        "output_capacity_range": [
                            hex(cap_shannon),
                            hex(cap_shannon + 1),
                        ]
                    },
                ),
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert res_hit is not None and int(res_hit["capacity"], 16) == cap_shannon
        else:
            assert res_hit["objects"]

        # Empty boundaries: [0, 0], [cap, cap], [cap+1, cap], [i64::MAX, u64::MAX]
        for empty_range in (
            ["0x0", "0x0"],
            [hex(cap_shannon), hex(cap_shannon)],
            [hex(cap_shannon + 1), hex(cap_shannon)],
            [I64_MAX_HEX, U64_MAX_HEX],
        ):
            res_empty = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key(
                        lock_script,
                        script_search_mode="exact",
                        filter={"output_capacity_range": empty_range},
                    ),
                ),
                method,
                backend,
            )
            _assert_empty_search_result(res_empty, method, backend)

        # Wide [0, u64::MAX] succeeds
        res_wide = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_script,
                    script_search_mode="exact",
                    filter={"output_capacity_range": ["0x0", U64_MAX_HEX]},
                ),
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert res_wide is not None and int(res_wide["capacity"], 16) == cap_shannon
        else:
            assert res_wide["objects"]


# TEST-MAP: IDX-IN-20
@pytest.mark.atomic_ids("IDX-IN-20")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_20_filter_block_range_half_open_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-20: `block_range` invalid -32602 and half-open [from, to) across 3 RPCs."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    lock_script = indexer_golden_pair.matrix.locks["prefix_1"]
    wave1_h = indexer_golden_pair.matrix.wave_heights["wave1"]
    tip_h = indexer_golden_pair.tip_number
    empty_ranges = (
        ["0x0", "0x0"],
        ["0x0", "0x1"],
        [hex(wave1_h), hex(wave1_h)],
        [hex(wave1_h + 2), hex(wave1_h)],
        [hex(tip_h + 1), hex(tip_h + 10)],
    )

    for method in SEARCH_KEY_METHODS:
        _assert_invalid_range_rejected(rpc, method, lock_script, "block_range")

        res_hit = _assert_search_ok_schema(
            _call_search_method(
                rpc,
                method,
                _make_search_key(
                    lock_script,
                    script_search_mode="exact",
                    filter={"block_range": [hex(wave1_h), hex(wave1_h + 1)]},
                ),
            ),
            method,
            backend,
        )
        if method == "get_cells_capacity":
            assert res_hit is not None and int(res_hit["capacity"], 16) > 0
        else:
            assert res_hit["objects"]
            assert all(
                int(item["block_number"], 16) == wave1_h for item in res_hit["objects"]
            )

        for rng in empty_ranges:
            res_empty = _assert_search_ok_schema(
                _call_search_method(
                    rpc,
                    method,
                    _make_search_key(
                        lock_script,
                        script_search_mode="exact",
                        filter={"block_range": rng},
                    ),
                ),
                method,
                backend,
            )
            _assert_empty_search_result(res_empty, method, backend)

        baseline = _assert_search_ok_schema(
            _call_search_method(
                rpc, method, _make_search_key(lock_script, script_search_mode="exact")
            ),
            method,
            backend,
        )
        for wide_range in (["0x0", hex(tip_h + 1000)], ["0x0", U64_MAX_HEX]):
            assert (
                _assert_search_ok_schema(
                    _call_search_method(
                        rpc,
                        method,
                        _make_search_key(
                            lock_script,
                            script_search_mode="exact",
                            filter={"block_range": wide_range},
                        ),
                    ),
                    method,
                    backend,
                )
                == baseline
            )


# TEST-MAP: IDX-IN-21
@pytest.mark.atomic_ids("IDX-IN-21")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_21_get_transactions_4_unsupported_filters_divergence(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-21: RocksDB `get_transactions` rejects 4 filter subfields; RichIndexer allows."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    lock_script = indexer_golden_pair.matrix.locks["history_lock"]

    for grouped in (False, True):
        for field_name, field_val in UNSUPPORTED_ROCKSDB_TX_FILTERS:
            key = _make_search_key(
                lock_script,
                group_by_transaction=grouped,
                filter={field_name: field_val},
            )
            resp = rpc.call_full("get_transactions", [key, "asc", "0x20"])
            if backend == "indexer":
                _assert_indexer_error(
                    resp, f"doesn't support search_key.filter.{field_name}"
                )
            else:
                _assert_search_ok_schema(
                    resp, "get_transactions", backend, grouped=grouped
                )


# TEST-MAP: IDX-IN-22
@pytest.mark.atomic_ids("IDX-IN-22")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_22_get_transactions_output_data_filter_mode_alone(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-22: `get_transactions` with only `output_data_filter_mode` succeeds on both."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    lock_script = indexer_golden_pair.matrix.locks["history_lock"]

    baseline = _assert_search_ok_schema(
        rpc.call_full(
            "get_transactions", [_make_search_key(lock_script), "asc", "0x20"]
        ),
        "get_transactions",
        backend,
    )
    assert baseline["objects"]

    for mode in ("prefix", "exact", "partial"):
        key = _make_search_key(lock_script, filter={"output_data_filter_mode": mode})
        got = _assert_search_ok_schema(
            rpc.call_full("get_transactions", [key, "asc", "0x20"]),
            "get_transactions",
            backend,
        )
        assert got == baseline


# TEST-MAP: IDX-IN-23
@pytest.mark.atomic_ids("IDX-IN-23")
def test_idx_in_23_rocksdb_business_validation_precedence(
    indexer_golden_pair: IndexerGoldenPair,
) -> None:
    """IDX-IN-23: Exact RocksDB business-rule validation order in get_cells vs get_txs."""
    rpc = indexer_golden_pair.indexer_rpc
    lock_script = indexer_golden_pair.matrix.locks["history_lock"]

    # 1. get_cells: `partial` (service.rs:200) precedes `limit == 0` (service.rs:213)
    partial_key = _make_search_key(lock_script, script_search_mode="partial")
    _assert_indexer_error(
        rpc.call_full("get_cells", [partial_key, "asc", "0x0"]),
        "partial search mode",
    )

    # 2. get_transactions: `limit == 0` (service.rs:389) precedes `partial` (L399)!
    _assert_indexer_error(
        rpc.call_full("get_transactions", [partial_key, "asc", "0x0"]),
        "limit should be greater than 0",
    )

    # 3. get_transactions: `partial` (L399) precedes unsupported filter checks (L420)
    partial_with_filter = _make_search_key(
        lock_script,
        script_search_mode="partial",
        filter={"script_len_range": ["0x0", "0x100"]},
    )
    _assert_indexer_error(
        rpc.call_full("get_transactions", [partial_with_filter, "asc", "0x10"]),
        "partial search mode",
    )

    # 4. get_transactions: strict cascade order of 4 unsupported filters (L420-439)
    for start_idx, (expected_field, _) in enumerate(UNSUPPORTED_ROCKSDB_TX_FILTERS):
        subset = dict(UNSUPPORTED_ROCKSDB_TX_FILTERS[start_idx:])
        key = _make_search_key(lock_script, filter=subset)
        _assert_indexer_error(
            rpc.call_full("get_transactions", [key, "asc", "0x10"]),
            f"search_key.filter.{expected_field}",
        )


# ===========================================================================
# 2.4 Pagination Params (`order` / `limit` / `after`) & Full-Stack Precedence
# ===========================================================================


# TEST-MAP: IDX-IN-24
@pytest.mark.atomic_ids("IDX-IN-24")
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("method", PAGINATED_METHODS)
def test_idx_in_24_order_enum_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str, method: str
) -> None:
    """IDX-IN-24: `order` accepts only 'asc'/'desc'; case/unknown/null -> -32602."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    key = _make_search_key(indexer_golden_pair.matrix.locks["page_lock"])

    for valid_order in ("asc", "desc"):
        page = _assert_search_ok_schema(
            rpc.call_full(method, [key, valid_order, "0x10"]),
            method,
            backend,
        )
        assert page["objects"]

    invalid_orders = [
        val for _, val in INVALID_ENUM_CASES(("asc", "desc"), include_none=True)
    ] + ["ascending", "descending"]
    for bad_order in invalid_orders:
        assert_jsonrpc_error(rpc.call_full(method, [key, bad_order, "0x10"]), -32602)


# TEST-MAP: IDX-IN-25
@pytest.mark.atomic_ids("IDX-IN-25")
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("method", PAGINATED_METHODS)
def test_idx_in_25_limit_uint32_and_zero_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str, method: str
) -> None:
    """IDX-IN-25: `limit` 0x0 -> -1200; invalid Uint32 -> -32602; 0x+1/u32::MAX valid."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    key = _make_search_key(indexer_golden_pair.matrix.locks["page_lock"])

    # Valid: 0x1, 0xa, 0xffffffff (u32::MAX with default unlimited request_limit)
    page_1 = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x1"]), method, backend
    )
    assert len(page_1["objects"]) == 1
    page_10 = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0xa"]), method, backend
    )
    page_max = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0xffffffff"]), method, backend
    )
    assert page_10 == page_max and len(page_max["objects"]) == 7

    # Rust `+` sign pass-through: "0x+1" == "0x1"
    for plus_val in RUST_PLUS_SIGN_UINT_CASES:
        page_plus = _assert_search_ok_schema(
            rpc.call_full(method, [key, "asc", plus_val]), method, backend
        )
        assert page_plus == page_1

    # Business invalid: "0x0" -> -1200
    _assert_indexer_error(
        rpc.call_full(method, [key, "asc", "0x0"]),
        "limit should be greater than 0",
    )

    # Encoding invalid -> -32602
    for _, bad_limit in list(INVALID_UINT32_CASES) + [("null", None)]:
        assert_jsonrpc_error(rpc.call_full(method, [key, "asc", bad_limit]), -32602)


# TEST-MAP: IDX-IN-27
@pytest.mark.atomic_ids("IDX-IN-27")
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("method", PAGINATED_METHODS)
def test_idx_in_27_after_cursor_type_and_hex_boundaries(
    indexer_golden_pair: IndexerGoldenPair, backend: str, method: str
) -> None:
    """IDX-IN-27: `after` accepts omit/null and rejects invalid JsonBytes (-32602)."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    key = _make_search_key(indexer_golden_pair.matrix.locks["page_lock"])

    res_omit = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x5"]), method, backend
    )
    res_null = _assert_search_ok_schema(
        rpc.call_full(method, [key, "asc", "0x5", None]), method, backend
    )
    assert res_omit == res_null and len(res_omit["objects"]) == 5

    invalid_afters = [val for _, val in INVALID_JSON_BYTES_CASES] + ["0x0", 0]
    for bad_after in invalid_afters:
        assert_jsonrpc_error(
            rpc.call_full(method, [key, "asc", "0x5", bad_after]),
            -32602,
        )


# TEST-MAP: IDX-IN-28
@pytest.mark.atomic_ids("IDX-IN-28")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_28_after_empty_hex_0x_dual_backend_divergence(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-28: `after='0x'` returns empty on RocksDB vs -1200 on RichIndexer."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]

    targets = (
        ("get_cells", _make_search_key(script), False),
        (
            "get_transactions",
            _make_search_key(script, group_by_transaction=False),
            False,
        ),
        ("get_transactions", _make_search_key(script, group_by_transaction=True), True),
    )
    for method, key, grouped in targets:
        # Confirm non-empty baseline with after=None so empty result proves non-equivalence
        baseline = _assert_search_ok_schema(
            rpc.call_full(method, [key, "asc", "0x10", None]),
            method,
            backend,
            grouped=grouped,
        )
        assert baseline["objects"]

        for order in ("asc", "desc"):
            resp = rpc.call_full(method, [key, order, "0x10", "0x"])
            if backend == "indexer":
                page = _assert_search_ok_schema(resp, method, backend, grouped=grouped)
                assert page["objects"] == [], (
                    f"RocksDB {method}({order}, after='0x') must return empty "
                    f"(not equivalent to null), got {page!r}"
                )
            else:
                _assert_indexer_error(resp)


# TEST-MAP: IDX-IN-29
@pytest.mark.atomic_ids("IDX-IN-29")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_29_malformed_and_extreme_after_cursor_divergence(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-29: Truncated/oversized/forged cursors: RocksDB 200 OK vs RichIndexer length check."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]
    targets = (
        ("get_cells", _make_search_key(script), False, 8),
        (
            "get_transactions",
            _make_search_key(script, group_by_transaction=False),
            False,
            12,
        ),
        (
            "get_transactions",
            _make_search_key(script, group_by_transaction=True),
            True,
            8,
        ),
    )

    for method, key, grouped, rich_valid_len in targets:
        first_page = _assert_search_ok_schema(
            rpc.call_full(method, [key, "asc", "0x1"]),
            method,
            backend,
            grouped=grouped,
        )
        truncated = "0x" + bytes.fromhex(first_page["last_cursor"][2:])[:-1].hex()
        probes = [truncated] + [
            "0x" + "aa" * byte_len
            for byte_len in (1, 7, 8, 9, 11, 12, 13, 64)
            if not (backend == "rich_indexer" and byte_len == rich_valid_len)
        ]
        for bad_cursor in probes:
            resp = rpc.call_full(method, [key, "asc", "0x10", bad_cursor])
            if backend == "indexer":
                _assert_search_ok_schema(resp, method, backend, grouped=grouped)
            else:
                _assert_indexer_error(resp)

    if backend == "rich_indexer":
        _verify_rich_indexer_extreme_cursors(rpc, script)


def _verify_rich_indexer_extreme_cursors(
    rpc: RPCClient, script: Dict[str, Any]
) -> None:
    """Verify valid-length extreme 8B/12B forged cursors on SQLite RichIndexer."""
    i64_max_cur = "0x" + struct.pack("<q", (1 << 63) - 1).hex()
    neg_cursors = (
        "0x" + struct.pack("<q", -(1 << 63)).hex(),
        "0x" + struct.pack("<q", -1).hex(),
    )

    for method, grouped in (("get_cells", False), ("get_transactions", True)):
        key = _make_search_key(script, group_by_transaction=grouped)
        all_asc = _assert_search_ok_schema(
            rpc.call_full(method, [key, "asc", "0x20"]),
            method,
            "rich_indexer",
            grouped=grouped,
        )["objects"]
        assert (
            _assert_search_ok_schema(
                rpc.call_full(method, [key, "asc", "0x20", i64_max_cur]),
                method,
                "rich_indexer",
                grouped=grouped,
            )["objects"]
            == []
        )
        for neg_cur in neg_cursors:
            assert (
                _assert_search_ok_schema(
                    rpc.call_full(method, [key, "asc", "0x20", neg_cur]),
                    method,
                    "rich_indexer",
                    grouped=grouped,
                )["objects"]
                == all_asc
            )
            assert (
                _assert_search_ok_schema(
                    rpc.call_full(method, [key, "desc", "0x20", neg_cur]),
                    method,
                    "rich_indexer",
                    grouped=grouped,
                )["objects"]
                == []
            )

    # 12B ungrouped cursor with negative offset (-1): SQLite accepts OFFSET -1 cleanly
    ungrouped_key = _make_search_key(script, group_by_transaction=False)
    first_tx_page = _assert_search_ok_schema(
        rpc.call_full("get_transactions", [ungrouped_key, "asc", "0x1"]),
        "get_transactions",
        "rich_indexer",
        grouped=False,
    )
    first_tx_id = struct.unpack("<qi", bytes.fromhex(first_tx_page["last_cursor"][2:]))[
        0
    ]
    for tx_id in (0, first_tx_id):
        neg_offset_cur = "0x" + struct.pack("<qi", tx_id, -1).hex()
        _assert_search_ok_schema(
            rpc.call_full(
                "get_transactions", [ungrouped_key, "asc", "0x10", neg_offset_cur]
            ),
            "get_transactions",
            "rich_indexer",
            grouped=False,
        )


# TEST-MAP: IDX-IN-30
@pytest.mark.atomic_ids("IDX-IN-30")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_30_cursor_reuse_across_order_and_search_key(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-30: Reusing valid cursor with flipped order or different search_key."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    locks = indexer_golden_pair.matrix.locks
    page_key = _make_search_key(locks["page_lock"], script_search_mode="exact")

    # Part 1a: asc -> desc reversal on get_cells (7 cells total)
    full_asc = _assert_search_ok_schema(
        rpc.call_full("get_cells", [page_key, "asc", "0x20"]), "get_cells", backend
    )
    assert len(full_asc["objects"]) == 7

    p1_cur = _assert_search_ok_schema(
        rpc.call_full("get_cells", [page_key, "asc", "0x3"]), "get_cells", backend
    )["last_cursor"]
    rev_before = _assert_search_ok_schema(
        rpc.call_full("get_cells", [page_key, "desc", "0x20", p1_cur]),
        "get_cells",
        backend,
    )["objects"]
    assert [c["out_point"] for c in rev_before] == [
        c["out_point"] for c in reversed(full_asc["objects"][:2])
    ]

    # Part 1b: asc -> desc reversal on get_transactions(grouped=True) (2 txs: wave2a & wave3)
    # RocksDB cursor is per-cell (last io of wave3 -> desc skips only that 1 io, yielding
    # wave3 with 4 remaining cells + wave2a); RichIndexer cursor is per-tx tx_id -> [wave2a].
    tx_key = _make_search_key(
        locks["page_lock"], script_search_mode="exact", group_by_transaction=True
    )
    full_txs = _assert_search_ok_schema(
        rpc.call_full("get_transactions", [tx_key, "asc", "0x10"]),
        "get_transactions",
        backend,
        grouped=True,
    )
    assert len(full_txs["objects"]) == 2
    rev_txs = _assert_search_ok_schema(
        rpc.call_full(
            "get_transactions", [tx_key, "desc", "0x10", full_txs["last_cursor"]]
        ),
        "get_transactions",
        backend,
        grouped=True,
    )["objects"]
    if backend == "indexer":
        assert [t["tx_hash"] for t in rev_txs] == [
            full_txs["objects"][1]["tx_hash"],
            full_txs["objects"][0]["tx_hash"],
        ]
        assert len(rev_txs[0]["cells"]) == len(full_txs["objects"][1]["cells"]) - 1
    else:
        assert [t["tx_hash"] for t in rev_txs] == [full_txs["objects"][0]["tx_hash"]]

    # Part 2: Cross-script reuse (Script A cursor from Wave 1 -> Script B in Wave 2a/3)
    wave1_key = _make_search_key(locks["prefix_2"], script_search_mode="exact")
    wave1_cur = _assert_search_ok_schema(
        rpc.call_full("get_cells", [wave1_key, "asc", "0x1"]), "get_cells", backend
    )["last_cursor"]
    cross_res = _assert_search_ok_schema(
        rpc.call_full("get_cells", [page_key, "asc", "0x20", wave1_cur]),
        "get_cells",
        backend,
    )["objects"]
    if backend == "indexer":
        assert cross_res == []
    else:
        assert len(cross_res) == 7

    # Wave 3 cursor passed back to Wave 1 script yields empty on both backends
    assert (
        _assert_search_ok_schema(
            rpc.call_full(
                "get_cells", [wave1_key, "asc", "0x20", full_asc["last_cursor"]]
            ),
            "get_cells",
            backend,
        )["objects"]
        == []
    )


# TEST-MAP: IDX-IN-31
@pytest.mark.atomic_ids("IDX-IN-31")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_in_31_cross_method_and_cross_grouping_cursor_misuse(
    indexer_golden_pair: IndexerGoldenPair, backend: str
) -> None:
    """IDX-IN-31: Cross-endpoint & grouped/ungrouped cursor reuse divergence."""
    rpc = _rpc_for(indexer_golden_pair, backend)
    script = indexer_golden_pair.matrix.locks["page_lock"]
    cells_key = _make_search_key(script, script_search_mode="exact")
    tx_ungrp_key = _make_search_key(
        script, script_search_mode="exact", group_by_transaction=False
    )
    tx_grp_key = _make_search_key(
        script, script_search_mode="exact", group_by_transaction=True
    )

    cells_cur = _assert_search_ok_schema(
        rpc.call_full("get_cells", [cells_key, "asc", "0x1"]), "get_cells", backend
    )["last_cursor"]
    tx_ungrp_cur = _assert_search_ok_schema(
        rpc.call_full("get_transactions", [tx_ungrp_key, "asc", "0x1"]),
        "get_transactions",
        backend,
        grouped=False,
    )["last_cursor"]
    tx_grp_cur = _assert_search_ok_schema(
        rpc.call_full("get_transactions", [tx_grp_key, "asc", "0x1"]),
        "get_transactions",
        backend,
        grouped=True,
    )["last_cursor"]

    # 1. get_cells cursor (8B) -> get_transactions(grouped=False, 12B)
    r_cells_to_ungrp = rpc.call_full(
        "get_transactions", [tx_ungrp_key, "asc", "0x10", cells_cur]
    )
    # 2. get_cells cursor (8B) -> get_transactions(grouped=True, 8B)
    r_cells_to_grp = rpc.call_full(
        "get_transactions", [tx_grp_key, "asc", "0x10", cells_cur]
    )
    # 3. get_transactions(ungrouped, 12B) -> get_transactions(grouped=True, 8B)
    r_ungrp_to_grp = rpc.call_full(
        "get_transactions", [tx_grp_key, "asc", "0x10", tx_ungrp_cur]
    )
    # 4. get_transactions(ungrouped, 12B) -> get_cells (8B)
    r_ungrp_to_cells = rpc.call_full(
        "get_cells", [cells_key, "asc", "0x10", tx_ungrp_cur]
    )
    # 5. get_transactions(grouped, 8B) -> get_cells (8B)
    r_grp_to_cells = rpc.call_full("get_cells", [cells_key, "asc", "0x10", tx_grp_cur])

    if backend == "indexer":
        # Different RocksDB table prefixes (64 vs 128) cleanly yield empty results
        assert (
            _assert_search_ok_schema(r_cells_to_ungrp, "get_transactions", backend)[
                "objects"
            ]
            == []
        )
        assert (
            _assert_search_ok_schema(
                r_cells_to_grp, "get_transactions", backend, grouped=True
            )["objects"]
            == []
        )
        assert (
            _assert_search_ok_schema(r_ungrp_to_cells, "get_cells", backend)["objects"]
            == []
        )
        assert (
            _assert_search_ok_schema(r_grp_to_cells, "get_cells", backend)["objects"]
            == []
        )
        # Same RocksDB prefix (128) between ungrouped & grouped returns 200 OK valid schema
        _assert_search_ok_schema(
            r_ungrp_to_grp, "get_transactions", backend, grouped=True
        )
    else:
        # 8B <-> 12B mismatch strictly returns -1200
        _assert_indexer_error(r_cells_to_ungrp)
        _assert_indexer_error(r_ungrp_to_grp)
        _assert_indexer_error(r_ungrp_to_cells)
        # 8B <-> 8B (output.id vs tx_id) silently succeeds without error
        _assert_search_ok_schema(
            r_cells_to_grp, "get_transactions", backend, grouped=True
        )
        _assert_search_ok_schema(r_grp_to_cells, "get_cells", backend)


# TEST-MAP: IDX-IN-32
@pytest.mark.atomic_ids("IDX-IN-32")
def test_idx_in_32_full_stack_validation_precedence(
    indexer_golden_pair: IndexerGoldenPair,
    disabled_indexer_rpc: RPCClient,
) -> None:
    """IDX-IN-32: HTTP 405/413 > JSON -32700 > Routing -32601 > Params -32602 > -1200."""
    # 1. Disabled module routing (-32601, NOT -4!) beats malformed params (-32602)
    for method in ALL_INDEXER_METHODS:
        resp = disabled_indexer_rpc.call_full(method, ["not_a_search_key", 123, "bad"])
        assert_jsonrpc_error(resp, -32601, "Method not found")

    oversized_malformed = b"{" + b"a" * (HTTP_2MIB_LIMIT + 1024)
    valid_script = indexer_golden_pair.matrix.locks["page_lock"]
    partial_key = _make_search_key(valid_script, script_search_mode="partial")

    for backend in BACKENDS:
        rpc = _rpc_for(indexer_golden_pair, backend)

        # 2. HTTP 405 beats malformed JSON (-32700)
        get_bad = rpc.call_raw("{bad json", method="GET")
        assert get_bad.status_code == 405

        # 3. HTTP 413 (> 2 MiB body) beats malformed JSON (-32700)
        big_bad = rpc.call_raw(oversized_malformed)
        assert big_bad.status_code == 413

        # 4. Malformed JSON (-32700) beats unknown method routing (-32601)
        bad_json_unknown = rpc.call_raw(
            '{"jsonrpc": "2.0", "id": 1, "method": "nonexistent_idx_method"'
        )
        assert bad_json_unknown.status_code == 200
        assert_jsonrpc_error(bad_json_unknown.json(), -32700)

        # 5. Positional param deserialization (-32602) beats business validation (-1200)
        for method in PAGINATED_METHODS:
            # Invalid order ("ASC") + business errors (limit="0x0" + partial) -> -32602
            assert_jsonrpc_error(
                rpc.call_full(method, [partial_key, "ASC", "0x0"]),
                -32602,
            )
            # Left-to-right: invalid search_key + invalid order + limit="0x0" -> -32602
            err = assert_jsonrpc_error(
                rpc.call_full(method, ["not_an_object", "ASC", "0x0"]),
                -32602,
            )
            assert (
                "invalid type"
                in f"{err.get('message', '')} {err.get('data', '')}".lower()
            )
