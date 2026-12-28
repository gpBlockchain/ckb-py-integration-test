"""Shared lightweight dual-backend fixtures for Domain 3 (Indexer / RichIndexer) v2.

Wraps `framework.light_fixture.LightDevNode` without modifying shared framework
files to support 3 isolated lightweight startup modes (`indexer`, `rich_indexer`,
and `none`), guarantees per-node SQLite isolation, uses condition polling
(`wait_until`) with zero bare sleep calls, and guarantees zero-leak teardown.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, fields as dataclass_fields, replace
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import uuid

import pytest
import requests
import toml

from framework.helper.indexer_builder import (
    ChainOracleState,
    GoldenCellMatrix,
    scan_chain_oracle,
    seed_golden_cell_matrix,
)
from framework.helper.tx_pool_builder import mine_empty_blocks, wait_until
from framework.indexer_asserter import IndexerAsserter
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightDevNode,
    LightNodeOptions,
    PortInUseError,
    find_free_port,
    is_port_in_use,
    wait_rpc_ready,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode

VALID_INDEXER_MODES = frozenset(("indexer", "rich_indexer", "none"))
VALID_ENABLE_VIA = frozenset(("cli", "modules"))

_ACTIVE_SQLITE_LOCK = threading.Lock()
_ACTIVE_SQLITE_PATHS: Dict[str, int] = {}

__all__ = [
    "IndexerNodeSpec",
    "IndexerLightNode",
    "IndexerGoldenPair",
    "wait_for_indexer_tip",
    "indexer_light_node",
    "connect_and_sync_indexer_pair",
    "create_indexer_golden_pair",
]


@dataclass(frozen=True)
class IndexerNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Configuration bundle for launching an isolated Domain 3 lightweight node."""

    backend: str = "indexer"
    name: str = "idx_light"
    premine_blocks: int = 0
    enable_via: str = "cli"
    index_tx_pool: Optional[bool] = None
    request_limit: Optional[int] = None
    timeout_limit: Optional[int] = None
    poll_interval: Optional[int] = None
    block_filter: Optional[str] = None
    cell_filter: Optional[str] = None
    init_tip_hash: Optional[str] = None
    store: Optional[str] = None
    secondary_path: Optional[str] = None
    rich_indexer_store: Optional[str] = None
    enable_ws: bool = False
    enable_tcp: bool = False
    extra_indexer_v2: Optional[Dict[str, Any]] = None
    extra_rich_indexer: Optional[Dict[str, Any]] = None
    ckb_config_overrides: Optional[Dict[str, Any]] = None
    extra_cli_args: Tuple[str, ...] = ()
    wait_indexer: Optional[bool] = None
    ready_timeout: float = 25.0


@dataclass(frozen=True)
class IndexerGoldenPair:  # pylint: disable=too-many-instance-attributes
    """Synced RocksDB Indexer + SQLite RichIndexer pair seeded with Golden Cell Matrix."""

    indexer_node: CkbNode
    rich_node: CkbNode
    indexer_rpc: RPCClient
    rich_rpc: RPCClient
    matrix: GoldenCellMatrix
    oracle: ChainOracleState
    tip_number: int
    tip_hash: str

    def backend_nodes(self) -> Tuple[Tuple[str, CkbNode], Tuple[str, CkbNode]]:
        """Return `(("indexer", node_a), ("rich_indexer", node_b))` for parametrization."""
        return (("indexer", self.indexer_node), ("rich_indexer", self.rich_node))


def _single_shot_rpc(rpc: Any, method: str, params: List[Any], timeout: float) -> Any:
    """Perform a single non-retrying JSON-RPC call bounded by `timeout`."""
    if hasattr(rpc, "call_full"):
        resp = rpc.call_full(method, params, timeout=timeout)
        if not isinstance(resp, dict) or "error" in resp:
            return None
        return resp.get("result")
    return getattr(rpc, method)(*params)


