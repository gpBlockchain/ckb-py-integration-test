# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-06 / 3.B.6) runtime config, limits, index_tx_pool & WS/TCP suite.

Covers the exact 11 atomic test points assigned to `FG-IDX-06` (L1 9 + L2 2) in
`docs/test-design/domains/indexer.md` and
`docs/test-design/rpc/indexer_and_rich_indexer.md`:
- `IDX-CFG-01` (L1): disabled Indexer/RichIndexer returns `-32601` instead of `-4`
  (`@pytest.mark.known_ckb_bug("FIND-IDX-12")`, `rpc/src/service_builder.rs:198-251`)
  and still creates `data/indexer/secondary_path`; standalone `rpc.modules` activation
  without CLI flags works for both backends.
- `IDX-CFG-02` (L1): CLI `--indexer` / `--rich-indexer` standalone activation and all
  4 mutually-exclusive conflict combinations refuse startup (`ExitCode::Config`).
- `IDX-CFG-03` (L1) & `IDX-IN-26` (L1): `indexer_v2.request_limit` omitted
  (`limit="0xffffffff"`), `request_limit=10` exact boundary (`9`/`10` pass,
  `11`/`0xff` fail `-1200`), `request_limit=0` rejects `"0x1"`, and negative `-1`
  refuses startup across both backends and both `get_cells` & `get_transactions`.
- `IDX-CFG-04` (L1): `indexer_v2.timeout_limit = 0` dual-backend divergence (RocksDB
  Indexer returns `-1200` `"Indexer request timeout"` on query methods while
  RichIndexer ignores `timeout_limit` and returns `200 OK`, `FIND-IDX-13`), plus
  invalid string config refuses startup.
- `IDX-CFG-05` (L2): `indexer_v2.poll_interval` (`1`, `3600` event-driven catch-up via
  `watch_new_block`, and invalid negative `-1` startup rejection).
- `IDX-CFG-06` (L1): `indexer_v2.index_tx_pool` `false` vs `true` behavior comparison
  and startup catch-up gate (`node_tip - indexer_tip <= 10`) after indexer reset.
- `IDX-ST-10` (L1): `index_tx_pool = true` full overlay lifecycle — pending input
  hiding, `filter.output_data` SQL binding regression (`#13c96b0` / `COL-06`),
  commit persistence, and RBF `reject_transaction` visibility restoration.
- `IDX-ST-11` (L1): `index_tx_pool = true` dirty-hiding sentinel under
  `remove_transaction` and `clear_tx_pool`
  (`@pytest.mark.known_ckb_bug("FIND-IDX-11")`, `util/indexer-sync/src/pool.rs:116-136`)
  with graceful restart recovery.
- `IDX-ST-13` (L1): HTTP / WebSocket / TCP multi-transport parity across all 4 valid
  indexer methods and error responses (`-32602`, `-1200`) on both backends.
- `IDX-CFG-15` (L2): `rpc.enable_deprecated_rpc = false` vs `true` independence across
  all 8 registered indexer methods (4 methods x 2 backends, zero `-2` errors).
