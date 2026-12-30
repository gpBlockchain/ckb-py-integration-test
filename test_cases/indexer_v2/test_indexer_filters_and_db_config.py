# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-07 / 3.B.7) custom filters, init_tip_hash, paths & DB config suite.

Covers the exact 9 atomic test points assigned to `FG-IDX-07` in
`docs/test-design/domains/indexer.md` and
`docs/test-design/rpc/indexer_and_rich_indexer.md` (L1 3 + L2 6):
- L1 (`IDX-CFG-07`): `indexer_v2.block_filter` valid Rhai filtering on both backends,
  invalid Rhai syntax startup panic, and runtime return-type error panic.
- L1 (`IDX-CFG-08`): `indexer_v2.cell_filter` valid Rhai filtering + PR #5245 mixed
  unindexed/indexed inputs regression on both backends, invalid Rhai syntax rejection,
  and `@pytest.mark.known_ckb_bug("FIND-IDX-13")` locking RichIndexer's fabricated
  `Some(Script::default())` on type-less spent inputs
  (`util/rich-indexer/src/indexer/insert.rs:621-637`).
- L1 (`IDX-CFG-09`): `indexer_v2.init_tip_hash` fresh-store jump skipping `0..=H`,
  existing higher tip ignoring lower `init_tip_hash`, and invalid format rejection.
- L2 (`IDX-CFG-10`): custom relative & absolute `indexer_v2.store` and
  `indexer_v2.secondary_path` disk placement and restart persistence.
- L2 (`IDX-CFG-11`): `indexer_v2.db_background_jobs` and `db_keep_log_file_num`
  positive values vs `NonZeroUsize` zero rejection.
- L2 (`IDX-CFG-12`): `indexer_v2.rich_indexer` SQLite custom nested path auto-creation
  and persistence vs invalid/case-sensitive `db_type` rejection.
- L2 (`IDX-CFG-13`): `indexer_v2.rich_indexer` PostgreSQL config matrix:
  `@pytest.mark.known_ckb_bug("FIND-IDX-13")` locking default `db_port = 8532`
  (`util/app-config/src/configs/rich_indexer.rs:76`), custom-port PG wire handshake
  verification, unreachable host & invalid `db_port` rejection, plus live PG parity and
  `LIKE` wildcard escaping when `CKB_TEST_PG_URL` (or PG env vars) is provided.
- L2 (`IDX-CFG-14`): legacy `[indexer]` placeholder section silently dropped in favor
  of `[indexer_v2]` (`util/app-config/src/legacy/mod.rs:47,116`).
- L2 (`IDX-CFG-16`): `[indexer_v2]` & `[indexer_v2.rich_indexer]` unknown-key tolerance
  and `@pytest.mark.known_ckb_bug("FIND-IDX-13")` locking ineffective historical
  `search_limit` key (`util/app-config/src/configs/indexer.rs:9,40`).
"""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlparse
import uuid

import pytest
import toml

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    DeployedContract,
    deploy_always_success,
    make_script,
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
    proposal_short_id,
    wait_until,
)
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    assert_cells_capacity_schema,
    assert_cells_page_schema,
    assert_indexer_tip_synced,
    assert_transactions_page_schema,
)
from framework.light_fixture import (
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    is_port_in_use,
    resolve_config_path,
)
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerLightNode,
    IndexerNodeSpec,
    connect_and_sync_indexer_pair,
    wait_for_indexer_tip,
)

pytestmark = [pytest.mark.domain_indexer]

_BACKENDS: Tuple[str, str] = ("indexer", "rich_indexer")
_CKB = SHANNON_PER_CKB
_PG_SSL_REQUEST = b"\x00\x00\x00\x08\x04\xd2\x16/"
_SQLITE_HEADER = b"SQLite format 3\x00"
_PG_DEFAULT_PORT = 8532
_PG_STANDARD_PORT = 5432


@dataclass(frozen=True)
class _PgLiveConfig:
    """Parsed external PostgreSQL connection parameters from environment."""

    host: str
    port: int
    user: str
    password: str
    admin_db: str = "postgres"


@dataclass(frozen=True)
class _InitTipSeed:  # pylint: disable=too-many-instance-attributes
    """Chain heights, hashes, and tracked cells seeded before `init_tip_hash` restart."""

    lock_before: Dict[str, str]
    lock_after: Dict[str, str]
    tx_before_hash: str
    tx_after_hash: str
    cell_after_cap: int
    init_height: int
    init_hash: str
    lower_hash: str
    tip_height: int
    tip_hash: str


class _PatchedIndexerLightNode(IndexerLightNode):
    """`IndexerLightNode` allowing arbitrary post-render `ckb.toml` mutation."""

    def __init__(
        self,
        spec: IndexerNodeSpec,
        toml_mutator: Optional[Callable[[Dict[str, Any], str], None]] = None,
    ):
        self._toml_mutator = toml_mutator
        super().__init__(spec=spec)

    def _patch_ckb_toml(self) -> None:
        super()._patch_ckb_toml()
        if self._toml_mutator is None:
            return
        assert self.node is not None
        config = toml.load(self.node.ckb_toml_path)
        self._toml_mutator(config, self.node.ckb_dir)
        Path(self.node.ckb_toml_path).write_text(toml.dumps(config), encoding="utf-8")


@contextmanager
def _patched_indexer_node(
    spec: IndexerNodeSpec,
    toml_mutator: Optional[Callable[[Dict[str, Any], str], None]] = None,
) -> Iterator[CkbNode]:
    """Launch an isolated `CkbNode` with optional `ckb.toml` mutation and clean teardown."""
    managed = _PatchedIndexerLightNode(spec=spec, toml_mutator=toml_mutator)
    failed = False
    try:
        node = managed.start(keep_logs_on_error=True)
        node.indexer_managed = managed
        yield node
    except BaseException:
        failed = True
        raise
    finally:
        managed.stop(save_logs=failed, clean=True)


def _run_ckb_expect_startup_failure(
    backend: str,
    toml_mutator: Callable[[Dict[str, Any], str], None],
    timeout: float = 15.0,
) -> Tuple[int, str]:
    """Prepare a temporary dev node, mutate `ckb.toml`, and assert non-zero startup exit."""
    rpc_port = find_free_port("127.0.0.1")
    p2p_port = find_free_port("127.0.0.1")
    while p2p_port == rpc_port:
        p2p_port = find_free_port("127.0.0.1")

    config_path = resolve_config_path(None)
    dec_dir = f"light_dev/cfg_fail_{backend}_{rpc_port}_{uuid.uuid4().hex[:8]}"
    node = CkbNode.init_dev_by_port(config_path, dec_dir, rpc_port, p2p_port)
    os.makedirs(node.ckb_dir, exist_ok=False)
    proc: Optional[subprocess.Popen] = None
    try:
        node.prepare()
        config = toml.load(node.ckb_toml_path)
        toml_mutator(config, node.ckb_dir)
        Path(node.ckb_toml_path).write_text(toml.dumps(config), encoding="utf-8")

        cmd = ["./ckb", "run"]
        if backend == "indexer":
            cmd.append("--indexer")
        elif backend == "rich_indexer":
            cmd.append("--rich-indexer")
        cmd.append("--skip-spec-check")

        # pylint: disable=consider-using-with
        proc = subprocess.Popen(
            cmd,
            cwd=node.ckb_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.terminate()
            try:
                output, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                output, _ = proc.communicate(timeout=5)
            raise AssertionError(
                f"CKB ({backend}) did not exit within {timeout}s; tail:\n{output[-1200:]}"
            ) from exc

        assert proc.returncode is not None and proc.returncode != 0, (
            f"Expected non-zero startup exit for {backend}, got rc={proc.returncode}; "
            f"output:\n{output[-1200:]}"
        )
        return proc.returncode, output
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(node.ckb_dir, ignore_errors=True)


class _MockPostgresListener:
    """Minimal TCP listener capturing Postgres SSLRequest and StartupMessage frames."""

    def __init__(self, port: int):
        self.port = port
        self.connections: List[Tuple[str, int]] = []
        self.payloads: List[bytes] = []
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections.append(addr)
            try:
                conn.settimeout(2.0)
                first = conn.recv(4096)
                if first:
                    self.payloads.append(first)
                if first == _PG_SSL_REQUEST:
                    conn.sendall(b"N")
                    startup = conn.recv(4096)
                    if startup:
                        self.payloads.append(startup)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def __enter__(self) -> "_MockPostgresListener":
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        sock.listen(5)
        sock.settimeout(0.2)
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, _traceback: Any) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)


def _make_search_key(
    script: Dict[str, str],
    script_type: str = "lock",
    search_mode: str = "exact",
    grouped: Optional[bool] = None,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {
        "script": script,
        "script_type": script_type,
        "script_search_mode": search_mode,
    }
    if grouped is not None:
        key["group_by_transaction"] = grouped
    return key


def _commit_tx(rpc: Any, tx_dict: Dict[str, Any]) -> Tuple[str, int, int]:
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    expected_hash = calc_tx_hash(tx_dict)
    assert (
        tx_hash == expected_hash
    ), f"send_transaction hash mismatch: {tx_hash} != {expected_hash}"
    tx_resp = mine_tx_to_state(rpc, tx_hash, "committed")
    status = tx_resp["tx_status"]
    return tx_hash, int(status["block_number"], 16), int(status["tx_index"], 16)


def _mine_template_block(
    rpc: Any,
    transactions: Sequence[Dict[str, Any]] = (),
    proposals: Sequence[str] = (),
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Deterministically mine one block with explicit transactions and proposals."""
    parent = rpc.get_tip_header()

    def _fresh_template() -> Optional[Dict[str, Any]]:
        tmpl = rpc.get_block_template()
        if isinstance(tmpl, dict) and tmpl.get("parent_hash") == parent["hash"]:
            return tmpl
        return None

    template = wait_until(
        _fresh_template,
        timeout=timeout,
        interval=0.05,
        desc=f"block template after #{int(parent['number'], 16)}",
    )
    tx_templates = [
        {
            "hash": calc_tx_hash(tx_dict),
            "data": tx_dict,
            "cycles": None,
            "depends": None,
            "required": False,
        }
        for tx_dict in transactions
    ]
    template["transactions"] = deepcopy(tx_templates)
    template["proposals"] = list(proposals)
    template["uncles"] = []
    template["current_time"] = hex(
        max(int(template["current_time"], 16), int(parent["timestamp"], 16) + 1)
    )
    block_hash = rpc.generate_block_with_template(template)
    block = rpc.get_block(block_hash)
    assert [tx["hash"] for tx in block["transactions"][1:]] == [
        item["hash"] for item in tx_templates
    ]
    return block["header"]