def wait_for_indexer_tip(
    rpc: Any,
    target_number: int,
    target_hash: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Poll `get_indexer_tip` with deadline-bounded single-shot HTTP calls."""
    expected_hash = target_hash.lower() if target_hash is not None else None
    matched: Dict[str, Any] = {}
    deadline = time.monotonic() + timeout

    def _ready() -> bool:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            tip = _single_shot_rpc(rpc, "get_indexer_tip", [], min(0.5, remaining))
        except requests.RequestException:
            return False
        if not isinstance(tip, dict) or time.monotonic() > deadline:
            return False
        num = int(tip["block_number"], 16)
        is_match = (
            (num == target_number and tip["block_hash"].lower() == expected_hash)
            if expected_hash is not None
            else (num >= target_number)
        )
        if is_match:
            matched["tip"] = tip
        return is_match

    wait_until(
        _ready,
        timeout=timeout,
        interval=0.05,
        desc=f"indexer tip ({target_number}, {expected_hash})",
    )
    return matched["tip"]


def _allocate_distinct_port(used_ports: set) -> int:
    port = find_free_port("127.0.0.1")
    while port in used_ports:
        port = find_free_port("127.0.0.1")
    used_ports.add(port)
    return port


class IndexerLightNode(LightDevNode):  # pylint: disable=too-many-instance-attributes
    """`LightDevNode` subclass supporting `indexer`, `rich_indexer`, and `none` modes."""

    def __init__(self, spec: Optional[IndexerNodeSpec] = None):
        self.spec = spec or IndexerNodeSpec()
        if self.spec.backend not in VALID_INDEXER_MODES:
            raise ValueError(f"Unsupported backend mode: {self.spec.backend!r}")
        if self.spec.enable_via not in VALID_ENABLE_VIA:
            raise ValueError(f"Unsupported enable_via: {self.spec.enable_via!r}")
        self.ws_port: Optional[int] = None
        self.tcp_port: Optional[int] = None
        self.sqlite_store_path: Optional[str] = None
        self._claimed_sqlite_path: Optional[str] = None
        self._sqlite_lock_fd: Optional[int] = None
        options = LightNodeOptions(
            name=self.spec.name,
            premine_blocks=self.spec.premine_blocks,
            ckb_config_overrides=self.spec.ckb_config_overrides,
            wait_indexer=(
                self.spec.backend != "none"
                if self.spec.wait_indexer is None
                else self.spec.wait_indexer
            ),
            ready_timeout=self.spec.ready_timeout,
        )
        super().__init__(options=options)

    def _build_run_cmd(self) -> List[str]:
        cmd = ["./ckb", "run"]
        if self.spec.enable_via == "cli":
            if self.spec.backend == "indexer":
                cmd.append("--indexer")
            elif self.spec.backend == "rich_indexer":
                cmd.append("--rich-indexer")
        cmd.extend(self.spec.extra_cli_args)
        cmd.append("--skip-spec-check")
        return cmd

    def _build_indexer_v2_table(self, ckb_dir: str) -> Dict[str, Any]:
        section: Dict[str, Any] = {}
        scalar_keys = (
            ("index_tx_pool", self.spec.index_tx_pool),
            ("request_limit", self.spec.request_limit),
            ("timeout_limit", self.spec.timeout_limit),
            ("poll_interval", self.spec.poll_interval),
            ("block_filter", self.spec.block_filter),
            ("cell_filter", self.spec.cell_filter),
            ("init_tip_hash", self.spec.init_tip_hash),
            ("store", self.spec.store),
            ("secondary_path", self.spec.secondary_path),
        )
        for key, val in scalar_keys:
            if val is not None:
                section[key] = val
        if self.spec.extra_indexer_v2:
            section.update(self.spec.extra_indexer_v2)

        if self.spec.backend == "rich_indexer" or self.spec.extra_rich_indexer:
            rich_cfg: Dict[str, Any] = {}
            if self.spec.backend == "rich_indexer":
                db_name = f"rich_{uuid.uuid4().hex[:8]}.db"
                default_store = str(
                    Path(ckb_dir) / "data" / "indexer" / "sqlite" / db_name
                )
                self.sqlite_store_path = self.spec.rich_indexer_store or default_store
                rich_cfg["db_type"] = "sqlite"
                rich_cfg["store"] = self.sqlite_store_path
            if self.spec.extra_rich_indexer:
                rich_cfg.update(self.spec.extra_rich_indexer)
                if "store" in rich_cfg:
                    self.sqlite_store_path = str(rich_cfg["store"])
            section["rich_indexer"] = rich_cfg
        return section

    def _claim_sqlite_path(self, raw_path: str, ckb_dir: str) -> str:
        resolved = Path(raw_path)
        if not resolved.is_absolute():
            resolved = Path(ckb_dir) / resolved
        real_path = os.path.realpath(str(resolved))
        norm_key = os.path.normcase(real_path)
        if sys.platform == "darwin":
            norm_key = norm_key.lower()
        owner = id(self)
        with _ACTIVE_SQLITE_LOCK:
            existing_owner = _ACTIVE_SQLITE_PATHS.get(norm_key)
            if existing_owner is not None and existing_owner != owner:
                raise ValueError(
                    "SQLite rich_indexer store path is already in use by another "
                    f"active node: {real_path}"
                )
            if (
                self._claimed_sqlite_path == norm_key
                and self._sqlite_lock_fd is not None
            ):
                return real_path
            lock_path = f"{real_path}.orca_lock"
            Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(lock_fd)
                raise ValueError(
                    "SQLite rich_indexer store path is locked by another active "
                    f"process: {real_path}"
                ) from exc
            if self._claimed_sqlite_path and self._claimed_sqlite_path != norm_key:
                self._release_sqlite_path_unlocked()
            _ACTIVE_SQLITE_PATHS[norm_key] = owner
            self._claimed_sqlite_path = norm_key
            self._sqlite_lock_fd = lock_fd
        return real_path

    def _release_sqlite_path_unlocked(self) -> None:
        owner = id(self)
        if (
            self._claimed_sqlite_path is not None
            and _ACTIVE_SQLITE_PATHS.get(self._claimed_sqlite_path) == owner
        ):
            del _ACTIVE_SQLITE_PATHS[self._claimed_sqlite_path]
        self._claimed_sqlite_path = None
        if self._sqlite_lock_fd is not None:
            try:
                fcntl.flock(self._sqlite_lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._sqlite_lock_fd)
            except OSError:
                pass
            self._sqlite_lock_fd = None

    def _release_sqlite_path(self) -> None:
        with _ACTIVE_SQLITE_LOCK:
            self._release_sqlite_path_unlocked()

    def _patch_ckb_toml(self) -> None:
        assert self.node is not None
        config = toml.load(self.node.ckb_toml_path)
        rpc_section = config.setdefault("rpc", {})

        modules = [
            mod
            for mod in rpc_section.get("modules", [])
            if mod not in ("Indexer", "RichIndexer")
        ]
        if self.spec.enable_via == "modules":
            if self.spec.backend == "indexer":
                modules.append("Indexer")
            elif self.spec.backend == "rich_indexer":
                modules.append("RichIndexer")
        rpc_section["modules"] = modules
        self.node.ckb_config["ckb_rpc_modules"] = list(modules)

        used_ports = {self.rpc_port, self.p2p_port}
        if self.spec.enable_ws:
            self.ws_port = _allocate_distinct_port(used_ports)
            ws_addr = f"127.0.0.1:{self.ws_port}"
            rpc_section["ws_listen_address"] = ws_addr
            self.node.ckb_config["ckb_ws_listen_address"] = ws_addr
        else:
            rpc_section.pop("ws_listen_address", None)
        if self.spec.enable_tcp:
            self.tcp_port = _allocate_distinct_port(used_ports)
            tcp_addr = f"127.0.0.1:{self.tcp_port}"
            rpc_section["tcp_listen_address"] = tcp_addr
            self.node.ckb_config["ckb_tcp_listen_address"] = tcp_addr
        else:
            rpc_section.pop("tcp_listen_address", None)

        idx_section = self._build_indexer_v2_table(self.node.ckb_dir)
        if idx_section:
            existing = config.get("indexer_v2", {})
            existing.update(idx_section)
            config["indexer_v2"] = existing
            rich_cfg = existing.get("rich_indexer")
            if (
                isinstance(rich_cfg, dict)
                and rich_cfg.get("db_type", "sqlite") == "sqlite"
                and "store" in rich_cfg
            ):
                canonical = self._claim_sqlite_path(
                    str(rich_cfg["store"]), self.node.ckb_dir
                )
                self.sqlite_store_path = canonical

        Path(self.node.ckb_toml_path).write_text(toml.dumps(config), encoding="utf-8")

    def _launch_child(self) -> None:
        assert self.node is not None
        log_path = Path(self.node.ckb_dir) / "node.log"
        log_file = None
        proc = None
        try:
            # pylint: disable=consider-using-with
            log_file = open(log_path, "ab")
            proc = subprocess.Popen(
                self._build_run_cmd(),
                cwd=self.node.ckb_dir,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            self._log_file = log_file
            self._process = proc
            self.node.ckb_pid = proc.pid
        except BaseException:
            if proc is not None:
                self._process = proc
                self._terminate_process()
            if log_file is not None:
                self._log_file = log_file
                self._close_log_file()
            self.node.ckb_pid = -1
            raise

    def _assert_extra_ports_available(self) -> None:
        for port in (self.ws_port, self.tcp_port):
            if port is not None and is_port_in_use(port, "127.0.0.1"):
                raise PortInUseError(f"Port 127.0.0.1:{port} is already in use")

    def _start_once(self) -> CkbNode:
        assert self.node is not None
        self._assert_ports_available()
        os.makedirs(self.node.ckb_dir, exist_ok=False)
        self._owns_node_dir = True
        self.node.prepare(other_ckb_config=dict(self._overrides))
        self._patch_ckb_toml()
        self._assert_extra_ports_available()
        self._launch_child()

        wait_rpc_ready(
            self.node,
            timeout=self.options.ready_timeout,
            process=self._process,
            expected_p2p_port=self.p2p_port,
        )
        if self.options.premine_blocks > 0:
            mine_empty_blocks(
                self.node.getClient(),
                self.options.premine_blocks,
                timeout=self.options.ready_timeout,
            )
        if self.options.wait_indexer:
            tip_header = self.node.getClient().get_tip_header()
            wait_for_indexer_tip(
                self.node.getClient(),
                int(tip_header["number"], 16),
                tip_header["hash"],
                timeout=self.options.ready_timeout,
            )
        return self.node

    def stop(self, save_logs: bool = False, clean: bool = True) -> Optional[Path]:
        """Stop child process and release claimed SQLite path on full teardown."""
        try:
            return super().stop(save_logs=save_logs, clean=clean)
        finally:
            if clean:
                self._release_sqlite_path()

    def restart_in_place(self, wait_indexer: Optional[bool] = None) -> CkbNode:
        """Stop process cleanly without deleting `ckb_dir`, then relaunch and wait."""
        assert self.node is not None
        self.stop(save_logs=False, clean=False)
        try:
            self._launch_child()
            wait_rpc_ready(
                self.node,
                timeout=self.options.ready_timeout,
                process=self._process,
                expected_p2p_port=self.p2p_port,
            )
            should_wait = (
                self.options.wait_indexer if wait_indexer is None else wait_indexer
            )
            if should_wait:
                tip_header = self.node.getClient().get_tip_header()
                wait_for_indexer_tip(
                    self.node.getClient(),
                    int(tip_header["number"], 16),
                    tip_header["hash"],
                    timeout=self.options.ready_timeout,
                )
        except BaseException:
            self.stop(save_logs=False, clean=False)
            raise
        return self.node


@contextmanager
def indexer_light_node(
    spec: Optional[IndexerNodeSpec] = None,
    keep_logs_on_error: bool = True,
    request: Any = None,
) -> Iterator[CkbNode]:
    """Context manager yielding an isolated Domain 3 `CkbNode` with guaranteed cleanup."""
    managed = IndexerLightNode(spec=spec)
    initial_failed = (
        getattr(getattr(request, "session", None), "testsfailed", 0)
        if request is not None
        else 0
    )
    failed = False
    try:
        node = managed.start(keep_logs_on_error=keep_logs_on_error)
        node.indexer_managed = managed
        yield node
    except BaseException:
        failed = True
        raise
    finally:
        session = getattr(request, "session", None) if request is not None else None
        has_test_failure = (
            session is not None and getattr(session, "testsfailed", 0) > initial_failed
        )
        managed.stop(
            save_logs=keep_logs_on_error and (failed or has_test_failure), clean=True
        )


_RELAY3_PROTOCOL_ID = 0x65


def _has_relay3_peer(rpc: Any, peer_id: str, req_timeout: float) -> bool:
    peers = _single_shot_rpc(rpc, "get_peers", [], req_timeout)
    if not isinstance(peers, list):
        return False
    return any(
        isinstance(peer, dict)
        and peer.get("node_id") == peer_id
        and any(
            int(proto["id"], 16) == _RELAY3_PROTOCOL_ID
            for proto in peer.get("protocols", [])
        )
        for peer in peers
    )


def _peer_is_connected(rpc: Any, peer_id: str, req_timeout: float) -> bool:
    peers = _single_shot_rpc(rpc, "get_peers", [], req_timeout)
    return isinstance(peers, list) and any(
        isinstance(peer, dict) and peer.get("node_id") == peer_id for peer in peers
    )


def _kick_stalled_sync(
    src_rpc: Any,
    dst_rpc: Any,
    peer_info: Tuple[str, str, str],
    deadline: float,
) -> None:
    """Reconnect a stalled peer pair so CKB Sync immediately exchanges GetHeaders."""
    src_peer_id, dst_peer_id, src_peer_addr = peer_info
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        return
    req_timeout = min(0.5, remaining)
    try:
        _single_shot_rpc(dst_rpc, "remove_node", [src_peer_id], req_timeout)
        _single_shot_rpc(src_rpc, "remove_node", [dst_peer_id], req_timeout)
        disconnect_end = min(deadline, time.monotonic() + 2.0)
        while time.monotonic() < disconnect_end:
            if not _peer_is_connected(
                dst_rpc, src_peer_id, min(0.3, disconnect_end - time.monotonic())
            ) and not _peer_is_connected(
                src_rpc, dst_peer_id, min(0.3, disconnect_end - time.monotonic())
            ):
                break
            time.sleep(0.05)
        if time.monotonic() < deadline:
            _single_shot_rpc(
                dst_rpc,
                "add_node",
                [src_peer_id, src_peer_addr],
                min(0.5, deadline - time.monotonic()),
            )
    except requests.RequestException:
        pass


def connect_and_sync_indexer_pair(
    source_node: CkbNode,
    target_node: CkbNode,
    timeout: float = 25.0,
) -> Tuple[int, str]:
    """Connect `target_node` to `source_node` and wait until chain & both indexers match."""
    src_rpc = source_node.getClient()
    dst_rpc = target_node.getClient()
    tip_header = src_rpc.get_tip_header()
    target_height = int(tip_header["number"], 16)
    target_hash = tip_header["hash"].lower()

    src_peer_id = source_node.get_peer_id()
    dst_peer_id = target_node.get_peer_id()
    src_peer_addr = source_node.get_peer_address()
    dst_rpc.add_node(src_peer_id, src_peer_addr)

    now = time.monotonic()
    deadline = now + timeout
    stall_state: Dict[str, Any] = {
        "last_tip": None,
        "last_progress": now,
        "kicks": 0,
    }

    def _synced() -> bool:
        cur = time.monotonic()
        remaining = deadline - cur
        if remaining <= 0:
            return False
        req_timeout = min(0.5, remaining)
        try:
            dst_header = _single_shot_rpc(dst_rpc, "get_tip_header", [], req_timeout)
            pool_info = _single_shot_rpc(dst_rpc, "tx_pool_info", [], req_timeout)
            dst_tip = (
                (int(dst_header["number"], 16), dst_header["hash"].lower())
                if isinstance(dst_header, dict)
                else None
            )
            if dst_tip != stall_state["last_tip"]:
                stall_state["last_tip"] = dst_tip
                stall_state["last_progress"] = cur

            header_ok = dst_tip == (target_height, target_hash)
            pool_ok = (
                isinstance(pool_info, dict)
                and int(pool_info["tip_number"], 16) == target_height
                and pool_info["tip_hash"].lower() == target_hash
            )
            if (
                not header_ok
                and stall_state["kicks"] < 2
                and cur - stall_state["last_progress"] >= 4.0
            ):
                stall_state["kicks"] += 1
                stall_state["last_progress"] = cur
                _kick_stalled_sync(
                    src_rpc,
                    dst_rpc,
                    (src_peer_id, dst_peer_id, src_peer_addr),
                    deadline,
                )
                return False

            ibd_ok = True
            if header_ok and pool_ok and target_height > 0:
                sync_state = _single_shot_rpc(dst_rpc, "sync_state", [], req_timeout)
                ibd_ok = isinstance(sync_state, dict) and not sync_state.get(
                    "ibd", True
                )
            # Ensure /ckb/relay3 (0x65) is open on both sides so subsequent mined blocks
            # relay immediately instead of waiting for periodic GetHeaders polling.
            return (
                header_ok
                and pool_ok
                and ibd_ok
                and _has_relay3_peer(src_rpc, dst_peer_id, req_timeout)
                and _has_relay3_peer(dst_rpc, src_peer_id, req_timeout)
                and time.monotonic() <= deadline
            )
        except requests.RequestException:
            return False

    wait_until(
        _synced,
        timeout=timeout,
        interval=0.05,
        desc=f"peer chain sync to #{target_height}",
    )
    wait_for_indexer_tip(src_rpc, target_height, target_hash, timeout=timeout)
    wait_for_indexer_tip(dst_rpc, target_height, target_hash, timeout=timeout)
    return target_height, target_hash


def create_indexer_golden_pair(
    stack: ExitStack,
    request: Any = None,
    premine_blocks: int = DEFAULT_PREMINE_BLOCKS,
) -> IndexerGoldenPair:
    """Launch synced RocksDB Indexer + SQLite RichIndexer pair with Golden Cell Matrix."""
    indexer_node = stack.enter_context(
        indexer_light_node(
            spec=IndexerNodeSpec(
                backend="indexer",
                name="idx_golden_rocksdb",
                premine_blocks=premine_blocks,
            ),
            keep_logs_on_error=True,
            request=request,
        )
    )
    rich_node = stack.enter_context(
        indexer_light_node(
            spec=IndexerNodeSpec(
                backend="rich_indexer",
                name="idx_golden_rich",
                premine_blocks=0,
            ),
            keep_logs_on_error=True,
            request=request,
        )
    )
    indexer_rpc = indexer_node.getClient()
    rich_rpc = rich_node.getClient()
    # Seed the golden cell matrix before syncing rich_node so initial sync fetches
    # blocks 0..tip in one pass without racing /ckb/relay3 setup mid-seed.
    matrix = seed_golden_cell_matrix(indexer_rpc)
    tip_number, tip_hash = connect_and_sync_indexer_pair(indexer_node, rich_node)
    oracle = scan_chain_oracle(indexer_rpc, max_height=tip_number)
    return IndexerGoldenPair(
        indexer_node=indexer_node,
        rich_node=rich_node,
        indexer_rpc=indexer_rpc,
        rich_rpc=rich_rpc,
        matrix=matrix,
        oracle=oracle,
        tip_number=tip_number,
        tip_hash=tip_hash,
    )


@pytest.fixture(scope="module", name="indexer_golden_pair")
def fixture_indexer_golden_pair(
    request: pytest.FixtureRequest,
) -> Iterator[IndexerGoldenPair]:
    """Module-scoped RocksDB + RichIndexer synced golden pair seeded with cell matrix."""
    with ExitStack() as stack:
        yield create_indexer_golden_pair(stack, request=request)


@pytest.fixture(name="indexer_custom_node_factory")
def fixture_indexer_custom_node_factory(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[..., CkbNode]]:
    """Isolated light-node factory supporting all Domain 3 backends & configs."""
    valid_field_names = {f.name for f in dataclass_fields(IndexerNodeSpec)}
    with ExitStack() as stack:

        def _make_node(
            spec: Optional[IndexerNodeSpec] = None, **kwargs: Any
        ) -> CkbNode:
            unknown = set(kwargs) - valid_field_names
            if unknown:
                raise TypeError(f"Unknown IndexerNodeSpec fields: {sorted(unknown)}")
            effective = (
                replace(spec, **kwargs)
                if spec is not None
                else IndexerNodeSpec(**kwargs)
            )
            return stack.enter_context(
                indexer_light_node(
                    spec=effective,
                    keep_logs_on_error=True,
                    request=request,
                )
            )

        yield _make_node


@pytest.fixture(scope="module", name="indexer_asserter_pair")
def fixture_indexer_asserter_pair(
    indexer_golden_pair: IndexerGoldenPair,
) -> Tuple[IndexerAsserter, IndexerAsserter]:
    """Module-scoped `(RocksDB IndexerAsserter, RichIndexer IndexerAsserter)` pair."""
    return (
        IndexerAsserter(indexer_golden_pair.indexer_rpc, backend="indexer"),
        IndexerAsserter(indexer_golden_pair.rich_rpc, backend="rich_indexer"),
    )