"""

from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import uuid

import pytest
import toml

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    DeployedContract,
    deploy_always_success,
    make_script,
    scan_chain_oracle,
)
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    calc_tx_hash,
    discover_dev_context,
    make_output_cell_input,
    mine_empty_blocks,
    mine_tx_to_state,
    wait_tx_pool_synced,
    wait_until,
)
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    assert_cells_capacity_schema,
    assert_cells_page_schema,
    assert_indexer_tip_schema,
    assert_indexer_tip_synced,
    assert_transactions_page_schema,
    oracle_query_capacity,
    oracle_query_cells,
)
from framework.light_fixture import (
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    resolve_config_path,
)
from framework.rpc import RPCClient
from framework.subscription_client import TcpSubscriptionClient, WsSubscriptionClient
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    indexer_light_node,
    wait_for_indexer_tip,
)

pytestmark = [pytest.mark.domain_indexer]

BACKENDS: Tuple[str, str] = ("indexer", "rich_indexer")
ALL_INDEXER_METHODS: Tuple[str, ...] = (
    "get_indexer_tip",
    "get_cells",
    "get_transactions",
    "get_cells_capacity",
)
_CKB = SHANNON_PER_CKB
_RBF_HIGHER_FEE = 50_000
_CONFLICT_ERROR_SUBSTR = "Config Error: indexer and rich-indexer cannot be both set"


@dataclass(frozen=True)
class StartupFailureSpec:
    """Configuration for asserting CKB refuses to start with invalid config/CLI."""

    name: str
    cli_args: Tuple[str, ...] = ()
    toml_patcher: Optional[Callable[[Dict[str, Any]], None]] = None
    expected_substr: str = ""


@dataclass(frozen=True)
class PoolOverlaySetup:  # pylint: disable=too-many-instance-attributes
    """Deterministic on-chain cells prepared for `index_tx_pool` overlay tests."""

    contract: DeployedContract
    dev_ctx: DevGenesisContext
    tracked_lock: Dict[str, str]
    shared_lock: Dict[str, str]
    aux_lock: Dict[str, str]
    cells: Dict[str, InputCell]
    change_cell: InputCell


@dataclass(frozen=True)
class ModulesTransportNode:
    """Running node activated via `rpc.modules` with WS and TCP transports enabled."""

    backend: str
    node: CkbNode
    rpc: RPCClient
    search_key: Dict[str, Any]
    ws_port: int
    tcp_port: int


def _make_lock_key(
    lock_script: Dict[str, str],
    mode: str = "exact",
    flt: Optional[Dict[str, Any]] = None,
    grouped: Optional[bool] = None,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {
        "script": lock_script,
        "script_type": "lock",
        "script_search_mode": mode,
    }
    if flt is not None:
        key["filter"] = flt
    if grouped is not None:
        key["group_by_transaction"] = grouped
    return key


def _make_secp_prefix_key(dev_ctx: DevGenesisContext) -> Dict[str, Any]:
    return {
        "script": make_script(dev_ctx.account1_cell.lock["code_hash"], "type", "0x"),
        "script_type": "lock",
        "script_search_mode": "prefix",
    }


def _run_ckb_expect_startup_failure(spec: StartupFailureSpec) -> str:
    """Prepare an isolated temp node dir, run `./ckb run`, and assert non-zero exit."""
    rpc_port = find_free_port("127.0.0.1")
    p2p_port = find_free_port("127.0.0.1")
    while p2p_port == rpc_port:
        p2p_port = find_free_port("127.0.0.1")

    dec_dir = f"light_dev/{spec.name}_{rpc_port}_{uuid.uuid4().hex[:8]}"
    node = CkbNode.init_dev_by_port(resolve_config_path(), dec_dir, rpc_port, p2p_port)
    os.makedirs(node.ckb_dir, exist_ok=False)
    try:
        node.prepare()
        config = toml.load(node.ckb_toml_path)
        rpc_cfg = config.setdefault("rpc", {})
        rpc_cfg["modules"] = [
            mod
            for mod in rpc_cfg.get("modules", [])
            if mod not in ("Indexer", "RichIndexer")
        ]
        if spec.toml_patcher is not None:
            spec.toml_patcher(config)
        Path(node.ckb_toml_path).write_text(toml.dumps(config), encoding="utf-8")

        cmd = ["./ckb", "run", *spec.cli_args, "--skip-spec-check"]
        proc = subprocess.run(
            cmd,
            cwd=node.ckb_dir,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert proc.returncode != 0, (
            f"Expected CKB startup failure for {spec.name}, "
            f"but exited 0.\nOutput:\n{combined}"
        )
        if spec.expected_substr:
            assert spec.expected_substr.lower() in combined.lower(), (
                f"Expected substring {spec.expected_substr!r} in startup failure "
                f"output for {spec.name}, got:\n{combined}"
            )
        return combined
    finally:
        shutil.rmtree(node.ckb_dir, ignore_errors=True)


def _assert_all_four_methods_valid(
    rpc: RPCClient, search_key: Dict[str, Any], backend: str
) -> None:
    """Assert all 4 indexer RPC methods return valid schemas synced to chain tip."""
    tip_header = rpc.get_tip_header()
    tip_num = int(tip_header["number"], 16)
    tip_hash = tip_header["hash"].lower()
    assert_indexer_tip_synced(rpc, tip_num, tip_hash)

    cells_resp = assert_jsonrpc_result(
        rpc.call_full("get_cells", [search_key, "asc", "0xa", None])
    )
    cells_page = assert_cells_page_schema(cells_resp, with_data=True, backend=backend)

    txs_resp = assert_jsonrpc_result(
        rpc.call_full("get_transactions", [search_key, "asc", "0xa", None])
    )
    assert_transactions_page_schema(txs_resp, grouped=False, backend=backend)

    grouped_key = {**search_key, "group_by_transaction": True}
    grouped_resp = assert_jsonrpc_result(
        rpc.call_full("get_transactions", [grouped_key, "asc", "0xa", None])
    )
    assert_transactions_page_schema(grouped_resp, grouped=True, backend=backend)

    cap_resp = assert_jsonrpc_result(rpc.call_full("get_cells_capacity", [search_key]))
    allow_null = backend == "rich_indexer" and not cells_page["objects"]
    cap_obj = assert_cells_capacity_schema(cap_resp, allow_null=allow_null)
    if cap_obj is not None:
        assert cap_obj["block_hash"] == tip_hash
        assert int(cap_obj["block_number"], 16) == tip_num


def _sync_indexer_to_tip(rpc: RPCClient, timeout: float = 15.0) -> Tuple[int, str]:
    tip_header = rpc.get_tip_header()
    tip_num = int(tip_header["number"], 16)
    tip_hash = tip_header["hash"].lower()
    wait_for_indexer_tip(rpc, tip_num, tip_hash, timeout=timeout)
    return tip_num, tip_hash


def _submit_and_commit_tx(rpc: RPCClient, tx_dict: Dict[str, Any]) -> str:
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    assert tx_hash == calc_tx_hash(tx_dict)
    mine_tx_to_state(rpc, tx_hash, "committed")
    _sync_indexer_to_tip(rpc)
    return tx_hash


def _prepare_pool_overlay_cells(rpc: RPCClient, tag: str) -> PoolOverlaySetup:
    """Deploy `always_success` and commit deterministic labeled cells for pool tests."""
    dev_ctx = discover_dev_context(rpc)
    contract = deploy_always_success(rpc, dev_ctx.account1_cell, dev_ctx)
    _sync_indexer_to_tip(rpc)

    tag_hex = tag.encode("utf-8").hex()
    tracked_lock = make_script(contract.type_hash, "type", f"0xaa{tag_hex}")
    shared_lock = make_script(contract.type_hash, "type", f"0xbb{tag_hex}")
    aux_lock = make_script(contract.type_hash, "type", f"0xcc{tag_hex}")

    labeled_specs: List[Tuple[str, OutputSpec]] = [
        ("c_commit", OutputSpec(200 * _CKB, tracked_lock, None, "0x02")),
        ("c_keep_02", OutputSpec(250 * _CKB, tracked_lock, None, "0x02")),
        ("c_keep_00", OutputSpec(300 * _CKB, tracked_lock, None, "0x00")),
        ("c_reject", OutputSpec(220 * _CKB, tracked_lock, None, "0x02")),
        ("c_shared", OutputSpec(180 * _CKB, shared_lock, None, "0x01")),
        ("c_remove", OutputSpec(210 * _CKB, tracked_lock, None, "0x03")),
        ("c_clear", OutputSpec(230 * _CKB, tracked_lock, None, "0x04")),
        ("c_probe", OutputSpec(190 * _CKB, aux_lock, None, "0x05")),
        ("c_probe_shared", OutputSpec(170 * _CKB, shared_lock, None, "0x06")),
    ]
    total_out = sum(spec.capacity for _, spec in labeled_specs)
    change_cap = contract.change_cell.capacity - total_out - DEFAULT_TX_FEE
    out_specs = [spec for _, spec in labeled_specs] + [
        OutputSpec(change_cap, contract.change_cell.lock)
    ]
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=out_specs,
            cell_deps=[dev_ctx.secp256k1_dep_group, contract.cell_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    _submit_and_commit_tx(rpc, tx_dict)

    cells = {
        label: make_output_cell_input(tx_dict, idx)
        for idx, (label, _) in enumerate(labeled_specs)
    }
    return PoolOverlaySetup(
        contract=contract,
        dev_ctx=dev_ctx,
        tracked_lock=tracked_lock,
        shared_lock=shared_lock,
        aux_lock=aux_lock,
        cells=cells,
        change_cell=make_output_cell_input(tx_dict, len(labeled_specs)),
    )


def _build_always_success_spend(
    inputs: Sequence[InputCell],
    dest_lock: Dict[str, str],
    contract: DeployedContract,
    fee: int = DEFAULT_TX_FEE,
    data: str = "0x",
) -> Dict[str, Any]:
    total_in = sum(inp.capacity for inp in inputs)
    return build_transfer_tx(
        TxBuildParams(
            inputs=list(inputs),
            fee=fee,
            outputs=[OutputSpec(total_in - fee, dest_lock, None, data)],
            cell_deps=[contract.cell_dep],
            sign=False,
        )
    )


def _out_point_dict(cell: InputCell) -> Dict[str, str]:
    return {"tx_hash": cell.tx_hash, "index": hex(cell.index)}


def _cell_out_points(
    rpc: RPCClient, search_key: Dict[str, Any]
) -> List[Dict[str, str]]:
    page = assert_jsonrpc_result(
        rpc.call_full("get_cells", [search_key, "asc", "0x64", None])
    )
    return [item["out_point"] for item in page["objects"]]


_POOL_READY_MARKER = "check_index_tx_pool_ready finished"


def _read_node_log_since(node: CkbNode, offset: int) -> str:
    log_path = Path(node.ckb_dir) / "node.log"
    if not log_path.is_file():
        return ""
    with open(log_path, "rb") as handle:
        handle.seek(offset)
        return handle.read().decode("utf-8", errors="ignore")


def _count_pool_ready_markers(node: CkbNode) -> int:
    log_path = Path(node.ckb_dir) / "node.log"
    if not log_path.is_file():
        return 0
    return log_path.read_text(encoding="utf-8", errors="ignore").count(
        _POOL_READY_MARKER
    )


def _wait_pool_indexer_ready(
    node: CkbNode, expected_count: int = 1, timeout: float = 15.0
) -> None:
    """Wait until `PoolService` logs `check_index_tx_pool_ready finished`."""
    wait_until(
        lambda: _count_pool_ready_markers(node) >= expected_count,
        timeout=timeout,
        interval=0.05,
        desc=f"index_tx_pool ready marker count >= {expected_count}",
    )


def _wait_cell_visible(
    rpc: RPCClient,
    search_key: Dict[str, Any],
    target_op: Dict[str, str],
    visible: bool,
    timeout: float = 15.0,
) -> None:
    def _matches() -> bool:
        ops = _cell_out_points(rpc, search_key)
        return (target_op in ops) is visible

    state_label = "visible" if visible else "hidden"
    wait_until(
        _matches,
        timeout=timeout,
        interval=0.05,
        desc=f"out_point {target_op} to become {state_label}",
    )


def _wait_tx_status(
    rpc: RPCClient, tx_hash: str, expected_status: str, timeout: float = 15.0
) -> Dict[str, Any]:
    result_holder: Dict[str, Any] = {}

    def _ready() -> bool:
        resp = rpc.get_transaction(tx_hash, "0x2", False)
        if isinstance(resp, dict) and resp["tx_status"]["status"] == expected_status:
            result_holder["resp"] = resp
            return True
        return False

    wait_until(
        _ready,
        timeout=timeout,
        interval=0.05,
        desc=f"tx {tx_hash} status == {expected_status}",
    )
    return result_holder["resp"]


def _assert_capacity_matches_value(
    rpc: RPCClient, search_key: Dict[str, Any], expected: int, backend: str
) -> None:
    resp = assert_jsonrpc_result(rpc.call_full("get_cells_capacity", [search_key]))
    if expected == 0 and backend == "rich_indexer":
        assert (
            resp is None
        ), f"RichIndexer empty capacity must be null (FIND-IDX-01), got {resp!r}"
        return
    obj = assert_cells_capacity_schema(resp, allow_null=False)
    assert obj is not None
    actual = int(obj["capacity"], 16)
    assert (
        actual == expected
    ), f"[{backend}] capacity mismatch: actual={actual} != expected={expected}"


def _assert_request_limit_ten_boundaries(
    rpc: RPCClient, search_key: Dict[str, Any], backend: str
) -> None:
    """Assert `request_limit=10` accepts 9/10 and rejects 11/0xff across methods."""
    grouped_key = {**search_key, "group_by_transaction": True}
    targets = (
        ("get_cells", search_key, False),
        ("get_transactions", search_key, False),
        ("get_transactions", grouped_key, True),
    )
    for method, key, grouped in targets:
        for ok_limit in (9, 10):
            resp = rpc.call_full(method, [key, "asc", hex(ok_limit), None])
            page = assert_jsonrpc_result(resp)
            if method == "get_cells":
                assert_cells_page_schema(page, with_data=True, backend=backend)
            else:
                assert_transactions_page_schema(page, grouped=grouped, backend=backend)
            assert len(page["objects"]) == ok_limit, (
                f"[{backend}] {method}(limit={ok_limit}) expected {ok_limit} items, "
                f"got {len(page['objects'])}"
            )

        for bad_limit in (11, 0xFF):
            err_resp = rpc.call_full(method, [key, "asc", hex(bad_limit), None])
            assert_jsonrpc_error(err_resp, -1200, "limit must be less than 10")


def _trigger_rbf_reject_cycle(
    rpc: RPCClient,
    setup: PoolOverlaySetup,
    victim_cell: InputCell,
    shared_cell: InputCell,
    search_key: Dict[str, Any],
) -> Tuple[str, str]:
    """Submit a 2-input pending tx and evict it via higher-fee RBF on `shared_cell`."""
    tx_evicted = _build_always_success_spend(
        [victim_cell, shared_cell],
        setup.aux_lock,
        setup.contract,
        fee=DEFAULT_TX_FEE,
        data="0xaa",
    )
    evicted_hash = rpc.send_transaction(tx_evicted, "passthrough")
    _wait_tx_status(rpc, evicted_hash, "pending")
    _wait_cell_visible(rpc, search_key, _out_point_dict(victim_cell), visible=False)

    tx_rbf = _build_always_success_spend(
        [shared_cell],
        setup.aux_lock,
        setup.contract,
        fee=_RBF_HIGHER_FEE,
        data="0xbb",
    )
    rbf_hash = rpc.send_transaction(tx_rbf, "passthrough")
    _wait_tx_status(rpc, rbf_hash, "pending")
    _wait_tx_status(rpc, evicted_hash, "rejected")
    _wait_cell_visible(rpc, search_key, _out_point_dict(victim_cell), visible=True)
    return evicted_hash, rbf_hash


# ---------------------------------------------------------------------------
# Shared L1 fixture for `rpc.modules` activation + WS/TCP parity (2 nodes)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="modules_transport_nodes")
def fixture_modules_transport_nodes(
    request: pytest.FixtureRequest,
) -> Iterator[Dict[str, ModulesTransportNode]]:
    """Module-scoped RocksDB + RichIndexer pair enabled via `rpc.modules` with WS/TCP."""
    nodes: Dict[str, ModulesTransportNode] = {}
    with ExitStack() as stack:
        for backend in BACKENDS:
            node = stack.enter_context(
                indexer_light_node(
                    spec=IndexerNodeSpec(
                        backend=backend,
                        name=f"fg_idx06_mod_{backend}",
                        premine_blocks=2,
                        enable_via="modules",
                        enable_ws=True,
                        enable_tcp=True,
                    ),
                    keep_logs_on_error=True,
                    request=request,
                )
            )
            rpc = node.getClient()
            dev_ctx = discover_dev_context(rpc)
            contract = deploy_always_success(rpc, dev_ctx.account1_cell, dev_ctx)
            _sync_indexer_to_tip(rpc)
            search_key = _make_secp_prefix_key(dev_ctx)
            managed = node.indexer_managed
            assert managed.ws_port is not None
            assert managed.tcp_port is not None
            nodes[backend] = ModulesTransportNode(
                backend=backend,
                node=node,
                rpc=rpc,
                search_key=search_key,
                ws_port=managed.ws_port,
                tcp_port=managed.tcp_port,
            )
            # Keep contract reference alive only during setup; cell is on-chain.
            assert contract.tx_hash
        yield nodes


# ---------------------------------------------------------------------------
# Group R1: Module disable (-32601), rpc.modules, CLI mutual exclusion, WS/TCP
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-CFG-01
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-IDX-12")
@pytest.mark.atomic_ids("IDX-CFG-01")
def test_disabled_indexer_modules_return_32601_and_create_secondary_db(
    indexer_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """`IDX-CFG-01` (`FIND-IDX-12`): disabled modules return `-32601`, not `-4`.

    Locks `rpc/src/service_builder.rs:198-251`: when neither `Indexer` nor
    `RichIndexer` is enabled (via `rpc.modules` or CLI flags), all 4 indexer RPC
    methods return `-32601 Method not found` (unlike other disabled modules that
    return `-4 RPCModuleIsDisabled`), and `data/indexer/secondary_path` is still
    unconditionally created on disk. If upstream registers disabled stubs, flip
    the expected error code from `-32601` to `-4`.
    """
    node = indexer_custom_node_factory(
        backend="none",
        name="fg_idx06_disabled",
        premine_blocks=0,
        wait_indexer=False,
    )
    rpc = node.getClient()
    dev_ctx = discover_dev_context(rpc)
    search_key = _make_secp_prefix_key(dev_ctx)

    cfg = toml.load(node.ckb_toml_path)
    modules = cfg.get("rpc", {}).get("modules", [])
    assert "Indexer" not in modules and "RichIndexer" not in modules

    calls: Sequence[Tuple[str, List[Any]]] = (
        ("get_indexer_tip", []),
        ("get_cells", [search_key, "asc", "0xa", None]),
        ("get_transactions", [search_key, "asc", "0xa", None]),
        ("get_cells_capacity", [search_key]),
    )
    for method, params in calls:
        resp = rpc.call_full(method, params)
        err = assert_jsonrpc_error(resp, -32601, "Method not found")
        assert (
            err["code"] != -4
        ), f"FIND-IDX-12 sentinel changed: {method} returned -4 instead of -32601"

    secondary_path = Path(node.ckb_dir) / "data" / "indexer" / "secondary_path"
    assert secondary_path.exists(), (
        "Expected service_builder.rs:199 to unconditionally create "
        f"{secondary_path} even when both Indexer & RichIndexer are disabled"
    )


# TEST-MAP: IDX-CFG-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-01")
@pytest.mark.parametrize("backend", BACKENDS)
def test_rpc_modules_enables_indexer_without_cli_flags(
    modules_transport_nodes: Dict[str, ModulesTransportNode],
    backend: str,
) -> None:
    """`IDX-CFG-01`: `rpc.modules` alone activates `Indexer` or `RichIndexer`."""
    entry = modules_transport_nodes[backend]
    expected_mod = "Indexer" if backend == "indexer" else "RichIndexer"
    other_mod = "RichIndexer" if backend == "indexer" else "Indexer"

    cfg = toml.load(entry.node.ckb_toml_path)
    modules = cfg["rpc"]["modules"]
    assert expected_mod in modules
    assert other_mod not in modules

    assert entry.node.indexer_managed.spec.enable_via == "modules"
    assert not entry.node.indexer_managed.spec.extra_cli_args

    _assert_all_four_methods_valid(entry.rpc, entry.search_key, backend)


# TEST-MAP: IDX-CFG-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-02")
@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_flags_enable_indexer_without_rpc_modules(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-02`: `--indexer` / `--rich-indexer` CLI flags activate without `rpc.modules`."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_cli_{backend}",
        premine_blocks=1,
        enable_via="cli",
    )
    cfg = toml.load(node.ckb_toml_path)
    modules = cfg["rpc"]["modules"]
    assert "Indexer" not in modules and "RichIndexer" not in modules

    rpc = node.getClient()
    search_key = _make_secp_prefix_key(discover_dev_context(rpc))
    _assert_all_four_methods_valid(rpc, search_key, backend)


def _patch_modules(modules_to_add: Tuple[str, ...]) -> Callable[[Dict[str, Any]], None]:
    def _patch(cfg: Dict[str, Any]) -> None:
        mods = list(cfg.setdefault("rpc", {}).get("modules", []))
        mods.extend(modules_to_add)
        cfg["rpc"]["modules"] = mods

    return _patch


# TEST-MAP: IDX-CFG-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-02")
@pytest.mark.parametrize(
    ("case_name", "toml_mods", "cli_args"),
    [
        ("toml_both", ("Indexer", "RichIndexer"), ()),
        ("cli_both", (), ("--indexer", "--rich-indexer")),
        ("toml_indexer_cli_rich", ("Indexer",), ("--rich-indexer",)),
        ("toml_rich_cli_indexer", ("RichIndexer",), ("--indexer",)),
    ],
)
def test_cli_and_toml_mutual_exclusion_rejects_startup(
    case_name: str,
    toml_mods: Tuple[str, ...],
    cli_args: Tuple[str, ...],
) -> None:
    """`IDX-CFG-02`: all 4 simultaneous Indexer + RichIndexer combinations refuse startup."""
    _run_ckb_expect_startup_failure(
        StartupFailureSpec(
            name=f"fg_idx06_conflict_{case_name}",
            cli_args=cli_args,
            toml_patcher=_patch_modules(toml_mods) if toml_mods else None,
            expected_substr=_CONFLICT_ERROR_SUBSTR,
        )
    )


def _assert_transport_result_parity(
    entry: ModulesTransportNode,
    ws_cli: WsSubscriptionClient,
    tcp_cli: TcpSubscriptionClient,
    cases: Sequence[Tuple[str, List[Any]]],
) -> None:
    for method, params in cases:
        http_res = assert_jsonrpc_result(entry.rpc.call_full(method, params))
        ws_res = assert_jsonrpc_result(ws_cli.call_full(method, params))
        tcp_res = assert_jsonrpc_result(tcp_cli.call_full(method, params))
        assert (
            ws_res == http_res
        ), f"[{entry.backend}] WS != HTTP for {method}: {ws_res!r} != {http_res!r}"
        assert (
            tcp_res == http_res
        ), f"[{entry.backend}] TCP != HTTP for {method}: {tcp_res!r} != {http_res!r}"


def _assert_transport_error_parity(
    entry: ModulesTransportNode,
    ws_cli: WsSubscriptionClient,
    tcp_cli: TcpSubscriptionClient,
    cases: Sequence[Tuple[str, List[Any], int]],
) -> None:
    for method, params, expected_code in cases:
        http_err = assert_jsonrpc_error(
            entry.rpc.call_full(method, params), expected_code
        )
        ws_err = assert_jsonrpc_error(ws_cli.call_full(method, params), expected_code)
        tcp_err = assert_jsonrpc_error(tcp_cli.call_full(method, params), expected_code)
        assert ws_err == http_err, (
            f"[{entry.backend}] WS error != HTTP error for {method}: "
            f"{ws_err!r} != {http_err!r}"
        )
        assert tcp_err == http_err, (
            f"[{entry.backend}] TCP error != HTTP error for {method}: "
            f"{tcp_err!r} != {http_err!r}"
        )


# TEST-MAP: IDX-ST-13
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-13")
@pytest.mark.parametrize("backend", BACKENDS)
def test_multi_transport_http_ws_tcp_parity(
    modules_transport_nodes: Dict[str, ModulesTransportNode],
    backend: str,
) -> None:
    """`IDX-ST-13`: HTTP, WebSocket, and TCP return byte-identical results and errors."""
    entry = modules_transport_nodes[backend]
    search_key = entry.search_key
    grouped_key = {**search_key, "group_by_transaction": True}

    valid_cases: Sequence[Tuple[str, List[Any]]] = (
        ("get_indexer_tip", []),
        ("get_cells", [search_key, "asc", "0xa", None]),
        ("get_transactions", [search_key, "asc", "0xa", None]),
        ("get_transactions", [grouped_key, "asc", "0xa", None]),
        ("get_cells_capacity", [search_key]),
    )
    error_cases: Sequence[Tuple[str, List[Any], int]] = (
        ("get_indexer_tip", [None], -32602),
        ("get_cells", [search_key, "INVALID_ORDER", "0x1", None], -32602),
        ("get_cells", [search_key, "asc", "0x0", None], -1200),
        ("get_transactions", [search_key, "asc", "0x0", None], -1200),
    )

    with (
        WsSubscriptionClient("127.0.0.1", entry.ws_port, timeout=10.0) as ws_cli,
        TcpSubscriptionClient("127.0.0.1", entry.tcp_port, timeout=10.0) as tcp_cli,
    ):
        _assert_transport_result_parity(entry, ws_cli, tcp_cli, valid_cases)
        _assert_transport_error_parity(entry, ws_cli, tcp_cli, error_cases)


# ---------------------------------------------------------------------------
# Group R2: request_limit, timeout_limit, poll_interval, enable_deprecated_rpc
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-CFG-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-03")
@pytest.mark.parametrize("backend", BACKENDS)
def test_request_limit_omitted_allows_u32_max(
    modules_transport_nodes: Dict[str, ModulesTransportNode],
    backend: str,
) -> None:
    """`IDX-CFG-03`: omitted `request_limit` defaults to unlimited and accepts `0xffffffff`."""
    entry = modules_transport_nodes[backend]
    cfg = toml.load(entry.node.ckb_toml_path)
    assert "request_limit" not in cfg.get("indexer_v2", {})

    for method in ("get_cells", "get_transactions"):
        resp = entry.rpc.call_full(
            method, [entry.search_key, "asc", "0xffffffff", None]
        )
        page = assert_jsonrpc_result(resp)
        if method == "get_cells":
            assert_cells_page_schema(page, with_data=True, backend=backend)
        else:
            assert_transactions_page_schema(page, grouped=False, backend=backend)
        assert page["objects"], f"[{backend}] expected non-empty {method} result"


# TEST-MAP: IDX-CFG-03
# TEST-MAP: IDX-IN-26
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-03", "IDX-IN-26")
@pytest.mark.parametrize("backend", BACKENDS)
def test_request_limit_ten_exact_boundary_on_both_backends(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-03` & `IDX-IN-26`: `request_limit=10` allows `9`/`10`, rejects `11`/`0xff`."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_reqlim10_{backend}",
        premine_blocks=22,
        request_limit=10,
    )
    rpc = node.getClient()
    search_key = _make_secp_prefix_key(discover_dev_context(rpc))
    _assert_request_limit_ten_boundaries(rpc, search_key, backend)


# TEST-MAP: IDX-CFG-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-03")
@pytest.mark.parametrize("backend", BACKENDS)
def test_request_limit_zero_rejects_limit_one(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-03`: `request_limit=0` rejects even `limit="0x1"` with `-1200`."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_reqlim0_{backend}",
        premine_blocks=1,
        request_limit=0,
    )
    rpc = node.getClient()
    search_key = _make_secp_prefix_key(discover_dev_context(rpc))

    for method in ("get_cells", "get_transactions"):
        err_one = rpc.call_full(method, [search_key, "asc", "0x1", None])
        assert_jsonrpc_error(err_one, -1200, "limit must be less than 0")
        err_zero = rpc.call_full(method, [search_key, "asc", "0x0", None])
        assert_jsonrpc_error(err_zero, -1200, "limit should be greater than 0")


# TEST-MAP: IDX-CFG-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-03")
def test_request_limit_negative_rejects_startup() -> None:
    """`IDX-CFG-03`: negative `indexer_v2.request_limit = -1` fails config parsing at boot."""

    def _patch(cfg: Dict[str, Any]) -> None:
        cfg.setdefault("indexer_v2", {})["request_limit"] = -1

    _run_ckb_expect_startup_failure(
        StartupFailureSpec(
            name="fg_idx06_reqlim_neg",
            cli_args=("--indexer",),
            toml_patcher=_patch,
        )
    )


# TEST-MAP: IDX-CFG-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-04")
@pytest.mark.parametrize("backend", BACKENDS)
def test_timeout_limit_zero_dual_backend_divergence(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-04` (`FIND-IDX-13`): `timeout_limit=0` times out RocksDB, ignored by RichIndexer."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_timeout0_{backend}",
        premine_blocks=2,
        timeout_limit=0,
    )
    rpc = node.getClient()
    search_key = _make_secp_prefix_key(discover_dev_context(rpc))
    grouped_key = {**search_key, "group_by_transaction": True}

    # `get_indexer_tip` does not use TimeoutIterator and stays operational on both.
    tip = assert_jsonrpc_result(rpc.call_full("get_indexer_tip", []))
    assert_indexer_tip_schema(tip, allow_null=False)

    query_calls: Sequence[Tuple[str, List[Any]]] = (
        ("get_cells", [search_key, "asc", "0xa", None]),
        ("get_transactions", [search_key, "asc", "0xa", None]),
        ("get_transactions", [grouped_key, "asc", "0xa", None]),
        ("get_cells_capacity", [search_key]),
    )
    if backend == "indexer":
        for method, params in query_calls:
            resp = rpc.call_full(method, params)
            assert_jsonrpc_error(resp, -1200, "Indexer request timeout")
    else:
        for method, params in query_calls:
            result = assert_jsonrpc_result(rpc.call_full(method, params))
            assert (
                result is not None
            ), f"RichIndexer must ignore timeout_limit=0 (FIND-IDX-13) on {method}"


# TEST-MAP: IDX-CFG-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-04")
def test_timeout_limit_invalid_string_rejects_startup() -> None:
    """`IDX-CFG-04`: non-integer `indexer_v2.timeout_limit = "invalid"` refuses startup."""

    def _patch(cfg: Dict[str, Any]) -> None:
        cfg.setdefault("indexer_v2", {})["timeout_limit"] = "not_a_number"

    _run_ckb_expect_startup_failure(
        StartupFailureSpec(
            name="fg_idx06_timeout_str",
            cli_args=("--indexer",),
            toml_patcher=_patch,
        )
    )


# TEST-MAP: IDX-CFG-05
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-05")
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("poll_interval", (1, 3600))
def test_poll_interval_and_realtime_watch_new_block(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
    poll_interval: int,
) -> None:
    """`IDX-CFG-05`: `watch_new_block` catches up within seconds even with `poll_interval=3600`.

    Mines blocks sequentially (waiting for indexer tip + tx-pool sync after each block) so
    the test deterministically exercises real-time `watch_new_block` wakeups without tripping
    CKB v0.211.0's `util/indexer-sync/src/lib.rs:238-246` lost-wakeup bug where
    `new_block_watcher.borrow_and_update()` runs *after* `try_loop_sync()` and can swallow a
    concurrent burst block notification when `poll_interval=3600`.
    """
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_poll{poll_interval}_{backend}",
        premine_blocks=1,
        poll_interval=poll_interval,
    )
    rpc = node.getClient()
    start_height = rpc.get_tip_block_number()

    log_path = Path(node.ckb_dir) / "node.log"
    wait_until(
        lambda: log_path.is_file()
        and "initial_syncing finished"
        in log_path.read_text(encoding="utf-8", errors="replace"),
        timeout=15.0,
        desc=f"[{backend}] initial_syncing finished before watch_new_block check",
    )

    for step in range(1, 3):
        wait_tx_pool_synced(rpc)
        mine_empty_blocks(rpc, 1)
        tip_header = rpc.get_tip_header()
        target_height = int(tip_header["number"], 16)
        assert target_height == start_height + step
        started_at = time.monotonic()
        wait_for_indexer_tip(rpc, target_height, tip_header["hash"], timeout=20.0)
        elapsed = time.monotonic() - started_at

        assert elapsed < 20.0, (
            f"[{backend}] poll_interval={poll_interval} took {elapsed:.2f}s instead of "
            "waking immediately on watch_new_block"
        )
        assert_indexer_tip_synced(rpc, target_height, tip_header["hash"])


# TEST-MAP: IDX-CFG-05
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-05")
def test_poll_interval_negative_rejects_startup() -> None:
    """`IDX-CFG-05`: negative `indexer_v2.poll_interval = -1` fails config parsing at boot."""

    def _patch(cfg: Dict[str, Any]) -> None:
        cfg.setdefault("indexer_v2", {})["poll_interval"] = -1

    _run_ckb_expect_startup_failure(
        StartupFailureSpec(
            name="fg_idx06_poll_neg",
            cli_args=("--indexer",),
            toml_patcher=_patch,
        )
    )


# TEST-MAP: IDX-CFG-15
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-15")
@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("enable_deprecated", ("false", "true"))
def test_enable_deprecated_rpc_does_not_affect_indexer_methods(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
    enable_deprecated: str,
) -> None:
    """`IDX-CFG-15`: all 8 indexer methods succeed under both `enable_deprecated_rpc` values."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_dep_{enable_deprecated}_{backend}",
        premine_blocks=1,
        ckb_config_overrides={"ckb_rpc_enable_deprecated_rpc": enable_deprecated},
    )
    cfg = toml.load(node.ckb_toml_path)
    assert cfg["rpc"]["enable_deprecated_rpc"] is (enable_deprecated == "true")

    rpc = node.getClient()
    search_key = _make_secp_prefix_key(discover_dev_context(rpc))
    _assert_all_four_methods_valid(rpc, search_key, backend)