def _mine_tx_at_parity_height(
    rpc: Any, tx_dict: Dict[str, Any], want_even: bool
) -> Tuple[str, int]:
    """Propose and commit `tx_dict` at a deterministic even or odd block height."""
    tx_hash = calc_tx_hash(tx_dict)
    _mine_template_block(rpc, proposals=[proposal_short_id(tx_hash)])
    # Proposal window closest is 2; mine 1 empty block so commit is eligible at next block.
    _mine_template_block(rpc)
    next_height = rpc.get_tip_block_number() + 1
    if (next_height % 2 == 0) != want_even:
        _mine_template_block(rpc)
        next_height = rpc.get_tip_block_number() + 1
    assert (next_height % 2 == 0) == want_even
    header = _mine_template_block(rpc, transactions=[tx_dict])
    committed_height = int(header["number"], 16)
    assert committed_height == next_height
    return tx_hash, committed_height


def _assert_empty_capacity_for_backend(
    rpc: Any, backend: str, search_key: Dict[str, Any], tip: Dict[str, Any]
) -> None:
    """Assert `FIND-IDX-01` zero-match capacity contract (`0x0` vs `null`)."""
    cap = rpc.get_cells_capacity(search_key)
    if backend == "indexer":
        validated = assert_cells_capacity_schema(cap, allow_null=False)
        assert validated is not None
        assert validated["capacity"] == "0x0"
        assert validated["block_hash"] == tip["block_hash"]
        assert validated["block_number"] == tip["block_number"]
    else:
        assert (
            cap is None
        ), f"RichIndexer zero-match capacity must be None (FIND-IDX-01), got {cap!r}"


def _build_funded_tx(
    funding: InputCell,
    outputs: Sequence[OutputSpec],
    cell_deps: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    total_out = sum(spec.capacity for spec in outputs)
    change_cap = funding.capacity - total_out - DEFAULT_TX_FEE
    all_outputs = [*outputs, OutputSpec(change_cap, funding.lock)]
    return build_transfer_tx(
        TxBuildParams(
            inputs=[funding],
            fee=DEFAULT_TX_FEE,
            outputs=all_outputs,
            cell_deps=cell_deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _setup_contract(rpc: Any) -> Tuple[DevGenesisContext, DeployedContract]:
    dev_ctx = discover_dev_context(rpc)
    contract = deploy_always_success(rpc, dev_ctx.account1_cell, dev_ctx)
    return dev_ctx, contract


def _parse_pg_live_config() -> Optional[_PgLiveConfig]:
    """Parse optional external PostgreSQL config from `CKB_TEST_PG_URL` or env vars."""
    pg_url = os.environ.get("CKB_TEST_PG_URL", "").strip()
    if pg_url:
        parsed = urlparse(pg_url)
        assert parsed.scheme in (
            "postgres",
            "postgresql",
        ), f"Unsupported CKB_TEST_PG_URL scheme: {parsed.scheme!r}"
        assert parsed.hostname, "CKB_TEST_PG_URL missing hostname"
        assert parsed.username, "CKB_TEST_PG_URL missing username"
        return _PgLiveConfig(
            host=parsed.hostname,
            port=parsed.port or _PG_STANDARD_PORT,
            user=parsed.username,
            password=parsed.password or "",
            admin_db=parsed.path.lstrip("/") or "postgres",
        )

    host = os.environ.get("CKB_TEST_PG_HOST", "").strip()
    user = os.environ.get("CKB_TEST_PG_USER", "").strip()
    password = os.environ.get("CKB_TEST_PG_PASSWORD", "")
    if host and user:
        return _PgLiveConfig(
            host=host,
            port=int(os.environ.get("CKB_TEST_PG_PORT", str(_PG_STANDARD_PORT))),
            user=user,
            password=password,
        )
    return None


def _drop_pg_database_best_effort(pg_cfg: _PgLiveConfig, db_name: str) -> None:
    """Drop an ephemeral test database if `psycopg` is installed."""
    try:
        import psycopg  # pylint: disable=import-outside-toplevel
        from psycopg import sql  # pylint: disable=import-outside-toplevel
    except ImportError:
        return
    try:
        with psycopg.connect(
            host=pg_cfg.host,
            port=pg_cfg.port,
            user=pg_cfg.user,
            password=pg_cfg.password,
            dbname=pg_cfg.admin_db,
            connect_timeout=5,
            autocommit=True,
        ) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name))
            )
    except Exception:  # pylint: disable=broad-exception-caught
        pass


# ===========================================================================
# L1 Core (3 atomic points): IDX-CFG-07, IDX-CFG-08, IDX-CFG-09
# ===========================================================================


def _assert_block_filter_odd_even_views(
    rpc: Any,
    backend: str,
    odd_info: Tuple[Dict[str, str], str],
    even_info: Tuple[Dict[str, str], str, int],
) -> None:
    """Assert odd-block output is filtered out while even-block output is fully indexed."""
    tip = assert_indexer_tip_synced(
        rpc, int(rpc.get_tip_header()["number"], 16), rpc.get_tip_header()["hash"]
    )
    assert rpc.get_live_cell("0x0", odd_info[1])["status"] == "live"

    odd_key = _make_search_key(odd_info[0], "lock", "exact")
    assert (
        assert_cells_page_schema(
            rpc.get_cells(odd_key, "asc", "0x64", None), backend=backend
        )["objects"]
        == []
    )
    assert (
        assert_transactions_page_schema(
            rpc.get_transactions(odd_key, "asc", "0x64", None),
            grouped=False,
            backend=backend,
        )["objects"]
        == []
    )
    _assert_empty_capacity_for_backend(rpc, backend, odd_key, tip)

    even_key = _make_search_key(even_info[0], "lock", "exact")
    even_cells = assert_cells_page_schema(
        rpc.get_cells(even_key, "asc", "0x64", None), backend=backend
    )["objects"]
    assert len(even_cells) == 1
    assert even_cells[0]["out_point"] == {"tx_hash": even_info[1], "index": "0x0"}
    assert even_cells[0]["block_number"] == hex(even_info[2])

    even_txs = assert_transactions_page_schema(
        rpc.get_transactions(even_key, "asc", "0x64", None),
        grouped=False,
        backend=backend,
    )["objects"]
    assert len(even_txs) == 1
    assert even_txs[0]["tx_hash"] == even_info[1]
    assert even_txs[0]["io_type"] == "output"

    even_cap = assert_cells_capacity_schema(
        rpc.get_cells_capacity(even_key), allow_null=False
    )
    assert even_cap is not None
    assert int(even_cap["capacity"], 16) == 250 * _CKB
    assert even_cap["block_hash"] == tip["block_hash"]
    assert even_cap["block_number"] == tip["block_number"]


# TEST-MAP: IDX-CFG-07
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-07")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_block_filter_valid_rhai_both_backends(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-07`: valid `block_filter` advances tip through filtered blocks without indexing."""
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"cfg07_valid_{backend}",
            premine_blocks=8,
            block_filter='block.header.number.to_uint() % "0x2".to_uint() == "0x0".to_uint()',
        )
    )
    rpc = node.getClient()
    dev_ctx, contract = _setup_contract(rpc)
    deps = [dev_ctx.secp256k1_dep_group, contract.cell_dep]
    lock_odd = make_script(contract.type_hash, "type", "0x0d01")
    lock_even = make_script(contract.type_hash, "type", "0xee02")

    odd_tx = _build_funded_tx(
        contract.change_cell, [OutputSpec(200 * _CKB, lock_odd, None, "0x01")], deps
    )
    odd_hash, odd_height = _mine_tx_at_parity_height(rpc, odd_tx, want_even=False)
    assert odd_height % 2 == 1

    even_hash, even_height = _mine_tx_at_parity_height(
        rpc,
        _build_funded_tx(
            make_output_cell_input(odd_tx, 1),
            [OutputSpec(250 * _CKB, lock_even, None, "0x02")],
            deps,
        ),
        want_even=True,
    )
    assert even_height % 2 == 0

    # End on an odd tip height to prove filtered blocks still advance `get_indexer_tip`.
    final_header = _mine_template_block(rpc)
    assert int(final_header["number"], 16) % 2 == 1
    wait_for_indexer_tip(rpc, int(final_header["number"], 16), final_header["hash"])

    _assert_block_filter_odd_even_views(
        rpc, backend, (lock_odd, odd_hash), (lock_even, even_hash, even_height)
    )


# TEST-MAP: IDX-CFG-07
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-07")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_block_filter_invalid_syntax_and_runtime_type_error(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-07`: invalid `block_filter` syntax panics at startup; non-bool panics sync task."""

    def _inject_bad_syntax(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["block_filter"] = "block.header.."

    _, output = _run_ckb_expect_startup_failure(backend, _inject_bad_syntax)
    assert (
        "compile block_filter" in output or "ParseError" in output
    ), f"Expected Rhai compile panic for invalid block_filter, got:\n{output[-800:]}"

    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"cfg07_type_err_{backend}",
            premine_blocks=0,
            block_filter="123",
            wait_indexer=False,
        )
    )
    rpc = node.getClient()
    mine_empty_blocks(rpc, 2)
    log_path = Path(node.ckb_dir) / "node.log"

    def _sync_panicked() -> bool:
        if not log_path.is_file():
            return False
        text = log_path.read_text(encoding="utf-8", errors="ignore")
        return "ErrorMismatchOutputType" in text and "eval block_filter" in text

    wait_until(
        _sync_panicked,
        timeout=12.0,
        interval=0.1,
        desc=f"runtime type error panic for {backend} block_filter",
    )
    assert (
        rpc.get_indexer_tip() is None
    ), f"Expected get_indexer_tip() to remain None after block_filter panic ({backend})"


def _spend_cell_group(
    rpc: Any,
    src_tx: Dict[str, Any],
    indices: Sequence[int],
    sink_lock: Dict[str, str],
    cell_dep: Dict[str, Any],
) -> Dict[str, Any]:
    """Spend selected outputs of `src_tx` into `sink_lock` and sync the indexer tip."""
    inputs = [make_output_cell_input(src_tx, idx) for idx in indices]
    total_cap = sum(cell.capacity for cell in inputs)
    spend_tx = build_transfer_tx(
        TxBuildParams(
            inputs=inputs,
            fee=DEFAULT_TX_FEE,
            outputs=[OutputSpec(total_cap - DEFAULT_TX_FEE, sink_lock)],
            cell_deps=[cell_dep],
            sign=False,
        )
    )
    _commit_tx(rpc, spend_tx)
    tip_header = rpc.get_tip_header()
    return wait_for_indexer_tip(rpc, int(tip_header["number"], 16), tip_header["hash"])