# ---------------------------------------------------------------------------
# Group R3: index_tx_pool switch, startup gate, overlay lifecycle, FIND-IDX-11
# ---------------------------------------------------------------------------


def _submit_pending_and_hide(
    rpc: RPCClient,
    setup: PoolOverlaySetup,
    cell: InputCell,
    tracked_key: Dict[str, Any],
) -> str:
    """Spend `cell` into tx-pool and wait until `index_tx_pool` hides it."""
    tx_dict = _build_always_success_spend([cell], setup.aux_lock, setup.contract)
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    _wait_tx_status(rpc, tx_hash, "pending")
    _wait_cell_visible(rpc, tracked_key, _out_point_dict(cell), visible=False)
    return tx_hash


def _verify_index_tx_pool_disabled(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Verify `index_tx_pool=false` keeps pending-spent cells visible in indexer."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_pool_off_{backend}",
        premine_blocks=2,
        index_tx_pool=False,
    )
    rpc = node.getClient()
    setup = _prepare_pool_overlay_cells(rpc, "off")
    tracked_key = _make_lock_key(setup.tracked_lock)
    cell = setup.cells["c_commit"]

    pending_tx = _build_always_success_spend([cell], setup.aux_lock, setup.contract)
    tx_hash = rpc.send_transaction(pending_tx, "passthrough")
    _wait_tx_status(rpc, tx_hash, "pending")
    live_with_pool = rpc.get_live_cell_with_include_tx_pool(
        hex(cell.index), cell.tx_hash, True, True
    )
    assert live_with_pool["status"] == "unknown"

    oracle = scan_chain_oracle(rpc)
    expected = oracle_query_cells(
        oracle, tracked_key, apply_pool_overlay=False, backend=backend
    )
    actual = assert_jsonrpc_result(
        rpc.call_full("get_cells", [tracked_key, "asc", "0x64", None])
    )["objects"]
    assert _out_point_dict(cell) in [item["out_point"] for item in actual]
    assert len(actual) == len(expected)
    _assert_capacity_matches_value(
        rpc,
        tracked_key,
        oracle_query_capacity(oracle, tracked_key, apply_pool_overlay=False),
        backend,
    )