def _indexed_out_points(rpc: Any, search_key: Dict[str, Any], backend: str) -> set:
    page = assert_cells_page_schema(
        rpc.get_cells(search_key, "asc", "0x64", None), backend=backend
    )
    return {
        (cell["out_point"]["tx_hash"], int(cell["out_point"]["index"], 16))
        for cell in page["objects"]
    }


def _seed_mixed_filter_source_tx(
    rpc: Any,
) -> Tuple[DeployedContract, Dict[str, str], Dict[str, Any], str]:
    """Commit 6 outputs spanning indexed/unindexed type.args, data, and capacity criteria."""
    dev_ctx, contract = _setup_contract(rpc)
    tracked_lock = make_script(contract.type_hash, "type", "0xcf08")
    type_ok = make_script(contract.type_hash, "type", "0x01")
    type_no = make_script(contract.type_hash, "type", "0x00")
    src_tx = _build_funded_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, tracked_lock, type_no, "0xaa"),  # 0: unindexed
            OutputSpec(200 * _CKB, tracked_lock, type_ok, "0xaa"),  # 1: INDEXED
            OutputSpec(250 * _CKB, tracked_lock, type_ok, "0xaa"),  # 2: INDEXED
            OutputSpec(200 * _CKB, tracked_lock, type_ok, "0xbb"),  # 3: unindexed
            OutputSpec(150 * _CKB, tracked_lock, type_ok, "0xaa"),  # 4: unindexed
            OutputSpec(300 * _CKB, tracked_lock, type_ok, "0xaa"),  # 5: INDEXED
        ],
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    src_hash, _, _ = _commit_tx(rpc, src_tx)
    tip_header = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(tip_header["number"], 16), tip_header["hash"])
    return contract, tracked_lock, src_tx, src_hash


# TEST-MAP: IDX-CFG-08
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-08")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_cell_filter_valid_rhai_mixed_inputs_and_invalid_syntax(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-08`: valid `cell_filter` + PR #5245 mixed inputs on both backends & bad syntax."""

    def _inject_bad_cell_filter(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["cell_filter"] = "output.type.."

    _, output = _run_ckb_expect_startup_failure(backend, _inject_bad_cell_filter)
    assert (
        "compile cell_filter" in output or "ParseError" in output
    ), f"Expected Rhai compile panic for invalid cell_filter, got:\n{output[-800:]}"

    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"cfg08_valid_{backend}",
            premine_blocks=8,
            cell_filter=(
                'output.type?.args == "0x01" && output_data == "0x01000000aa" '
                f'&& output.capacity.to_uint() >= "{hex(200 * _CKB)}".to_uint()'
            ),
        )
    )
    rpc = node.getClient()
    contract, tracked_lock, src_tx, src_hash = _seed_mixed_filter_source_tx(rpc)
    sink_lock = make_script(contract.type_hash, "type", "0xcf99")

    key = _make_search_key(tracked_lock, "lock", "exact")
    assert _indexed_out_points(rpc, key, backend) == {
        (src_hash, 1),
        (src_hash, 2),
        (src_hash, 5),
    }
    cap_resp = assert_cells_capacity_schema(
        rpc.get_cells_capacity(key), allow_null=False
    )
    assert cap_resp is not None and int(cap_resp["capacity"], 16) == 750 * _CKB

    # PR #5245 Group A ([unindexed 0, indexed 1]) and Group B ([indexed 2, unindexed 3, indexed 5]).
    _spend_cell_group(rpc, src_tx, (0, 1), sink_lock, contract.cell_dep)
    assert _indexed_out_points(rpc, key, backend) == {(src_hash, 2), (src_hash, 5)}

    tip = _spend_cell_group(rpc, src_tx, (2, 3, 5), sink_lock, contract.cell_dep)
    assert _indexed_out_points(rpc, key, backend) == set()
    _assert_empty_capacity_for_backend(rpc, backend, key, tip)


def _create_and_spend_typeless_cell(
    rpc: Any, backend: str
) -> Tuple[Dict[str, str], str, str]:
    """Create a type-less cell plus a typed decoy, assert initial indexing, then spend it."""
    dev_ctx, contract = _setup_contract(rpc)
    target_lock = make_script(contract.type_hash, "type", "0x1301")
    sink_lock = make_script(contract.type_hash, "type", "0x1302")
    some_type = make_script(contract.type_hash, "type", "0x99")

    create_tx = _build_funded_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, target_lock, None, "0x"),
            OutputSpec(200 * _CKB, target_lock, some_type, "0x"),
        ],
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    create_hash, _, _ = _commit_tx(rpc, create_tx)
    tip_header = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(tip_header["number"], 16), tip_header["hash"])

    key = _make_search_key(target_lock, "lock", "exact")
    cells_before = assert_cells_page_schema(
        rpc.get_cells(key, "asc", "0x64", None), backend=backend
    )
    assert len(cells_before["objects"]) == 1
    assert cells_before["objects"][0]["out_point"] == {
        "tx_hash": create_hash,
        "index": "0x0",
    }

    typeless_cell = make_output_cell_input(create_tx, 0)
    spend_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[typeless_cell],
            fee=DEFAULT_TX_FEE,
            outputs=[OutputSpec(typeless_cell.capacity - DEFAULT_TX_FEE, sink_lock)],
            cell_deps=[contract.cell_dep],
            sign=False,
        )
    )
    spend_hash, _, _ = _commit_tx(rpc, spend_tx)
    tip_header = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(tip_header["number"], 16), tip_header["hash"])
    return target_lock, create_hash, spend_hash


# TEST-MAP: IDX-CFG-08
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-08")
@pytest.mark.known_ckb_bug("FIND-IDX-13")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_cell_filter_find_idx_13_typeless_input_sentinel(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-08` / `FIND-IDX-13`: `cell_filter = "output.type == ()"` on type-less spend.

    Upstream bug (`util/rich-indexer/src/indexer/insert.rs:621-637`):
    `build_cell_output` fabricates `Some(Script::default())` when a consumed output has
    no type script (`type_script_id IS NULL`), causing `output.type == ()` to evaluate to
    `false` on the input side and omitting the spending `input` transaction history row in
    RichIndexer (whereas RocksDB Indexer records both creation `output` and spend `input`).

    When upstream fixes `insert.rs:636` to pass `None` when `type_script_id` is `NULL`,
    RichIndexer will also return both `(create_hash, "output", "0x0")` and
    `(spend_hash, "input", "0x0")`.
    """
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"cfg08_find13_{backend}",
            premine_blocks=8,
            cell_filter="output.type == ()",
        )
    )
    rpc = node.getClient()
    target_lock, create_hash, spend_hash = _create_and_spend_typeless_cell(rpc, backend)
    key = _make_search_key(target_lock, "lock", "exact")

    cells_after = assert_cells_page_schema(
        rpc.get_cells(key, "asc", "0x64", None), backend=backend
    )
    assert cells_after["objects"] == []

    txs_after = assert_transactions_page_schema(
        rpc.get_transactions(key, "asc", "0x64", None),
        grouped=False,
        backend=backend,
    )
    observed = [
        (item["tx_hash"], item["io_type"], item["io_index"])
        for item in txs_after["objects"]
    ]
    if backend == "indexer":
        assert observed == [
            (create_hash, "output", "0x0"),
            (spend_hash, "input", "0x0"),
        ]
    else:
        assert observed == [(create_hash, "output", "0x0")], (
            "FIND-IDX-13 sentinel: RichIndexer unexpectedly recorded input history for "
            f"type-less cell under `output.type == ()` (upstream may have fixed insert.rs:636): "
            f"{observed!r}"
        )


def _seed_chain_for_init_tip(rpc: Any) -> _InitTipSeed:
    """Seed two distinct cells separated by `init_height` while indexer is disabled."""
    mine_empty_blocks(rpc, 4)
    dev_ctx, contract = _setup_contract(rpc)
    deps = [dev_ctx.secp256k1_dep_group, contract.cell_dep]
    lock_before = make_script(contract.type_hash, "type", "0x0901")
    lock_after = make_script(contract.type_hash, "type", "0x0902")

    tx_before = _build_funded_tx(
        contract.change_cell,
        [OutputSpec(200 * _CKB, lock_before, None, "0x01")],
        deps,
    )
    tx_before_hash, before_height, _ = _commit_tx(rpc, tx_before)
    init_height = max(before_height, 5)
    if rpc.get_tip_block_number() < init_height:
        mine_empty_blocks(rpc, init_height - rpc.get_tip_block_number())

    tx_after = _build_funded_tx(
        make_output_cell_input(tx_before, 1),
        [OutputSpec(250 * _CKB, lock_after, None, "0x02")],
        deps,
    )
    tx_after_hash, after_height, _ = _commit_tx(rpc, tx_after)
    assert after_height > init_height
    mine_empty_blocks(rpc, 2)
    tip_header = rpc.get_tip_header()
    return _InitTipSeed(
        lock_before=lock_before,
        lock_after=lock_after,
        tx_before_hash=tx_before_hash,
        tx_after_hash=tx_after_hash,
        cell_after_cap=250 * _CKB,
        init_height=init_height,
        init_hash=rpc.get_block_hash(hex(init_height)),
        lower_hash=rpc.get_block_hash(hex(max(1, init_height - 2))),
        tip_height=int(tip_header["number"], 16),
        tip_hash=tip_header["hash"],
    )


def _configure_init_tip_toml(
    node: CkbNode, backend: str, init_tip_hash: str, sqlite_path: str
) -> None:
    """Patch `node.ckb_toml_path` to enable `backend` via `rpc.modules` with `init_tip_hash`."""
    config = toml.load(node.ckb_toml_path)
    modules = [
        mod
        for mod in config.setdefault("rpc", {}).get("modules", [])
        if mod not in ("Indexer", "RichIndexer")
    ]
    modules.append("Indexer" if backend == "indexer" else "RichIndexer")
    config["rpc"]["modules"] = modules
    idx_cfg = config.setdefault("indexer_v2", {})
    idx_cfg["init_tip_hash"] = init_tip_hash
    if backend == "rich_indexer":
        idx_cfg["rich_indexer"] = {"db_type": "sqlite", "store": sqlite_path}
    Path(node.ckb_toml_path).write_text(toml.dumps(config), encoding="utf-8")


# TEST-MAP: IDX-CFG-09
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-09")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_init_tip_hash_fresh_jump_and_existing_higher_tip_ignored(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-09`: `init_tip_hash` skips `0..=H` on fresh store and is ignored when tip > H."""
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend="none",
            name=f"cfg09_{backend}",
            premine_blocks=0,
            wait_indexer=False,
        )
    )
    rpc = node.getClient()
    seed = _seed_chain_for_init_tip(rpc)
    managed: IndexerLightNode = node.indexer_managed
    sqlite_path = str(
        Path(node.ckb_dir) / "data" / "indexer" / "sqlite" / f"init_{backend}.db"
    )

    # Stop, wipe any default secondary_path / indexer dir, then start fresh with `init_tip_hash`.
    managed.stop(save_logs=False, clean=False)
    shutil.rmtree(Path(node.ckb_dir) / "data" / "indexer", ignore_errors=True)
    _configure_init_tip_toml(node, backend, seed.init_hash, sqlite_path)
    managed.restart_in_place(wait_indexer=True)

    tip = wait_for_indexer_tip(rpc, seed.tip_height, seed.tip_hash)
    assert_indexer_tip_synced(rpc, seed.tip_height, seed.tip_hash)

    before_key = _make_search_key(seed.lock_before, "lock", "exact")
    after_key = _make_search_key(seed.lock_after, "lock", "exact")

    assert (
        assert_cells_page_schema(
            rpc.get_cells(before_key, "asc", "0x64", None), backend=backend
        )["objects"]
        == []
    )
    assert (
        assert_transactions_page_schema(
            rpc.get_transactions(before_key, "asc", "0x64", None),
            grouped=False,
            backend=backend,
        )["objects"]
        == []
    )
    _assert_empty_capacity_for_backend(rpc, backend, before_key, tip)

    after_cells = assert_cells_page_schema(
        rpc.get_cells(after_key, "asc", "0x64", None), backend=backend
    )
    assert len(after_cells["objects"]) == 1
    assert after_cells["objects"][0]["out_point"] == {
        "tx_hash": seed.tx_after_hash,
        "index": "0x0",
    }
    after_cap = assert_cells_capacity_schema(
        rpc.get_cells_capacity(after_key), allow_null=False
    )
    assert after_cap is not None
    assert int(after_cap["capacity"], 16) == seed.cell_after_cap

    # Restart with existing higher tip (> lower_hash) — `init_tip_hash` must be ignored.
    managed.stop(save_logs=False, clean=False)
    _configure_init_tip_toml(node, backend, seed.lower_hash, sqlite_path)
    managed.restart_in_place(wait_indexer=True)

    assert_indexer_tip_synced(rpc, seed.tip_height, seed.tip_hash)
    assert (
        len(
            assert_cells_page_schema(
                rpc.get_cells(after_key, "asc", "0x64", None), backend=backend
            )["objects"]
        )
        == 1
    )
    assert (
        assert_cells_page_schema(
            rpc.get_cells(before_key, "asc", "0x64", None), backend=backend
        )["objects"]
        == []
    )

    # Incremental indexing continues normally after restart.
    mine_empty_blocks(rpc, 1)
    new_tip = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(new_tip["number"], 16), new_tip["hash"])
    assert_indexer_tip_synced(rpc, int(new_tip["number"], 16), new_tip["hash"])


# TEST-MAP: IDX-CFG-09
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-CFG-09")
@pytest.mark.parametrize(
    "bad_hash",
    [
        "not_a_hash",
        "0x1234",
        "aa" * 32,
    ],
)
def test_init_tip_hash_invalid_format_rejected(bad_hash: str) -> None:
    """`IDX-CFG-09`: non-H256 `indexer_v2.init_tip_hash` values fail config loading at startup."""

    def _inject_bad_init_tip(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["init_tip_hash"] = bad_hash

    exit_code, output = _run_ckb_expect_startup_failure("indexer", _inject_bad_init_tip)
    assert exit_code != 0
    assert (
        "init_tip_hash" in output
    ), f"Expected init_tip_hash config error, got:\n{output[-800:]}"


# ===========================================================================
# L2 Full (6 atomic points): IDX-CFG-10..14, IDX-CFG-16
# ===========================================================================


def _assert_custom_rocksdb_dirs(ckb_root: Path, store_cfg: str, sec_cfg: str) -> None:
    actual_store = (
        Path(store_cfg) if Path(store_cfg).is_absolute() else ckb_root / store_cfg
    )
    actual_sec = Path(sec_cfg) if Path(sec_cfg).is_absolute() else ckb_root / sec_cfg
    assert (
        actual_store / "CURRENT"
    ).is_file(), f"RocksDB CURRENT missing in {actual_store}"
    assert actual_sec.is_dir() and any(actual_sec.iterdir())
    assert not (ckb_root / "data" / "indexer" / "store" / "CURRENT").exists()
    assert not (ckb_root / "data" / "indexer" / "secondary_path").exists()


def _resolve_custom_store_pair(tmp_path: Path, path_mode: str) -> Tuple[str, str]:
    if path_mode == "relative":
        return "custom_rocks_store", "custom_rocks_secondary"
    abs_root = tmp_path / f"abs_idx_{uuid.uuid4().hex[:6]}"
    abs_root.mkdir(parents=True, exist_ok=True)
    return str(abs_root / "rocks_store"), str(abs_root / "rocks_secondary")


# TEST-MAP: IDX-CFG-10
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-10")
@pytest.mark.parametrize("path_mode", ["relative", "absolute"])
def test_custom_store_and_secondary_path_isolation_and_restart(
    indexer_custom_node_factory: Callable[..., CkbNode],
    tmp_path: Path,
    path_mode: str,
) -> None:
    """`IDX-CFG-10`: custom relative & absolute `store`/`secondary_path` isolation & persistence."""
    store_cfg, sec_cfg = _resolve_custom_store_pair(tmp_path, path_mode)
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend="indexer",
            name=f"cfg10_{path_mode}",
            premine_blocks=5,
            store=store_cfg,
            secondary_path=sec_cfg,
        )
    )
    rpc = node.getClient()
    dev_ctx, contract = _setup_contract(rpc)
    tracked_lock = make_script(contract.type_hash, "type", "0x1010")
    _commit_tx(
        rpc,
        _build_funded_tx(
            contract.change_cell,
            [OutputSpec(220 * _CKB, tracked_lock, None, "0x10")],
            [dev_ctx.secp256k1_dep_group, contract.cell_dep],
        ),
    )
    tip_header = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(tip_header["number"], 16), tip_header["hash"])
    _assert_custom_rocksdb_dirs(Path(node.ckb_dir), store_cfg, sec_cfg)

    query_spec = IndexerQuerySpec(
        search_key=_make_search_key(tracked_lock, "lock", "exact"),
        backend="indexer",
    )
    asserter = IndexerAsserter(rpc, backend="indexer")
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [query_spec], expected_tip_number=int(tip_header["number"], 16)
    )
    cells_before = rpc.get_cells(query_spec.search_key, "asc", "0x64", None)
    cap_before = rpc.get_cells_capacity(query_spec.search_key)

    node.indexer_managed.restart_in_place(wait_indexer=True)
    assert rpc.get_cells(query_spec.search_key, "asc", "0x64", None) == cells_before
    assert rpc.get_cells_capacity(query_spec.search_key) == cap_before
    _assert_custom_rocksdb_dirs(Path(node.ckb_dir), store_cfg, sec_cfg)

    mine_empty_blocks(rpc, 1)
    tip_header = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(tip_header["number"], 16), tip_header["hash"])
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [query_spec], expected_tip_number=int(tip_header["number"], 16)
    )


# TEST-MAP: IDX-CFG-11
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-11")
def test_rocksdb_background_jobs_and_keep_log_file_num(
    indexer_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """`IDX-CFG-11`: valid positive RocksDB tuning params work; `0` rejected as `NonZeroUsize`."""
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend="indexer",
            name="cfg11_rocks_params",
            premine_blocks=5,
            extra_indexer_v2={"db_background_jobs": 2, "db_keep_log_file_num": 2},
        )
    )
    rpc = node.getClient()
    dev_ctx = discover_dev_context(rpc)
    tip_header = rpc.get_tip_header()
    tip_height = int(tip_header["number"], 16)
    wait_for_indexer_tip(rpc, tip_height, tip_header["hash"])

    asserter = IndexerAsserter(rpc, backend="indexer")
    spec = IndexerQuerySpec(
        search_key=_make_search_key(dev_ctx.account1_cell.lock, "lock", "exact"),
        backend="indexer",
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [spec], expected_tip_number=tip_height
    )

    for key in ("db_background_jobs", "db_keep_log_file_num"):

        def _inject_zero(cfg: Dict[str, Any], _ckb_dir: str, field: str = key) -> None:
            cfg.setdefault("indexer_v2", {})[field] = 0

        exit_code, output = _run_ckb_expect_startup_failure("indexer", _inject_zero)
        assert exit_code != 0
        assert (
            "nonzero usize" in output and key in output
        ), f"Expected NonZeroUsize error for {key}=0, got:\n{output[-800:]}"


def _assert_invalid_db_types_rejected() -> None:
    for bad_type in ("mysql", "SQLite"):

        def _inject_bad_db_type(
            cfg: Dict[str, Any], _ckb_dir: str, db_type: str = bad_type
        ) -> None:
            cfg.setdefault("indexer_v2", {})["rich_indexer"] = {"db_type": db_type}

        exit_code, output = _run_ckb_expect_startup_failure(
            "rich_indexer", _inject_bad_db_type
        )
        assert exit_code != 0
        assert (
            "unknown variant" in output and bad_type in output
        ), f"Expected invalid db_type error for {bad_type!r}, got:\n{output[-800:]}"


# TEST-MAP: IDX-CFG-12
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-12")
def test_rich_indexer_sqlite_custom_nested_path_and_invalid_db_type(
    tmp_path: Path,
) -> None:
    """`IDX-CFG-12`: SQLite auto-creates nested dirs & persists; bad `db_type` fails."""
    nested_db = tmp_path / "deep_l1" / "deep_l2" / f"rich_{uuid.uuid4().hex[:8]}.db"
    assert not nested_db.parent.exists()

    def _set_nested_sqlite(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["rich_indexer"] = {
            "db_type": "sqlite",
            "store": str(nested_db),
        }

    with _patched_indexer_node(
        spec=IndexerNodeSpec(
            backend="rich_indexer",
            name="cfg12_sqlite_nested",
            premine_blocks=5,
        ),
        toml_mutator=_set_nested_sqlite,
    ) as node:
        rpc = node.getClient()
        dev_ctx = discover_dev_context(rpc)
        tip_header = rpc.get_tip_header()
        tip_height = int(tip_header["number"], 16)
        wait_for_indexer_tip(rpc, tip_height, tip_header["hash"])

        assert nested_db.is_file(), f"CKB did not auto-create SQLite DB at {nested_db}"
        with open(nested_db, "rb") as db_file:
            assert db_file.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
        assert not (
            Path(node.ckb_dir) / "data" / "indexer" / "sqlite" / "sqlite.db"
        ).exists()

        spec = IndexerQuerySpec(
            search_key=_make_search_key(dev_ctx.account1_cell.lock, "lock", "exact"),
            backend="rich_indexer",
        )
        IndexerAsserter(
            rpc, backend="rich_indexer"
        ).assert_inv_idx_07_recovery_matches_oracle(
            [spec], expected_tip_number=tip_height
        )
        cells_before = rpc.get_cells(spec.search_key, "asc", "0x64", None)
        cap_before = rpc.get_cells_capacity(spec.search_key)

        node.indexer_managed.restart_in_place(wait_indexer=True)
        assert rpc.get_cells(spec.search_key, "asc", "0x64", None) == cells_before
        assert rpc.get_cells_capacity(spec.search_key) == cap_before

    _assert_invalid_db_types_rejected()


# TEST-MAP: IDX-CFG-13
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-13")
@pytest.mark.known_ckb_bug("FIND-IDX-13")
def test_rich_indexer_postgres_default_port_8532_sentinel() -> None:
    """`IDX-CFG-13` / `FIND-IDX-13`: omitted `db_port` dials `8532`, NOT `5432`.

    Upstream defect (`util/app-config/src/configs/rich_indexer.rs:76` vs
    `resource/ckb.toml` comment `5432`): `RichIndexerConfig::default_db_port` returns
    `8532` instead of the documented PostgreSQL standard port `5432`.

    When upstream aligns `default_db_port` to `5432`, the connection probe will hit
    `5432` instead of `8532`.
    """

    def _inject_pg_omitting_port(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["rich_indexer"] = {
            "db_type": "postgres",
            "db_host": "127.0.0.1",
            "db_name": "ckb_cfg13_default_port",
            "db_user": "ckb_probe_8532",
            "db_password": "secret",
        }

    with ExitStack() as stack:
        assert not is_port_in_use(
            _PG_DEFAULT_PORT, "127.0.0.1"
        ), f"Port {_PG_DEFAULT_PORT} unexpectedly in use; cannot observe default PG port"
        listener_8532 = stack.enter_context(_MockPostgresListener(_PG_DEFAULT_PORT))
        listener_5432 = (
            stack.enter_context(_MockPostgresListener(_PG_STANDARD_PORT))
            if not is_port_in_use(_PG_STANDARD_PORT, "127.0.0.1")
            else None
        )
        exit_code, output = _run_ckb_expect_startup_failure(
            "rich_indexer", _inject_pg_omitting_port
        )

    assert exit_code != 0
    assert (
        "Failed to connect to rich-indexer database" in output
    ), f"Expected PG connect failure panic, got:\n{output[-800:]}"
    assert (
        listener_8532.connections
    ), "FIND-IDX-13 sentinel: expected CKB to dial default db_port 8532 when omitted"
    if listener_5432 is not None:
        assert (
            not listener_5432.connections
        ), "Expected zero connections to standard port 5432 while FIND-IDX-13 is unfixed"
    wire_blob = b"".join(listener_8532.payloads)
    assert _PG_SSL_REQUEST in wire_blob
    assert b"user\x00ckb_probe_8532\x00" in wire_blob
    assert b"database\x00postgres\x00" in wire_blob


def _assert_pg_sqlite_wildcard_parity(
    sqlite_rpc: Any, pg_rpc: Any, type_code_hash: str
) -> None:
    """Assert PG vs SQLite parity on `partial` `LIKE` wildcard escaping (`%`, `\\`, `_`)."""
    partial_key = {
        "script": make_script(type_code_hash, "type", "0x255c5f"),
        "script_type": "lock",
        "script_search_mode": "partial",
        "filter": {
            "output_data": "0x255c5f",
            "output_data_filter_mode": "partial",
        },
    }
    pg_cells = assert_cells_page_schema(
        pg_rpc.get_cells(partial_key, "asc", "0x64", None),
        backend="rich_indexer",
    )
    sqlite_cells = assert_cells_page_schema(
        sqlite_rpc.get_cells(partial_key, "asc", "0x64", None),
        backend="rich_indexer",
    )
    assert len(pg_cells["objects"]) == 1
    assert pg_cells["objects"] == sqlite_cells["objects"]
    assert pg_rpc.get_cells_capacity(partial_key) == sqlite_rpc.get_cells_capacity(
        partial_key
    )
    assert (
        pg_rpc.get_transactions(partial_key, "asc", "0x64", None)["objects"]
        == sqlite_rpc.get_transactions(partial_key, "asc", "0x64", None)["objects"]
    )


def _run_live_postgres_parity_and_like_escape(pg_cfg: _PgLiveConfig) -> None:
    """When live PostgreSQL is available, verify auto-creation, 4-RPC parity & LIKE escape."""
    db_name = f"ckb_idx_cfg13_{uuid.uuid4().hex[:10]}"

    def _inject_live_pg(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["rich_indexer"] = {
            "db_type": "postgres",
            "db_host": pg_cfg.host,
            "db_port": pg_cfg.port,
            "db_name": db_name,
            "db_user": pg_cfg.user,
            "db_password": pg_cfg.password,
        }

    try:
        with ExitStack() as stack:
            sqlite_node = stack.enter_context(
                _patched_indexer_node(
                    IndexerNodeSpec(
                        backend="rich_indexer",
                        name="cfg13_live_sqlite",
                        premine_blocks=8,
                    )
                )
            )
            pg_node = stack.enter_context(
                _patched_indexer_node(
                    IndexerNodeSpec(
                        backend="rich_indexer",
                        name="cfg13_live_pg",
                        premine_blocks=0,
                    ),
                    toml_mutator=_inject_live_pg,
                )
            )
            connect_and_sync_indexer_pair(sqlite_node, pg_node)
            sqlite_rpc = sqlite_node.getClient()
            dev_ctx, contract = _setup_contract(sqlite_rpc)
            _commit_tx(
                sqlite_rpc,
                _build_funded_tx(
                    contract.change_cell,
                    [
                        OutputSpec(
                            200 * _CKB,
                            make_script(contract.type_hash, "type", "0x255c5f"),
                            None,
                            "0xaa255c5fbb",
                        ),
                        OutputSpec(
                            200 * _CKB,
                            make_script(contract.type_hash, "type", "0x112233"),
                            None,
                            "0xaa112233bb",
                        ),
                    ],
                    [dev_ctx.secp256k1_dep_group, contract.cell_dep],
                ),
            )
            tip_num, tip_hash = connect_and_sync_indexer_pair(sqlite_node, pg_node)
            pg_rpc = pg_node.getClient()
            assert_indexer_tip_synced(pg_rpc, tip_num, tip_hash)
            _assert_pg_sqlite_wildcard_parity(sqlite_rpc, pg_rpc, contract.type_hash)
    finally:
        _drop_pg_database_best_effort(pg_cfg, db_name)


# TEST-MAP: IDX-CFG-13
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-13")
def test_rich_indexer_postgres_config_matrix_and_optional_live() -> None:
    """`IDX-CFG-13`: PG custom port wire check, unreachable host, invalid port & optional live."""
    # 1. Custom port wire handshake: proves `db_port` & `db_user` are honored and panic on drop.
    custom_port = find_free_port("127.0.0.1")

    def _inject_custom_pg(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["rich_indexer"] = {
            "db_type": "postgres",
            "db_host": "127.0.0.1",
            "db_port": custom_port,
            "db_name": "ckb_cfg13_custom",
            "db_user": "ckb_custom_pg_user",
            "db_password": "secret",
        }

    with _MockPostgresListener(custom_port) as listener:
        exit_code, output = _run_ckb_expect_startup_failure(
            "rich_indexer", _inject_custom_pg
        )
    assert exit_code != 0
    assert "Failed to connect to rich-indexer database" in output
    assert listener.connections
    wire_blob = b"".join(listener.payloads)
    assert _PG_SSL_REQUEST in wire_blob
    assert b"user\x00ckb_custom_pg_user\x00" in wire_blob

    # 2. Unreachable hostname fails fast at startup.
    def _inject_unreachable_host(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg.setdefault("indexer_v2", {})["rich_indexer"] = {
            "db_type": "postgres",
            "db_host": "nonexistent.invalid",
            "db_port": _PG_STANDARD_PORT,
            "db_name": "ckb_unreachable",
            "db_user": "postgres",
            "db_password": "secret",
        }

    rc_host, out_host = _run_ckb_expect_startup_failure(
        "rich_indexer", _inject_unreachable_host
    )
    assert rc_host != 0
    assert "Failed to connect to rich-indexer database" in out_host

    # 3. Invalid `db_port` values (`u16` overflow and negative) rejected by config parser.
    for bad_port in (70_000, -1):

        def _inject_bad_port(
            cfg: Dict[str, Any], _ckb_dir: str, port_val: int = bad_port
        ) -> None:
            cfg.setdefault("indexer_v2", {})["rich_indexer"] = {
                "db_type": "postgres",
                "db_port": port_val,
            }

        rc_port, out_port = _run_ckb_expect_startup_failure(
            "rich_indexer", _inject_bad_port
        )
        assert rc_port != 0
        assert (
            "db_port" in out_port and "u16" in out_port
        ), f"Expected u16 config error for db_port={bad_port}, got:\n{out_port[-800:]}"

    # 4. If external PG credentials are provided in env, execute full live PG verification.
    pg_cfg = _parse_pg_live_config()
    if pg_cfg is not None:
        _run_live_postgres_parity_and_like_escape(pg_cfg)


# TEST-MAP: IDX-CFG-14
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-14")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_legacy_indexer_section_ignored_in_favor_of_indexer_v2(backend: str) -> None:
    """`IDX-CFG-14`: legacy `[indexer]` section is accepted & ignored; `[indexer_v2]` governs."""
    legacy_store = "legacy_ignored_store"

    def _inject_legacy_section(cfg: Dict[str, Any], _ckb_dir: str) -> None:
        cfg["indexer"] = {
            "store": legacy_store,
            "request_limit": 1,
            "search_limit": 1,
            "arbitrary_legacy_flag": True,
        }

    with _patched_indexer_node(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"cfg14_legacy_{backend}",
            premine_blocks=5,
            request_limit=5,
            store="v2_active_store" if backend == "indexer" else None,
        ),
        toml_mutator=_inject_legacy_section,
    ) as node:
        rpc = node.getClient()
        dev_ctx = discover_dev_context(rpc)
        tip_header = rpc.get_tip_header()
        tip_height = int(tip_header["number"], 16)
        wait_for_indexer_tip(rpc, tip_height, tip_header["hash"])

        # Legacy `store` must never be created; `[indexer_v2].request_limit=5` governs.
        assert not (Path(node.ckb_dir) / legacy_store).exists()
        assert not (Path(node.ckb_dir) / "data" / legacy_store).exists()
        if backend == "indexer":
            assert (Path(node.ckb_dir) / "v2_active_store" / "CURRENT").is_file()

        key = _make_search_key(dev_ctx.account1_cell.lock, "lock", "exact")
        ok_resp = rpc.call_full("get_cells", [key, "asc", "0x5", None])
        assert_cells_page_schema(assert_jsonrpc_result(ok_resp), backend=backend)

        err_resp = rpc.call_full("get_cells", [key, "asc", "0x6", None])
        assert_jsonrpc_error(err_resp, -1200, "limit must be less than 5")

        asserter = IndexerAsserter(rpc, backend=backend)
        asserter.assert_inv_idx_07_recovery_matches_oracle(
            [IndexerQuerySpec(search_key=key, backend=backend, limit=5)],
            expected_tip_number=tip_height,
        )


# TEST-MAP: IDX-CFG-16
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-CFG-16")
@pytest.mark.known_ckb_bug("FIND-IDX-13")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_unknown_config_keys_and_ineffective_search_limit(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`IDX-CFG-16` / `FIND-IDX-13`: unknown keys are ignored; `search_limit` has no effect.

    Upstream behavior (`util/app-config/src/configs/indexer.rs:9,40` and
    `util/app-config/src/configs/rich_indexer.rs:28`): neither `IndexerConfig` nor
    `RichIndexerConfig` derives `#[serde(deny_unknown_fields)]`, so writing the historical
    misnomer `search_limit = 5` (instead of `request_limit`) or arbitrary unknown keys
    silently passes startup and leaves `limit = 10` completely unrestricted.
    """
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"cfg16_unknown_{backend}",
            premine_blocks=8,
            extra_indexer_v2={
                "search_limit": 5,
                "unknown_foo": 1,
                "unknown_flag": True,
            },
            extra_rich_indexer=(
                {"search_limit": 2, "unknown_rich_key": "ignored"}
                if backend == "rich_indexer"
                else None
            ),
        )
    )
    rpc = node.getClient()
    dev_ctx, contract = _setup_contract(rpc)
    bulk_lock = make_script(contract.type_hash, "type", "0x1616")

    # Seed 12 live outputs under `bulk_lock` so `limit = 0xa (10)` returns 10 items (> 5).
    outputs = [OutputSpec(150 * _CKB, bulk_lock, None, "0x") for _ in range(12)]
    bulk_tx = _build_funded_tx(
        contract.change_cell,
        outputs,
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    _commit_tx(rpc, bulk_tx)
    tip_header = rpc.get_tip_header()
    tip_height = int(tip_header["number"], 16)
    wait_for_indexer_tip(rpc, tip_height, tip_header["hash"])

    key = _make_search_key(bulk_lock, "lock", "exact")
    cells_page = assert_cells_page_schema(
        assert_jsonrpc_result(rpc.call_full("get_cells", [key, "asc", "0xa", None])),
        backend=backend,
    )
    assert len(cells_page["objects"]) == 10, (
        f"FIND-IDX-13: search_limit=5 must be silently ignored and allow limit=10 ({backend}), "
        f"got {len(cells_page['objects'])}"
    )

    txs_page = assert_transactions_page_schema(
        assert_jsonrpc_result(
            rpc.call_full("get_transactions", [key, "asc", "0xa", None])
        ),
        grouped=False,
        backend=backend,
    )
    assert len(txs_page["objects"]) == 10

    cap = assert_cells_capacity_schema(rpc.get_cells_capacity(key), allow_null=False)
    assert cap is not None
    assert int(cap["capacity"], 16) == 12 * 150 * _CKB
    assert_indexer_tip_synced(rpc, tip_height, tip_header["hash"])