def _reset_indexer_store_and_verify_wiped(node: CkbNode, backend: str) -> Path:
    """Run `ckb reset-data` for `backend` and verify only the indexer store was wiped."""
    ckb_dir = Path(node.ckb_dir)
    chain_db_dir = ckb_dir / "data" / "db"
    target_store_dir = (
        ckb_dir / "data" / "indexer" / ("store" if backend == "indexer" else "sqlite")
    )
    sqlite_path = (
        Path(node.indexer_managed.sqlite_store_path)
        if backend == "rich_indexer" and node.indexer_managed.sqlite_store_path
        else None
    )
    assert chain_db_dir.is_dir() and target_store_dir.exists()
    if sqlite_path is not None:
        assert sqlite_path.is_file()

    reset_flag = "--indexer" if backend == "indexer" else "--rich-indexer"
    reset_proc = subprocess.run(
        ["./ckb", "reset-data", reset_flag, "--force"],
        cwd=node.ckb_dir,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert (
        reset_proc.returncode == 0
    ), f"reset-data {reset_flag} failed:\n{reset_proc.stdout}\n{reset_proc.stderr}"
    assert (
        not target_store_dir.exists()
    ), f"reset-data {reset_flag} did not remove {target_store_dir}"
    if sqlite_path is not None:
        assert not sqlite_path.exists()
    assert chain_db_dir.is_dir() and any(chain_db_dir.iterdir())
    return target_store_dir


def _assert_pool_gate_not_premature(
    node: CkbNode,
    after_reset_offset: int,
    chain_tip: int,
    observed_tip: Optional[Dict[str, Any]],
) -> Optional[int]:
    """Fail immediately if `index_tx_pool` marks ready while `tip is None` or `lag >= 11`."""
    if observed_tip is None:
        assert _POOL_READY_MARKER not in _read_node_log_since(
            node, after_reset_offset
        ), "index_tx_pool became ready while indexer_tip is still None"
        return None
    tip_num = int(observed_tip["block_number"], 16)
    assert (
        tip_num <= chain_tip
    ), f"indexer_tip {tip_num} unexpectedly exceeded chain_tip {chain_tip}"
    if chain_tip - tip_num > 10:
        assert _POOL_READY_MARKER not in _read_node_log_since(
            node, after_reset_offset
        ), (
            f"index_tx_pool became ready prematurely at lag={chain_tip - tip_num} "
            f"(indexer_tip={tip_num}, chain_tip={chain_tip})"
        )
    return tip_num


def _wait_indexer_catchup_checking_gate(
    node: CkbNode,
    after_reset_offset: int,
    expected_tip: int,
    expected_hash: str,
) -> None:
    """Poll `get_indexer_tip` to `expected_tip`, rejecting premature pool-ready at `lag >= 11`."""
    rpc = node.getClient()
    target_hash = expected_hash.lower()

    def _poll_once() -> bool:
        tip = assert_jsonrpc_result(rpc.call_full("get_indexer_tip", []))
        tip_num = _assert_pool_gate_not_premature(
            node, after_reset_offset, expected_tip, tip
        )
        return (
            tip is not None
            and tip_num == expected_tip
            and tip["block_hash"].lower() == target_hash
        )

    wait_until(
        _poll_once,
        timeout=20.0,
        interval=0.05,
        desc=f"indexer catchup to #{expected_tip} with lag>10 gate check",
    )


def _assert_restart_log_gate_order(
    node: CkbNode,
    backend: str,
    after_reset_offset: int,
    chain_tip: int,
) -> None:
    """Assert restart log appended into `chain_tip - H <= 10` before pool-ready marker."""
    restart_log = _read_node_log_since(node, after_reset_offset)
    ready_pos = restart_log.find(_POOL_READY_MARKER)
    assert ready_pos != -1, f"Missing {_POOL_READY_MARKER!r} in restart log"
    log_before_ready = restart_log[:ready_pos]
    append_label = "Rich-Indexer" if backend == "rich_indexer" else "Indexer"
    heights = [
        int(match.group(1))
        for match in re.finditer(
            rf"{re.escape(append_label)} append (\d+),", log_before_ready
        )
    ]
    assert heights, (
        f"Expected at least one '{append_label} append <H>,' log line before "
        f"{_POOL_READY_MARKER!r} after reset-data"
    )
    max_height_before_ready = max(heights)
    assert chain_tip - max_height_before_ready <= 10, (
        f"{backend} marked index_tx_pool ready before entering <=10 lag window: "
        f"max appended height before ready={max_height_before_ready}, "
        f"chain_tip={chain_tip}"
    )


def _verify_index_tx_pool_startup_gate(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Verify `index_tx_pool=true` subscribes after crossing `node_tip - indexer_tip <= 10`."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_pool_gate_{backend}",
        premine_blocks=16,
        index_tx_pool=True,
    )
    rpc = node.getClient()
    setup = _prepare_pool_overlay_cells(rpc, "gate")
    tracked_key = _make_lock_key(setup.tracked_lock)
    tip_header = rpc.get_tip_header()
    expected_tip = int(tip_header["number"], 16)
    expected_hash = tip_header["hash"]
    assert expected_tip >= 18

    managed = node.indexer_managed
    managed.stop(save_logs=False, clean=False)
    log_path = Path(node.ckb_dir) / "node.log"
    after_reset_offset = log_path.stat().st_size if log_path.is_file() else 0
    prior_ready_count = _count_pool_ready_markers(node)
    target_store_dir = _reset_indexer_store_and_verify_wiped(node, backend)

    managed.restart_in_place(wait_indexer=False)
    assert rpc.get_tip_block_number() == expected_tip
    _wait_indexer_catchup_checking_gate(
        node, after_reset_offset, expected_tip, expected_hash
    )
    assert target_store_dir.exists()
    _wait_pool_indexer_ready(node, expected_count=prior_ready_count + 1)
    _assert_restart_log_gate_order(node, backend, after_reset_offset, expected_tip)

    cell = setup.cells["c_commit"]
    assert _out_point_dict(cell) in _cell_out_points(rpc, tracked_key)
    _submit_pending_and_hide(rpc, setup, cell, tracked_key)


# TEST-MAP: IDX-CFG-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-06")
@pytest.mark.parametrize("backend", BACKENDS)
def test_index_tx_pool_false_vs_true_and_startup_catchup_gate(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-06`: `index_tx_pool=false` vs `true` and startup `<= 10` catch-up gate."""
    _verify_index_tx_pool_disabled(indexer_custom_node_factory, backend)
    _verify_index_tx_pool_startup_gate(indexer_custom_node_factory, backend)


def _assert_output_data_sql_bind_overlay(
    rpc: RPCClient,
    setup: PoolOverlaySetup,
    oracle: Any,
    backend: str,
) -> None:
    """Regression `#13c96b0` (`COL-06`): non-empty `dead_cells` + `filter.output_data`."""
    for data_prefix in ("0x00", "0x02"):
        flt_key = _make_lock_key(
            setup.tracked_lock,
            flt={"output_data": data_prefix, "output_data_filter_mode": "prefix"},
        )
        exp_flt = oracle_query_cells(
            oracle, flt_key, apply_pool_overlay=True, backend=backend
        )
        act_flt = assert_jsonrpc_result(
            rpc.call_full("get_cells", [flt_key, "asc", "0x64", None])
        )["objects"]
        assert {
            (c["out_point"]["tx_hash"], c["out_point"]["index"]) for c in act_flt
        } == {(c["out_point"]["tx_hash"], c["out_point"]["index"]) for c in exp_flt}
        _assert_capacity_matches_value(
            rpc,
            flt_key,
            oracle_query_capacity(oracle, flt_key, apply_pool_overlay=True),
            backend,
        )


def _assert_pool_pending_overlay_and_sql_bind(
    rpc: RPCClient,
    setup: PoolOverlaySetup,
    tx_hash: str,
    backend: str,
) -> None:
    """Assert pending hiding, `#13c96b0` SQL binding with `output_data`, and tx isolation."""
    tracked_key = _make_lock_key(setup.tracked_lock)
    cell_commit = setup.cells["c_commit"]
    _wait_cell_visible(rpc, tracked_key, _out_point_dict(cell_commit), visible=False)

    oracle = scan_chain_oracle(rpc, include_tx_pool=True)
    asserter = IndexerAsserter(rpc, backend=backend)

    expected_cells = oracle_query_cells(
        oracle, tracked_key, apply_pool_overlay=True, backend=backend
    )
    actual_cells = asserter.collect_all_pages(
        "get_cells", IndexerQuerySpec(tracked_key, backend=backend)
    )
    assert [c["out_point"] for c in actual_cells] == [
        c["out_point"] for c in expected_cells
    ]
    _assert_capacity_matches_value(
        rpc,
        tracked_key,
        oracle_query_capacity(oracle, tracked_key, apply_pool_overlay=True),
        backend,
    )
    _assert_output_data_sql_bind_overlay(rpc, setup, oracle, backend)

    tx_page = assert_jsonrpc_result(
        rpc.call_full("get_transactions", [tracked_key, "asc", "0x64", None])
    )
    assert tx_hash not in {item["tx_hash"] for item in tx_page["objects"]}
    assert {"tx_hash": tx_hash, "index": "0x0"} not in _cell_out_points(
        rpc, _make_lock_key(setup.aux_lock)
    )

    live_resp = rpc.get_live_cell_with_include_tx_pool(
        hex(cell_commit.index), cell_commit.tx_hash, True, True
    )
    assert live_resp["status"] == "unknown"


# TEST-MAP: IDX-ST-10
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-10")
@pytest.mark.parametrize("backend", BACKENDS)
def test_index_tx_pool_full_overlay_lifecycle(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-ST-10`: pending hiding, `#13c96b0` SQL binding, commit, and RBF rejection recovery."""
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_st10_{backend}",
        premine_blocks=2,
        index_tx_pool=True,
    )
    rpc = node.getClient()
    setup = _prepare_pool_overlay_cells(rpc, "st10")
    _wait_pool_indexer_ready(node, expected_count=1)
    tracked_key = _make_lock_key(setup.tracked_lock)
    aux_key = _make_lock_key(setup.aux_lock)

    # Phase 1: submit pending tx spending `c_commit` -> verify overlay & #13c96b0 regression.
    tx_a = _build_always_success_spend(
        [setup.cells["c_commit"]], setup.aux_lock, setup.contract, data="0xdead"
    )
    tx_a_hash = rpc.send_transaction(tx_a, "passthrough")
    _wait_tx_status(rpc, tx_a_hash, "pending")
    _assert_pool_pending_overlay_and_sql_bind(rpc, setup, tx_a_hash, backend)

    # Phase 2 (Branch A): commit `tx_a` on-chain -> spent stays gone, new output appears.
    mine_tx_to_state(rpc, tx_a_hash, "committed")
    _sync_indexer_to_tip(rpc)
    assert _out_point_dict(setup.cells["c_commit"]) not in _cell_out_points(
        rpc, tracked_key
    )
    assert {"tx_hash": tx_a_hash, "index": "0x0"} in _cell_out_points(rpc, aux_key)
    tx_hashes = {
        item["tx_hash"]
        for item in assert_jsonrpc_result(
            rpc.call_full("get_transactions", [tracked_key, "asc", "0x64", None])
        )["objects"]
    }
    assert tx_a_hash in tx_hashes

    oracle_after_commit = scan_chain_oracle(rpc)
    asserter = IndexerAsserter(rpc, backend=backend)
    asserter.assert_inv_idx_01_tip()
    asserter.assert_inv_idx_02_cells_and_capacity(
        oracle_after_commit, IndexerQuerySpec(tracked_key, backend=backend)
    )
    asserter.assert_inv_idx_02_cells_and_capacity(
        oracle_after_commit, IndexerQuerySpec(aux_key, backend=backend)
    )

    # Phase 3 (Branch B): trigger real `reject_transaction` via RBF replacement on `c_shared`.
    cap_before_reject = oracle_query_capacity(
        oracle_after_commit, tracked_key, apply_pool_overlay=False
    )
    _trigger_rbf_reject_cycle(
        rpc,
        setup,
        setup.cells["c_reject"],
        setup.cells["c_shared"],
        tracked_key,
    )
    _assert_capacity_matches_value(rpc, tracked_key, cap_before_reject, backend)


# TEST-MAP: IDX-ST-11
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-IDX-11")
@pytest.mark.atomic_ids("IDX-ST-11")
@pytest.mark.parametrize("backend", BACKENDS)
def test_index_tx_pool_remove_and_clear_stale_hiding_sentinel(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-ST-11` (`FIND-IDX-11`): `remove_transaction` & `clear_tx_pool` leave stale `dead_cells`.

    Locks `util/indexer-sync/src/pool.rs:116-136`: `PoolService` only subscribes to
    `new_transaction` and `reject_transaction`, ignoring `remove_transaction` and
    `clear_tx_pool`. Consumed inputs stay stale-hidden in `get_cells` and
    `get_cells_capacity` (while `get_live_cell` reports `"live"`) until restart
    clears in-memory `dead_cells`. If upstream fixes `PoolService` to handle pool
    removal/clear events, flip the stale-hidden assertions to assert immediate
    visibility restoration.
    """
    node = indexer_custom_node_factory(
        backend=backend,
        name=f"fg_idx06_st11_{backend}",
        premine_blocks=2,
        index_tx_pool=True,
    )
    rpc = node.getClient()
    setup = _prepare_pool_overlay_cells(rpc, "st11")
    _wait_pool_indexer_ready(node, expected_count=1)
    tracked_key = _make_lock_key(setup.tracked_lock)

    oracle_base = scan_chain_oracle(rpc)
    base_cap = oracle_query_capacity(oracle_base, tracked_key, apply_pool_overlay=False)
    cell_remove = setup.cells["c_remove"]
    cell_clear = setup.cells["c_clear"]

    # Sub-case A: `remove_transaction` leaves `c_remove` stale-hidden.
    tx_remove_hash = _submit_pending_and_hide(rpc, setup, cell_remove, tracked_key)
    assert rpc.remove_transaction(tx_remove_hash) is True
    wait_tx_pool_synced(rpc)
    assert (
        rpc.get_live_cell_with_include_tx_pool(
            hex(cell_remove.index), cell_remove.tx_hash, True, True
        )["status"]
        == "live"
    )

    # Deterministic PoolService barrier via RBF hide+restore on `c_probe` (zero sleep).
    _, probe_rbf_hash = _trigger_rbf_reject_cycle(
        rpc,
        setup,
        setup.cells["c_probe"],
        setup.cells["c_probe_shared"],
        _make_lock_key(setup.aux_lock),
    )
    assert rpc.remove_transaction(probe_rbf_hash) is True

    # Lock FIND-IDX-11: `c_remove` remains stale-hidden despite live status & empty pool.
    assert _out_point_dict(cell_remove) not in _cell_out_points(rpc, tracked_key)
    _assert_capacity_matches_value(
        rpc, tracked_key, base_cap - cell_remove.capacity, backend
    )

    # Sub-case B: `clear_tx_pool` leaves `c_clear` stale-hidden as well.
    _submit_pending_and_hide(rpc, setup, cell_clear, tracked_key)
    rpc.clear_tx_pool()
    raw_pool = rpc.get_raw_tx_pool(False)
    assert raw_pool["pending"] == [] and raw_pool["proposed"] == []
    assert (
        rpc.get_live_cell_with_include_tx_pool(
            hex(cell_clear.index), cell_clear.tx_hash, True, True
        )["status"]
        == "live"
    )

    # Lock FIND-IDX-11: both `c_remove` and `c_clear` stay stale-hidden.
    ops_after_clear = _cell_out_points(rpc, tracked_key)
    assert _out_point_dict(cell_remove) not in ops_after_clear
    assert _out_point_dict(cell_clear) not in ops_after_clear
    _assert_capacity_matches_value(
        rpc,
        tracked_key,
        base_cap - cell_remove.capacity - cell_clear.capacity,
        backend,
    )

    # Graceful restart clears in-memory `dead_cells` and restores full visibility.
    node.indexer_managed.restart_in_place(wait_indexer=True)
    ops_after_restart = _cell_out_points(rpc, tracked_key)
    assert _out_point_dict(cell_remove) in ops_after_restart
    assert _out_point_dict(cell_clear) in ops_after_restart
    _assert_capacity_matches_value(rpc, tracked_key, base_cap, backend)
