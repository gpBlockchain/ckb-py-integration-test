# pylint: disable=too-many-lines
"""Domain 1 (FG-CHAIN-05 / 1.B.5): RPC modules, Store caches, BlockAssembler,
PoW, Notify, and 3-chain Spec configuration matrix (exact 41 atomic IDs).

Covers the exact 41 atomic test points assigned to `FG-CHAIN-05` in
`docs/test-design/domains/chain.md` (§4.2 & §5.2):
- L1 Core (22):
  - `CBH-*` (5): `CBH-ST-09`, `CBH-CFG-01`, `CBH-CFG-03`, `CBH-CFG-10`, `CBH-CFG-11`
  - `CPD-*` (4): `CPD-ST-08`, `CPD-CFG-01`, `CPD-CFG-02`, `CPD-CFG-04`
  - `CES-*` (4): `CES-ST-06`, `CES-CFG-01`, `CES-CFG-02`, `CES-CFG-04`
  - `CMM-*` (9): `CMM-ST-12`, `CMM-CFG-01`..`CMM-CFG-07`, `CMM-CFG-10`
- L2 Full (19):
  - `CBH-*` (3): `CBH-CFG-07`, `CBH-CFG-08`, `CBH-CFG-09`
  - `CPD-*` (3): `CPD-CFG-05`, `CPD-CFG-07`, `CPD-CFG-08`
  - `CES-*` (10): `CES-OUT-09`..`CES-OUT-11`, `CES-OUT-25`, `CES-OUT-26`,
                  `CES-CFG-05`..`CES-CFG-09`
  - `CMM-*` (3): `CMM-CFG-08`, `CMM-CFG-09`, `CMM-CFG-12`

Organized into 6 orthogonal configuration clusters (`Cfg-1` .. `Cfg-6`) with
strict single-file isolation, dynamic free ports, zero bare `time.sleep()`
calls, zero hardcoded local paths, and guaranteed zero-leak process teardown.
"""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import stat
import struct
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import uuid

import pytest
import requests
from websocket import WebSocketException

from framework.chain_asserter import (
    ChainAsserter,
    assert_block_template_schema,
    assert_consensus_schema,
    assert_deployments_info_schema,
    assert_epoch_view_schema,
    assert_wire_h256,
    assert_wire_hex_uint,
    assert_wire_int,
    compact_to_difficulty,
)
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.chain_builder import (
    DaoGenesisContext,
    InputCell,
    OutputSpec,
    PureBlockBuildOptions,
    SHANNON_PER_CKB,
    SideChainBlockOptions,
    TxBuildParams,
    ZERO_H256,
    build_block_from_template_pure,
    build_dao_deposit_tx,
    build_side_chain_block,
    build_sized_tx,
    build_transfer_tx,
    build_uncle_from_block,
    build_versionbits_message,
    calc_tx_hash,
    discover_dao_context,
    make_output_cell_input,
    mine_block_pure,
    mine_empty_blocks,
    mine_tx_to_state,
    pack_epoch_number_with_fraction,
    proposal_short_id,
    serialized_size_without_uncle_proposals,
    unpack_cellbase_witness,
    unpack_epoch_number_with_fraction,
    wait_tx_pool_synced,
    wait_until,
    write_custom_chain_spec,
)
from framework.light_fixture import (
    ChildProcessExitedError,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    backup_node_logs,
    find_free_port,
    resolve_config_path,
)
from framework.rpc import RPCClient
from framework.subscription_client import TcpSubscriptionClient, WsSubscriptionClient
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.util import get_project_root

pytestmark = [pytest.mark.domain_chain]

_DEFAULT_RPC_MODULES: Tuple[str, ...] = (
    "Net",
    "Pool",
    "Miner",
    "Chain",
    "Stats",
    "Subscription",
    "Experiment",
    "Debug",
    "IntegrationTest",
)
_ALL_SUPPORT_PROTOCOLS: Tuple[str, ...] = (
    "Ping",
    "Discovery",
    "Identify",
    "Feeler",
    "DisconnectMessage",
    "Sync",
    "Relay",
    "Time",
    "LightClient",
    "Filter",
    "HolePunching",
)
_SECP256K1_CODE_HASH = (
    "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
)
_UNKNOWN_H256 = "0x" + "5a" * 32
_EXPECTED_HARDFORK_RFCS: Tuple[str, ...] = (
    "0028",
    "0029",
    "0030",
    "0031",
    "0032",
    "0036",
    "0038",
    "0048",
    "0049",
)
_DEV_RFC0043_LIGHT_CLIENT: Dict[str, Any] = {
    "bit": 1,
    "start": "0x0",
    "timeout": "0x0",
    "min_activation_epoch": "0x0",
    "period": "0xa",
    "threshold": {"numer": "0x3", "denom": "0x4"},
}


# ---------------------------------------------------------------------------
# 1. Generic Managed Node, Restart & Subprocess Harness (zero bare sleeps)
# ---------------------------------------------------------------------------


def _allocate_unique_ports(count: int) -> List[int]:
    ports: List[int] = []
    while len(ports) < count:
        candidate = find_free_port("127.0.0.1")
        if candidate not in ports:
            ports.append(candidate)
    return ports


def _read_text_safe(path: Path, tail_chars: int = 0) -> str:
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="ignore")
    if 0 < tail_chars < len(text):
        return text[-tail_chars:]
    return text


def _can_connect_tcp(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _assert_stays_true(
    predicate: Callable[[], bool],
    duration: float = 0.8,
    interval: float = 0.05,
    desc: str = "invariant",
) -> None:
    """Assert `predicate()` remains True over `duration` without bare `time.sleep`."""
    deadline = time.monotonic() + duration
    waiter = threading.Event()
    while True:
        assert predicate(), f"Condition violated during window: {desc}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        waiter.wait(min(interval, remaining))


def _write_executable_script(script_path: Path, content: str) -> Path:
    script_path.write_text(content, encoding="utf-8")
    current_mode = script_path.stat().st_mode
    script_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def _strip_toml_section(toml_path: Path, section_name: str) -> None:
    lines = toml_path.read_text(encoding="utf-8").splitlines(keepends=True)
    header = f"[{section_name}]"
    out: List[str] = []
    skipping = False
    removed = False
    for line in lines:
        stripped = line.strip()
        if stripped == header:
            skipping = True
            removed = True
            continue
        if skipping and stripped.startswith("[") and not stripped.startswith("#"):
            skipping = False
        if not skipping:
            out.append(line)
    assert removed, f"Section [{section_name}] not found in {toml_path}"
    toml_path.write_text("".join(out), encoding="utf-8")


def _replace_in_file(path: Path, replacements: Sequence[Tuple[str, str]]) -> None:
    content = path.read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in content, f"Pattern {old!r} not found in {path}"
        content = content.replace(old, new, 1)
    path.write_text(content, encoding="utf-8")


def _upsert_toml_kv(toml_path: Path, section: str, key: str, raw_val: str) -> None:
    """Update or insert `key = raw_val` inside `[section]` of a TOML file."""
    lines = toml_path.read_text(encoding="utf-8").splitlines()
    target_hdr = f"[{section}]"
    out: List[str] = []
    in_sec = False
    updated = False
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and not stripped.startswith("#"):
            if in_sec and not updated:
                out.append(f"{key} = {raw_val}")
                updated = True
            in_sec = stripped == target_hdr
            out.append(line)
            continue
        if in_sec and key_re.match(line):
            out.append(f"{key} = {raw_val}")
            updated = True
            continue
        out.append(line)

    if in_sec and not updated:
        out.append(f"{key} = {raw_val}")
        updated = True
    if not updated:
        out.extend(["", target_hdr, f"{key} = {raw_val}"])
    toml_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _set_system_cell_type_id(spec_path: Path, cell_name: str, enabled: bool) -> None:
    """Toggle `create_type_id` for a specific bundled `[[genesis.system_cells]]` entry."""
    lines = spec_path.read_text(encoding="utf-8").splitlines()
    val_str = "true" if enabled else "false"
    found = False
    for idx, line in enumerate(lines):
        if f"specs/cells/{cell_name}" in line:
            for j in range(idx + 1, min(idx + 5, len(lines))):
                if lines[j].strip().startswith("create_type_id"):
                    lines[j] = f"create_type_id = {val_str}"
                    found = True
                    break
            break
    assert found, f"Could not locate create_type_id for {cell_name} in {spec_path}"
    spec_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@dataclass(frozen=True)
class ManagedNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Configuration options for spawning an isolated restartable CKB node."""

    name: str
    premine_blocks: int = 0
    ckb_overrides: Dict[str, Any] = field(default_factory=dict)
    spec_overrides: Optional[Dict[str, Any]] = None
    enable_ws: bool = False
    enable_tcp: bool = False
    remove_block_assembler: bool = False
    block_assembler_extra: Tuple[Tuple[str, str], ...] = ()
    extra_toml_append: str = ""
    dev_toml_replacements: Tuple[Tuple[str, str], ...] = ()
    disable_multisig_type_id: bool = False
    cli_extra_args: Tuple[str, ...] = ()
    readiness_method: str = "get_tip_block_number"
    ready_timeout: float = 25.0


class ManagedChainNode:  # pylint: disable=too-many-instance-attributes
    """Isolated single CKB node supporting in-place config mutation and restarts."""

    def __init__(self, spec: ManagedNodeSpec) -> None:
        self.spec = spec
        self.node: Optional[CkbNode] = None
        self.ws_port: Optional[int] = None
        self.tcp_port: Optional[int] = None
        self._proc: Optional[subprocess.Popen] = None
        self._log_handle: Any = None
        self._spec_tmp_dir: Optional[Path] = None

    @property
    def client(self) -> RPCClient:
        assert self.node is not None
        return self.node.getClient()

    @property
    def ckb_dir(self) -> Path:
        assert self.node is not None
        return Path(self.node.ckb_dir)

    @property
    def ckb_toml_path(self) -> Path:
        assert self.node is not None
        return Path(self.node.ckb_toml_path)

    @property
    def log_path(self) -> Path:
        return self.ckb_dir / "node.log"

    def _build_config_path(self) -> CkbNodeConfigPath:
        base = resolve_config_path(CkbNodeConfigPath.CURRENT_TEST)
        if not self.spec.spec_overrides:
            return base
        root = Path(get_project_root())
        rel_dir = Path("tmp") / "light_dev_specs" / f"cfg5_{uuid.uuid4().hex[:10]}"
        self._spec_tmp_dir = root / rel_dir
        dest = self._spec_tmp_dir / "dev.toml"
        write_custom_chain_spec(
            root / base.ckb_spec_path, self.spec.spec_overrides, dest
        )
        return CkbNodeConfigPath(
            base.ckb_config_path,
            base.ckb_miner_config_path,
            str(rel_dir / "dev.toml"),
            base.ckb_bin_path,
        )

    def prepare(self) -> None:
        port_count = 2 + int(self.spec.enable_ws) + int(self.spec.enable_tcp)
        ports = _allocate_unique_ports(port_count)
        rpc_port, p2p_port = ports[0], ports[1]
        idx = 2
        overrides = dict(self.spec.ckb_overrides)
        if self.spec.enable_ws:
            self.ws_port = ports[idx]
            idx += 1
            overrides["ckb_ws_listen_address"] = f"127.0.0.1:{self.ws_port}"
        if self.spec.enable_tcp:
            self.tcp_port = ports[idx]
            overrides["ckb_tcp_listen_address"] = f"127.0.0.1:{self.tcp_port}"

        unique_dir = f"light_dev/{self.spec.name}_{rpc_port}_{uuid.uuid4().hex[:8]}"
        self.node = CkbNode.init_dev_by_port(
            self._build_config_path(), unique_dir, rpc_port, p2p_port
        )
        os.makedirs(self.node.ckb_dir, exist_ok=False)
        self.node.prepare(other_ckb_config=overrides)

        if self.spec.remove_block_assembler:
            _strip_toml_section(self.ckb_toml_path, "block_assembler")
        for key, raw_val in self.spec.block_assembler_extra:
            _upsert_toml_kv(self.ckb_toml_path, "block_assembler", key, raw_val)
        if self.spec.extra_toml_append:
            with open(self.ckb_toml_path, "a", encoding="utf-8") as handle:
                handle.write("\n" + self.spec.extra_toml_append + "\n")
        spec_file = self.ckb_dir / "dev.toml"
        if self.spec.disable_multisig_type_id:
            _set_system_cell_type_id(
                spec_file, "secp256k1_blake160_multisig_all", False
            )
        if self.spec.dev_toml_replacements:
            _replace_in_file(spec_file, self.spec.dev_toml_replacements)

    def _rpc_probe_ok(self, method: str, require_true: bool = False) -> bool:
        try:
            resp = self.client.call_full(method, [], timeout=1.0)
        except (requests.RequestException, ValueError):
            return False
        if "result" not in resp:
            return False
        return resp["result"] is True if require_true else True

    def start_process(
        self,
        readiness_method: Optional[str] = None,
        extra_args: Optional[Sequence[str]] = None,
        check_pool: bool = True,
    ) -> None:
        assert self.node is not None
        cmd = ["./ckb", "run", "--skip-spec-check"]
        args = (
            list(extra_args)
            if extra_args is not None
            else list(self.spec.cli_extra_args)
        )
        cmd.extend(args)
        # pylint: disable=consider-using-with
        self._log_handle = open(self.log_path, "ab")
        self._proc = subprocess.Popen(
            cmd,
            cwd=self.node.ckb_dir,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
        )
        self.node.ckb_pid = self._proc.pid
        method = readiness_method or self.spec.readiness_method

        def _ready() -> bool:
            assert self._proc is not None
            if self._proc.poll() is not None:
                raise ChildProcessExitedError(
                    self._proc.returncode, _read_text_safe(self.log_path, 2500)
                )
            primary_ok = self._rpc_probe_ok(
                method, require_true=(method == "tx_pool_ready")
            )
            pool_ok = not check_pool or self._rpc_probe_ok(
                "tx_pool_ready", require_true=True
            )
            ws_ok = self.ws_port is None or _can_connect_tcp("127.0.0.1", self.ws_port)
            tcp_ok = self.tcp_port is None or _can_connect_tcp(
                "127.0.0.1", self.tcp_port
            )
            return primary_ok and pool_ok and ws_ok and tcp_ok

        wait_until(
            _ready,
            timeout=self.spec.ready_timeout,
            interval=0.05,
            desc=f"managed node {self.spec.name!r} ready ({method})",
        )

    def stop_process(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=5)
            self._proc = None
        if self.node is not None:
            self.node.ckb_pid = -1
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            finally:
                self._log_handle = None

    def open_ws(self, timeout: float = 10.0) -> WsSubscriptionClient:
        assert self.ws_port is not None

        def _connect() -> Optional[WsSubscriptionClient]:
            try:
                return WsSubscriptionClient("127.0.0.1", self.ws_port, timeout=timeout)
            except (OSError, WebSocketException):
                return None

        return wait_until(
            _connect,
            timeout=timeout,
            interval=0.05,
            desc=f"WS connect 127.0.0.1:{self.ws_port}",
        )

    def open_tcp(self, timeout: float = 10.0) -> TcpSubscriptionClient:
        assert self.tcp_port is not None

        def _connect() -> Optional[TcpSubscriptionClient]:
            try:
                return TcpSubscriptionClient(
                    "127.0.0.1", self.tcp_port, timeout=timeout
                )
            except OSError:
                return None

        return wait_until(
            _connect,
            timeout=timeout,
            interval=0.05,
            desc=f"TCP connect 127.0.0.1:{self.tcp_port}",
        )

    def cleanup(self, save_logs: bool = False) -> None:
        self.stop_process()
        if save_logs and self.node is not None and os.path.isdir(self.node.ckb_dir):
            backup_node_logs(self.node, self.spec.name)
        if self.node is not None and os.path.exists(self.node.ckb_dir):
            shutil.rmtree(self.node.ckb_dir, ignore_errors=True)
        if self._spec_tmp_dir is not None and self._spec_tmp_dir.exists():
            shutil.rmtree(self._spec_tmp_dir, ignore_errors=True)


@contextmanager
def managed_chain_node(spec: ManagedNodeSpec) -> Iterator[ManagedChainNode]:
    """Context manager launching a `ManagedChainNode` with bind-race retry & cleanup."""
    handle = ManagedChainNode(spec)
    modules = spec.ckb_overrides.get("ckb_rpc_modules", list(_DEFAULT_RPC_MODULES))
    check_pool = "Pool" in modules and spec.readiness_method != "tx_pool_ready"
    failed = False
    try:
        for attempt in range(1, 4):
            try:
                handle.prepare()
                handle.start_process(check_pool=check_pool)
                break
            except ChildProcessExitedError:
                if attempt >= 3:
                    raise
                handle.cleanup(save_logs=False)
                handle = ManagedChainNode(spec)
        if spec.premine_blocks > 0:
            mine_empty_blocks(handle.client, spec.premine_blocks)
        yield handle
    except BaseException:
        failed = True
        raise
    finally:
        handle.cleanup(save_logs=failed)


def _run_ckb_expect_startup_failure(
    spec: ManagedNodeSpec, timeout: float = 15.0
) -> Tuple[int, str]:
    """Prepare a CKB node dir and assert `ckb run --skip-spec-check` exits non-zero."""
    handle = ManagedChainNode(spec)
    try:
        handle.prepare()
        assert handle.node is not None
        cmd = ["./ckb", "run", "--skip-spec-check", *spec.cli_extra_args]
        proc = subprocess.run(
            cmd,
            cwd=handle.node.ckb_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert proc.returncode != 0, (
            f"Expected CKB startup failure for {spec.name!r}, "
            f"but exited 0.\noutput:\n{combined[-1500:]}"
        )
        return proc.returncode, combined
    finally:
        handle.cleanup(save_logs=False)


# ---------------------------------------------------------------------------
# 2. HTTP Notify Recorder Server (for CMM-CFG-05)
# ---------------------------------------------------------------------------


class _NotifyRecorderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.records.put(  # type: ignore[attr-defined]
            {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        self.send_response(http.client.OK)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # pylint: disable=redefined-builtin
        del format, args


class _NotifyRecorderServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _NotifyRecorderHandler)
        self.records: "queue.Queue[Dict[str, Any]]" = queue.Queue()


@contextmanager
def _http_notify_recorder() -> Iterator[_NotifyRecorderServer]:
    server = _NotifyRecorderServer()
    thread = threading.Thread(
        target=server.serve_forever, name="cfg5-notify-recorder", daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 3. Shared Chain Seeding & Cross-Transport Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeededChainData:  # pylint: disable=too-many-instance-attributes
    """Reusable committed transactions, fork block, and DAO deposit on a node."""

    dao_ctx: DaoGenesisContext
    wallet_cells: Tuple[InputCell, ...]
    transfer_tx_hash: str
    transfer_block_hash: str
    transfer_block_number: int
    dao_deposit_tx_hash: str
    dao_deposit_block_hash: str
    dao_deposit_block_number: int
    fork_block_hash: str
    finalized_block_hash: str
    tx_proof: Dict[str, Any]
    tx_w_proof: Dict[str, Any]


def _wait_block_filter_tip(client: RPCClient, timeout: float = 15.0) -> None:
    wait_until(
        lambda: client.get_block_filter(client.get_tip_header()["hash"]) is not None,
        timeout=timeout,
        interval=0.05,
        desc="block filter tip catchup",
    )


def _seed_split_wallet_tx(
    client: RPCClient, dao_ctx: DaoGenesisContext
) -> Tuple[str, Dict[str, Any], Tuple[InputCell, ...]]:
    lock = dao_ctx.dev_ctx.account1_cell.lock
    chunk = 1_000_000 * SHANNON_PER_CKB
    fee = 10_000
    change = dao_ctx.dev_ctx.account1_cell.capacity - 6 * chunk - fee
    outputs = [OutputSpec(chunk, lock) for _ in range(6)] + [OutputSpec(change, lock)]
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dao_ctx.dev_ctx.account1_cell],
            fee=fee,
            outputs=outputs,
            cell_deps=[dao_ctx.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(split_tx, "passthrough")
    assert tx_hash == calc_tx_hash(split_tx)
    tx_resp = mine_tx_to_state(client, tx_hash, "committed")
    cells = tuple(make_output_cell_input(split_tx, idx) for idx in range(6))
    return tx_hash, tx_resp, cells


def _seed_rich_chain(client: RPCClient) -> SeededChainData:
    """Seed transfer tx, DAO deposit tx, finalized block, proofs, and a side-chain block."""
    dao_ctx = discover_dao_context(client)
    tx_hash, tx_resp, cells = _seed_split_wallet_tx(client, dao_ctx)

    dao_tx = build_dao_deposit_tx(
        dao_ctx=dao_ctx,
        source_cell=cells[0],
        deposit_capacity=500_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    dao_hash = client.send_transaction(dao_tx, "passthrough")
    dao_resp = mine_tx_to_state(client, dao_hash, "committed")

    tip_num = client.get_tip_block_number()
    if tip_num < 14:
        mine_empty_blocks(client, 14 - tip_num)

    parent_hash = client.get_block_hash(hex(client.get_tip_block_number() - 1))
    side_blk = build_side_chain_block(
        client, parent_hash, SideChainBlockOptions(nonce="0xdeadbeef")
    )
    fork_hash = client.submit_block("0x1", side_blk)
    assert fork_hash is not None and client.get_fork_block(fork_hash, "0x2") is not None

    _wait_block_filter_tip(client)
    t_blk_hash = tx_resp["tx_status"]["block_hash"]
    fin_hash = client.get_block_hash("0x1")
    assert client.get_block_economic_state(fin_hash) is not None
    return SeededChainData(
        dao_ctx=dao_ctx,
        wallet_cells=cells[1:],
        transfer_tx_hash=tx_hash,
        transfer_block_hash=t_blk_hash,
        transfer_block_number=int(tx_resp["tx_status"]["block_number"], 16),
        dao_deposit_tx_hash=dao_hash,
        dao_deposit_block_hash=dao_resp["tx_status"]["block_hash"],
        dao_deposit_block_number=int(dao_resp["tx_status"]["block_number"], 16),
        fork_block_hash=fork_hash,
        finalized_block_hash=fin_hash,
        tx_proof=client.get_transaction_proof([tx_hash], t_blk_hash),
        tx_w_proof=client.get_transaction_and_witness_proof([tx_hash], t_blk_hash),
    )


def _normalize_rpc_envelope(resp: Dict[str, Any]) -> Dict[str, Any]:
    """Strip transport-assigned `id` while preserving exact `jsonrpc`/`result`/`error`."""
    out = {k: v for k, v in resp.items() if k != "id"}
    return out


def _assert_three_transport_equal(
    clients: Tuple[RPCClient, WsSubscriptionClient, TcpSubscriptionClient],
    method: str,
    params: Any,
    label: str = "",
) -> Dict[str, Any]:
    """Call `(method, params)` across HTTP, WS, and TCP and assert exact equality."""
    http_c, ws_c, tcp_c = clients
    http_resp = http_c.call_full(method, params)
    ws_resp = ws_c.call_full(method, params)
    tcp_resp = tcp_c.call_full(method, params)
    h_norm = _normalize_rpc_envelope(http_resp)
    w_norm = _normalize_rpc_envelope(ws_resp)
    t_norm = _normalize_rpc_envelope(tcp_resp)
    tag = label or method
    assert h_norm == w_norm, f"{tag} HTTP vs WS mismatch:\nHTTP={h_norm}\nWS={w_norm}"
    assert h_norm == t_norm, f"{tag} HTTP vs TCP mismatch:\nHTTP={h_norm}\nTCP={t_norm}"
    return http_resp


def _send_http_batch(
    client: RPCClient, items: Sequence[Tuple[str, List[Any]]]
) -> Tuple[int, Any]:
    payload = [
        {"id": idx + 1, "jsonrpc": "2.0", "method": m, "params": p}
        for idx, (m, p) in enumerate(items)
    ]
    resp = client.call_raw(payload, timeout=15)
    return resp.status_code, resp.json()


def _assert_batch_limit_boundary(
    client: RPCClient,
    calls_at_limit: Sequence[Tuple[str, List[Any]]],
    limit: int,
) -> None:
    assert len(calls_at_limit) == limit
    status_ok, body_ok = _send_http_batch(client, calls_at_limit)
    assert status_ok == 200 and isinstance(body_ok, list) and len(body_ok) == limit
    for entry in body_ok:
        assert "error" not in entry and "result" in entry, f"Batch item failed: {entry}"

    over_calls = [*calls_at_limit, calls_at_limit[0]]
    status_err, body_err = _send_http_batch(client, over_calls)
    assert status_err == 200
    assert_jsonrpc_error(
        body_err,
        -32602,
        msg_contains=f"batch size is too large, expect it less than: {limit}",
    )


def _assert_disabled_module_methods(
    client: RPCClient,
    cases: Sequence[Tuple[str, Any, Any]],
    expected_msg_tokens: Sequence[str],
) -> None:
    """Assert every `(method, valid_params, bad_params)` returns `-4` pre-serde."""
    for method, valid_p, bad_p in cases:
        for variant, params in (("valid", valid_p), ("malformed", bad_p)):
            resp = client.call_full(method, params)
            err = assert_jsonrpc_error(resp, -4)
            msg = str(err.get("message", ""))
            for token in expected_msg_tokens:
                assert (
                    token in msg
                ), f"{method} ({variant}) expected {token!r} in -4 error: {err!r}"


def _strip_block_hashes(block_view: Dict[str, Any]) -> Dict[str, Any]:
    clean = deepcopy(block_view)
    clean["header"].pop("hash", None)
    for tx_obj in clean["transactions"]:
        tx_obj.pop("hash", None)
    for uncle in clean["uncles"]:
        uncle["header"].pop("hash", None)
    return clean


def _build_template_from_tip(client: RPCClient) -> Dict[str, Any]:
    """Build a valid BlockTemplate payload from current tip even without Miner."""
    tip_num = client.get_tip_block_number()
    tip_blk = client.get_block_by_number(hex(tip_num), "0x2", False)
    tip_hdr = tip_blk["header"]
    cur_ep = client.get_current_epoch()
    ep_num = int(cur_ep["number"], 16)
    ep_start = int(cur_ep["start_number"], 16)
    ep_len = int(cur_ep["length"], 16)
    next_num = tip_num + 1
    next_ep_idx = next_num - ep_start
    if next_ep_idx >= ep_len:
        ep_num += 1
        next_ep_idx = 0
    next_epoch = hex(pack_epoch_number_with_fraction(ep_num, next_ep_idx, ep_len))

    cb_tx = deepcopy(tip_blk["transactions"][0])
    cb_tx.pop("hash", None)
    cb_tx["inputs"][0]["since"] = hex(next_num)
    if tip_num == 0:
        cb_tx["outputs"] = []
        cb_tx["outputs_data"] = []
    tpl: Dict[str, Any] = {
        "version": tip_hdr["version"],
        "compact_target": tip_hdr["compact_target"],
        "current_time": hex(
            max(int(time.time() * 1000), int(tip_hdr["timestamp"], 16) + 1)
        ),
        "number": hex(next_num),
        "epoch": next_epoch,
        "parent_hash": tip_hdr["hash"],
        "cycles_limit": "0x2540be400",
        "bytes_limit": "0x91c08",
        "uncles_count_limit": "0x2",
        "uncles": [],
        "transactions": [],
        "proposals": [],
        "cellbase": {"hash": calc_tx_hash(cb_tx), "cycles": None, "data": cb_tx},
        "work_id": "0x1",
        "dao": ZERO_H256,
        "extension": tip_blk.get("extension"),
    }
    tpl["dao"] = client.calculate_dao_field(tpl)
    return tpl


# ---------------------------------------------------------------------------
# 4. Cluster 1 — Cfg-1 (L1 Core, 9 atomic IDs)
#    CBH-ST-09, CPD-ST-08, CES-ST-06, CMM-ST-12
#    CBH-CFG-03, CPD-CFG-04, CES-CFG-04, CMM-CFG-10, CBH-CFG-11
# ---------------------------------------------------------------------------


def _verify_cbh_9_parity(
    clients: Tuple[RPCClient, WsSubscriptionClient, TcpSubscriptionClient],
    seed: SeededChainData,
) -> None:
    t_hash = seed.transfer_block_hash
    t_num = hex(seed.transfer_block_number)
    cases: List[Tuple[str, Any, str]] = [
        ("get_block", [t_hash, "0x0"], "get_block:v0"),
        ("get_block", [t_hash, "0x2", True], "get_block:v2_cycles"),
        ("get_block", [_UNKNOWN_H256], "get_block:null"),
        ("get_block", ["bad-hash"], "get_block:err"),
        ("get_block_by_number", [t_num, "0x0"], "get_block_by_number:v0"),
        ("get_block_by_number", [t_num, "0x2", True], "get_block_by_number:v2_cycles"),
        ("get_block_by_number", ["0x99999"], "get_block_by_number:null"),
        ("get_block_by_number", ["bad-num"], "get_block_by_number:err"),
        ("get_header", [t_hash, "0x0"], "get_header:v0"),
        ("get_header", [t_hash, "0x1"], "get_header:v1"),
        ("get_header", [_UNKNOWN_H256], "get_header:null"),
        ("get_header_by_number", [t_num, "0x0"], "get_header_by_number:v0"),
        ("get_header_by_number", [t_num, "0x1"], "get_header_by_number:v1"),
        ("get_header_by_number", ["0x99999"], "get_header_by_number:null"),
        ("get_tip_header", ["0x0"], "get_tip_header:v0"),
        ("get_tip_header", ["0x1"], "get_tip_header:v1"),
        ("get_tip_block_number", [], "get_tip_block_number"),
        ("get_tip_block_number", ["extra"], "get_tip_block_number:err"),
        ("get_block_hash", [t_num], "get_block_hash:hit"),
        ("get_block_hash", ["0x99999"], "get_block_hash:null"),
        ("get_fork_block", [seed.fork_block_hash, "0x0"], "get_fork_block:v0"),
        ("get_fork_block", [seed.fork_block_hash, "0x2"], "get_fork_block:v2"),
        ("get_fork_block", [t_hash, "0x2"], "get_fork_block:main_null"),
        ("get_block_filter", [t_hash], "get_block_filter:hit"),
        ("get_block_filter", [seed.fork_block_hash], "get_block_filter:fork_null"),
    ]
    for method, params, label in cases:
        _assert_three_transport_equal(clients, method, params, label=label)


def _verify_cpd_7_parity(
    clients: Tuple[RPCClient, WsSubscriptionClient, TcpSubscriptionClient],
    seed: SeededChainData,
) -> None:
    live_op = {"tx_hash": seed.transfer_tx_hash, "index": "0x1"}
    dao_op = {"tx_hash": seed.dao_deposit_tx_hash, "index": "0x0"}
    tip_hash = clients[0].get_tip_header()["hash"]
    cases: List[Tuple[str, Any, str]] = [
        ("get_live_cell", [live_op, True], "get_live_cell:with_data"),
        ("get_live_cell", [live_op, False], "get_live_cell:no_data"),
        (
            "get_live_cell",
            [{"tx_hash": _UNKNOWN_H256, "index": "0x0"}, True],
            "live:unk",
        ),
        ("get_live_cell", ["bad"], "get_live_cell:err"),
        (
            "get_transaction_proof",
            [[seed.transfer_tx_hash], seed.transfer_block_hash],
            "get_tx_proof:ok",
        ),
        ("get_transaction_proof", [[], None], "get_tx_proof:err"),
        ("verify_transaction_proof", [seed.tx_proof], "verify_tx_proof:ok"),
        ("verify_transaction_proof", ["bad"], "verify_tx_proof:err"),
        (
            "get_transaction_and_witness_proof",
            [[seed.transfer_tx_hash], seed.transfer_block_hash],
            "get_tx_w_proof:ok",
        ),
        ("get_transaction_and_witness_proof", [[], None], "get_tx_w_proof:err"),
        (
            "verify_transaction_and_witness_proof",
            [seed.tx_w_proof],
            "verify_tx_w_proof:ok",
        ),
        ("verify_transaction_and_witness_proof", ["bad"], "verify_tx_w_proof:err"),
        ("get_block_economic_state", [seed.finalized_block_hash], "econ:ok"),
        ("get_block_economic_state", [tip_hash], "econ:unfinalized_null"),
        ("get_block_economic_state", ["bad"], "econ:err"),
        ("calculate_dao_maximum_withdraw", [dao_op, tip_hash], "dao_withdraw:ok"),
        ("calculate_dao_maximum_withdraw", [dao_op, "bad"], "dao_withdraw:err"),
    ]
    for method, params, label in cases:
        _assert_three_transport_equal(clients, method, params, label=label)


def _verify_ces_6_parity(
    clients: Tuple[RPCClient, WsSubscriptionClient, TcpSubscriptionClient],
    seed: SeededChainData,
) -> None:
    cases: List[Tuple[str, Any, str]] = [
        ("get_current_epoch", [], "get_current_epoch:ok"),
        ("get_current_epoch", [1], "get_current_epoch:err"),
        ("get_epoch_by_number", ["0x0"], "get_epoch_by_number:ok"),
        ("get_epoch_by_number", ["0x999"], "get_epoch_by_number:null"),
        ("get_epoch_by_number", ["bad"], "get_epoch_by_number:err"),
        ("get_consensus", [], "get_consensus:ok"),
        ("get_consensus", [1], "get_consensus:err"),
        ("get_block_median_time", [seed.transfer_block_hash], "median_time:ok"),
        ("get_block_median_time", [_UNKNOWN_H256], "median_time:null"),
        ("get_block_median_time", ["bad"], "median_time:err"),
        ("get_blockchain_info", [], "get_blockchain_info:ok"),
        ("get_blockchain_info", [1], "get_blockchain_info:err"),
        ("get_deployments_info", [], "get_deployments_info:ok"),
        ("get_deployments_info", [1], "get_deployments_info:err"),
    ]
    for method, params, label in cases:
        _assert_three_transport_equal(clients, method, params, label=label)


def _verify_cmm_8_mutations_parity(
    clients: Tuple[RPCClient, WsSubscriptionClient, TcpSubscriptionClient],
) -> None:
    """Prove real mutating CMM calls succeed identically over HTTP, WS, and TCP."""
    http_c, ws_c, tcp_c = clients
    for tag, transport in (("http", http_c), ("ws", ws_c), ("tcp", tcp_c)):
        before = http_c.get_tip_block_number()
        gen_hash = assert_jsonrpc_result(transport.call_full("generate_block", []))
        assert_wire_h256(gen_hash, f"generate_block:{tag}")
        wait_until(
            lambda b=before: http_c.get_tip_block_number() == b + 1,
            timeout=10.0,
            desc=f"generate_block via {tag}",
        )
        cur_tpl = assert_jsonrpc_result(transport.call_full("get_block_template", []))
        sub_blk = build_block_from_template_pure(cur_tpl)
        sub_hash = assert_jsonrpc_result(
            transport.call_full("submit_block", [cur_tpl["work_id"], sub_blk])
        )
        assert_wire_h256(sub_hash, f"submit_block:{tag}")
        wait_until(
            lambda h=sub_hash: http_c.get_tip_header()["hash"] == h,
            timeout=10.0,
            desc=f"submit_block via {tag}",
        )
        tpl_gen = assert_jsonrpc_result(transport.call_full("get_block_template", []))
        gwt_hash = assert_jsonrpc_result(
            transport.call_full("generate_block_with_template", [tpl_gen])
        )
        assert_wire_h256(gwt_hash, f"generate_block_with_template:{tag}")
        wait_until(
            lambda h=gwt_hash: http_c.get_tip_header()["hash"] == h,
            timeout=10.0,
            desc=f"generate_block_with_template via {tag}",
        )


def _verify_cmm_8_parity(
    clients: Tuple[RPCClient, WsSubscriptionClient, TcpSubscriptionClient],
    seed: SeededChainData,
) -> None:
    http_c = clients[0]
    tpl = http_c.get_block_template()
    bad_blk = build_block_from_template_pure(tpl, PureBlockBuildOptions(dao=ZERO_H256))
    bad_no_verify_blk = deepcopy(bad_blk)
    bad_no_verify_blk["header"]["number"] = "0x0"
    tip_hash = http_c.get_tip_header()["hash"]

    exact_cases: List[Tuple[str, Any, str]] = [
        ("get_block_template", [], "get_block_template:ok"),
        ("get_block_template", ["bad"], "get_block_template:err"),
        ("calculate_dao_field", [tpl], "calculate_dao_field:ok"),
        ("calculate_dao_field", ["bad"], "calculate_dao_field:err"),
        ("submit_block", [tpl["work_id"], bad_blk], "submit_block:invalid_dao_-3"),
        ("submit_block", ["bad"], "submit_block:err"),
        ("generate_block", ["bad", "extra"], "generate_block:err"),
        ("generate_epochs", ["0x0"], "generate_epochs:zero_ok"),
        ("generate_epochs", ["bad"], "generate_epochs:err"),
        ("generate_block_with_template", ["bad"], "gen_with_tpl:err"),
        ("truncate", [tip_hash], "truncate:tip_idempotent"),
        ("truncate", ["bad"], "truncate:err"),
        (
            "process_block_without_verify",
            [bad_no_verify_blk, False],
            "process_no_verify:null",
        ),
        ("process_block_without_verify", ["bad", False], "process_no_verify:err"),
    ]
    for method, params, label in exact_cases:
        _assert_three_transport_equal(clients, method, params, label=label)

    _verify_cmm_8_mutations_parity(clients)
    assert seed.transfer_tx_hash


# TEST-MAP: CBH-ST-09
# TEST-MAP: CPD-ST-08
# TEST-MAP: CES-ST-06
# TEST-MAP: CMM-ST-12
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CBH-ST-09", "CPD-ST-08", "CES-ST-06", "CMM-ST-12")
def test_cfg1_cross_transport_parity_all_30_rpcs() -> None:
    """Cfg-1a: HTTP vs WebSocket vs TCP exact JSON parity across all 30 Domain 1 RPCs."""
    spec = ManagedNodeSpec(
        name="cfg1_parity",
        premine_blocks=4,
        enable_ws=True,
        enable_tcp=True,
    )
    with managed_chain_node(spec) as handle:
        seed = _seed_rich_chain(handle.client)
        with handle.open_ws() as ws_c, handle.open_tcp() as tcp_c:
            clients = (handle.client, ws_c, tcp_c)
            _verify_cbh_9_parity(clients, seed)
            _verify_cpd_7_parity(clients, seed)
            _verify_ces_6_parity(clients, seed)
            _verify_cmm_8_parity(clients, seed)


def _verify_cfg1_batch_7_6_4_and_body_cap(
    handle: ManagedChainNode, seed: SeededChainData
) -> None:
    t_hash = seed.transfer_block_hash
    live_op = {"tx_hash": seed.transfer_tx_hash, "index": "0x1"}
    dao_op = {"tx_hash": seed.dao_deposit_tx_hash, "index": "0x0"}
    tip_hash = handle.client.get_tip_header()["hash"]

    # Restart with rpc_batch_limit = 7 covering all 7 CPD RPCs (CPD-CFG-04)
    handle.stop_process()
    _upsert_toml_kv(handle.ckb_toml_path, "rpc", "rpc_batch_limit", "7")
    handle.start_process()
    cpd_7_calls = [
        ("get_live_cell", [live_op, True]),
        ("get_transaction_proof", [[seed.transfer_tx_hash], t_hash]),
        ("verify_transaction_proof", [seed.tx_proof]),
        ("get_transaction_and_witness_proof", [[seed.transfer_tx_hash], t_hash]),
        ("verify_transaction_and_witness_proof", [seed.tx_w_proof]),
        ("get_block_economic_state", [seed.finalized_block_hash]),
        ("calculate_dao_maximum_withdraw", [dao_op, tip_hash]),
    ]
    _assert_batch_limit_boundary(handle.client, cpd_7_calls, 7)

    # Restart with rpc_batch_limit = 6 covering all 6 CES RPCs (CES-CFG-04)
    handle.stop_process()
    _upsert_toml_kv(handle.ckb_toml_path, "rpc", "rpc_batch_limit", "6")
    handle.start_process()
    ces_6_calls = [
        ("get_current_epoch", []),
        ("get_epoch_by_number", ["0x0"]),
        ("get_consensus", []),
        ("get_block_median_time", [t_hash]),
        ("get_blockchain_info", []),
        ("get_deployments_info", []),
    ]
    _assert_batch_limit_boundary(handle.client, ces_6_calls, 6)

    # Restart with rpc_batch_limit = 4 + max_request_body_size = 1024
    # (CMM-CFG-10 & CBH-CFG-11 unbound Axum DefaultBodyLimit sentinel)
    handle.stop_process()
    _upsert_toml_kv(handle.ckb_toml_path, "rpc", "rpc_batch_limit", "4")
    _upsert_toml_kv(handle.ckb_toml_path, "rpc", "max_request_body_size", "1024")
    handle.start_process()
    tpl = handle.client.get_block_template()
    cmm_4_calls = [
        ("get_block_template", []),
        ("calculate_dao_field", [tpl]),
        ("generate_epochs", ["0x0"]),
        ("generate_block", []),
    ]
    _assert_batch_limit_boundary(handle.client, cmm_4_calls, 4)

    medium_payload = (
        '{"id":9,"jsonrpc":"2.0","method":"get_tip_block_number","params":[]}'
        + (" " * 4096)
    )
    med_resp = handle.client.call_raw(medium_payload, timeout=10)
    assert med_resp.status_code == 200, (
        f"Expected 200 for 4 KiB body when max_request_body_size=1024 "
        f"(Axum ignores config), got {med_resp.status_code}"
    )
    assert_wire_hex_uint(assert_jsonrpc_result(med_resp.json()), "tip_block_number")


# TEST-MAP: CBH-CFG-03
# TEST-MAP: CPD-CFG-04
# TEST-MAP: CES-CFG-04
# TEST-MAP: CMM-CFG-10
# TEST-MAP: CBH-CFG-11
@pytest.mark.l1_core
@pytest.mark.atomic_ids(
    "CBH-CFG-03", "CPD-CFG-04", "CES-CFG-04", "CMM-CFG-10", "CBH-CFG-11"
)
def test_cfg1_rpc_batch_limits_and_max_request_body_size() -> None:
    """Cfg-1b: `rpc_batch_limit` (9/7/6/4), WS/TCP & Axum 2 MiB `max_request_body_size`."""
    spec = ManagedNodeSpec(
        name="cfg1_batch_body",
        premine_blocks=4,
        enable_ws=True,
        enable_tcp=True,
        ckb_overrides={
            "ckb_rpc_batch_limit": 9,
            "ckb_rpc_max_request_body_size": 10_485_760,
        },
    )
    with managed_chain_node(spec) as handle:
        seed = _seed_rich_chain(handle.client)
        t_hash = seed.transfer_block_hash
        t_num = hex(seed.transfer_block_number)
        cbh_9_calls = [
            ("get_block", [t_hash]),
            ("get_block_by_number", [t_num]),
            ("get_header", [t_hash]),
            ("get_header_by_number", [t_num]),
            ("get_tip_header", []),
            ("get_tip_block_number", []),
            ("get_block_hash", [t_num]),
            ("get_fork_block", [seed.fork_block_hash]),
            ("get_block_filter", [t_hash]),
        ]
        _assert_batch_limit_boundary(handle.client, cbh_9_calls, 9)

        with handle.open_ws() as ws_c, handle.open_tcp() as tcp_c:
            _assert_three_transport_equal(
                (handle.client, ws_c, tcp_c), "get_header", [t_hash, "0x1"]
            )

        oversized_pad = " " * (2 * 1024 * 1024 + 4096)
        raw_over = (
            '{"id":1,"jsonrpc":"2.0","method":"get_tip_block_number","params":[]}'
            + oversized_pad
        )
        over_resp = handle.client.call_raw(raw_over, timeout=15)
        assert over_resp.status_code == 413, (
            f"Expected HTTP 413 for >2 MiB body despite max_request_body_size=10MiB, "
            f"got {over_resp.status_code}: {over_resp.text[:200]!r}"
        )
        _verify_cfg1_batch_7_6_4_and_body_cap(handle, seed)


# ---------------------------------------------------------------------------
# 5. Cluster 2 — Cfg-2 (L1 Core, 11 atomic IDs)
#    CBH-CFG-01, CPD-CFG-01, CES-CFG-02, CPD-CFG-02, CES-CFG-01, CMM-CFG-01,
#    CMM-CFG-06, CMM-CFG-02, CMM-CFG-03, CMM-CFG-07, CBH-CFG-10
# ---------------------------------------------------------------------------


def _build_chain_19_disabled_cases(
    seed: SeededChainData,
) -> List[Tuple[str, Any, Any]]:
    t_hash = seed.transfer_block_hash
    t_num = hex(seed.transfer_block_number)
    live_op = {"tx_hash": seed.transfer_tx_hash, "index": "0x1"}
    return [
        # CBH 9 Chain RPCs
        ("get_block", [t_hash], ["bad"]),
        ("get_block_by_number", [t_num], ["bad"]),
        ("get_header", [t_hash], ["bad"]),
        ("get_header_by_number", [t_num], ["bad"]),
        ("get_tip_header", [], ["bad"]),
        ("get_tip_block_number", [], ["bad"]),
        ("get_block_hash", [t_num], ["bad"]),
        ("get_fork_block", [seed.fork_block_hash], ["bad"]),
        ("get_block_filter", [t_hash], ["bad"]),
        # CPD 6 Chain RPCs
        ("get_live_cell", [live_op, True], ["bad"]),
        ("get_transaction_proof", [[seed.transfer_tx_hash], t_hash], [[]]),
        ("verify_transaction_proof", [seed.tx_proof], ["bad"]),
        ("get_transaction_and_witness_proof", [[seed.transfer_tx_hash], t_hash], [[]]),
        ("verify_transaction_and_witness_proof", [seed.tx_w_proof], ["bad"]),
        ("get_block_economic_state", [seed.finalized_block_hash], ["bad"]),
        # CES 4 Chain RPCs
        ("get_current_epoch", [], [1]),
        ("get_epoch_by_number", ["0x0"], ["bad"]),
        ("get_consensus", [], [1]),
        ("get_block_median_time", [t_hash], ["bad"]),
    ]


def _set_rpc_modules(toml_path: Path, modules: Sequence[str]) -> None:
    _upsert_toml_kv(toml_path, "rpc", "modules", json.dumps(list(modules)))


def _verify_cfg2_disable_exp_stats_miner(
    handle: ManagedChainNode,
    chain_19: Sequence[Tuple[str, Any, Any]],
    dao_op: Dict[str, str],
    tip_hash: str,
) -> Dict[str, Any]:
    handle.stop_process()
    _set_rpc_modules(
        handle.ckb_toml_path,
        [m for m in _DEFAULT_RPC_MODULES if m not in ("Experiment", "Stats", "Miner")],
    )
    handle.start_process(readiness_method="get_tip_block_number")
    _assert_disabled_module_methods(
        handle.client,
        [("calculate_dao_maximum_withdraw", [dao_op, tip_hash], ["bad"])],
        ("RPCModuleIsDisabled", "Experiment"),
    )
    _assert_disabled_module_methods(
        handle.client,
        [
            ("get_blockchain_info", [], [1]),
            ("get_blockchain_info", [], {}),
            ("get_deployments_info", [], [1]),
            ("get_deployments_info", [], {}),
        ],
        ("RPCModuleIsDisabled", "Stats"),
    )
    _assert_disabled_module_methods(
        handle.client,
        [
            ("get_block_template", [], ["bad"]),
            ("submit_block", ["0x1", {}], ["bad"]),
        ],
        ("RPCModuleIsDisabled", "Miner", "block_assembler"),
    )
    for method, valid_p, _ in chain_19[9:]:
        assert_jsonrpc_result(handle.client.call_full(method, valid_p))
    assert_jsonrpc_result(handle.client.call_full("generate_epochs", ["0x0"]))
    assert_wire_h256(
        assert_jsonrpc_result(handle.client.call_full("generate_block", [])),
        "generate_block",
    )
    manual_tpl = _build_template_from_tip(handle.client)
    assert_wire_h256(
        assert_jsonrpc_result(
            handle.client.call_full("calculate_dao_field", [manual_tpl])
        ),
        "calculate_dao_field",
    )
    return manual_tpl


# TEST-MAP: CBH-CFG-01
# TEST-MAP: CPD-CFG-01
# TEST-MAP: CES-CFG-02
# TEST-MAP: CPD-CFG-02
# TEST-MAP: CES-CFG-01
# TEST-MAP: CMM-CFG-01
# TEST-MAP: CMM-CFG-06
# TEST-MAP: CMM-IN-23
@pytest.mark.l1_core
@pytest.mark.atomic_ids(
    "CBH-CFG-01",
    "CPD-CFG-01",
    "CES-CFG-02",
    "CPD-CFG-02",
    "CES-CFG-01",
    "CMM-CFG-01",
    "CMM-CFG-06",
    "CMM-IN-23",
)
def test_cfg2_rpc_module_disable_matrix() -> None:
    """Cfg-2a: Independent RPC module disable (`-4` pre-serde) across all 5 modules."""
    spec = ManagedNodeSpec(name="cfg2_modules", premine_blocks=4)
    with managed_chain_node(spec) as handle:
        seed = _seed_rich_chain(handle.client)
        tip_hash = handle.client.get_tip_header()["hash"]
        dao_op = {"tx_hash": seed.dao_deposit_tx_hash, "index": "0x0"}
        chain_19 = _build_chain_19_disabled_cases(seed)
        assert len(chain_19) == 19

        # Phase A: Remove "Chain" (keep Stats, Experiment, Miner, IntegrationTest)
        handle.stop_process()
        _set_rpc_modules(
            handle.ckb_toml_path,
            [m for m in _DEFAULT_RPC_MODULES if m != "Chain"],
        )
        handle.start_process(readiness_method="get_blockchain_info")
        _assert_disabled_module_methods(
            handle.client, chain_19, ("RPCModuleIsDisabled", "Chain")
        )
        assert_jsonrpc_result(handle.client.call_full("get_blockchain_info", []))
        assert_jsonrpc_result(handle.client.call_full("get_deployments_info", []))
        assert_wire_hex_uint(
            assert_jsonrpc_result(
                handle.client.call_full(
                    "calculate_dao_maximum_withdraw", [dao_op, tip_hash]
                )
            ),
            "calculate_dao_maximum_withdraw",
        )

        # Phase B: Restore "Chain", disable "Experiment", "Stats", and "Miner"
        manual_tpl = _verify_cfg2_disable_exp_stats_miner(
            handle, chain_19, dao_op, tip_hash
        )

        # Phase C: Restore "Miner", remove "IntegrationTest" (CMM-CFG-06)
        handle.stop_process()
        _set_rpc_modules(
            handle.ckb_toml_path,
            [m for m in _DEFAULT_RPC_MODULES if m != "IntegrationTest"],
        )
        handle.start_process(readiness_method="get_tip_block_number")
        it_6 = [
            ("generate_block", [], ["bad"]),
            ("generate_epochs", ["0x1"], ["bad"]),
            ("generate_block_with_template", [manual_tpl], ["bad"]),
            ("calculate_dao_field", [manual_tpl], ["bad"]),
            ("truncate", [tip_hash], ["bad"]),
            ("process_block_without_verify", [{}, False], ["bad"]),
        ]
        _assert_disabled_module_methods(
            handle.client, it_6, ("RPCModuleIsDisabled", "IntegrationTest")
        )
        tpl_ok = assert_jsonrpc_result(
            handle.client.call_full("get_block_template", [])
        )
        assert_block_template_schema(tpl_ok)
        assert_wire_h256(
            assert_jsonrpc_result(
                handle.client.call_full(
                    "submit_block",
                    [tpl_ok["work_id"], build_block_from_template_pure(tpl_ok)],
                )
            ),
            "submit_block",
        )


def _verify_missing_block_assembler() -> None:
    spec_no_ba = ManagedNodeSpec(name="cfg2_no_ba", premine_blocks=3)
    with managed_chain_node(spec_no_ba) as handle:
        tpl_before = handle.client.get_block_template()
        tip_before = handle.client.get_tip_header()["hash"]
        handle.stop_process()
        _strip_toml_section(handle.ckb_toml_path, "block_assembler")
        handle.start_process()

        _assert_disabled_module_methods(
            handle.client,
            [
                ("get_block_template", [], ["bad"]),
                ("submit_block", [tpl_before["work_id"], {}], ["bad"]),
            ],
            ("RPCModuleIsDisabled", "Miner"),
        )
        assert_jsonrpc_error(
            handle.client.call_full("generate_block", []),
            -1,
            msg_contains="BlockAssembler disabled",
        )
        assert_jsonrpc_error(
            handle.client.call_full("generate_epochs", ["0x1"]),
            -1,
            msg_contains="BlockAssembler disabled",
        )
        assert_wire_hex_uint(
            assert_jsonrpc_result(handle.client.call_full("generate_epochs", ["0x0"])),
            "generate_epochs(0x0)",
        )
        assert (
            assert_jsonrpc_result(
                handle.client.call_full("calculate_dao_field", [tpl_before])
            )
            == tpl_before["dao"]
        )
        gwt_h = assert_jsonrpc_result(
            handle.client.call_full("generate_block_with_template", [tpl_before])
        )
        assert_wire_h256(gwt_h, "generate_block_with_template")
        wait_until(
            lambda: handle.client.get_tip_header()["hash"] == gwt_h,
            timeout=10.0,
            desc="tip updated by generate_block_with_template without block_assembler",
        )
        no_ver_blk = build_block_from_template_pure(
            _build_template_from_tip(handle.client)
        )
        nv_h = assert_jsonrpc_result(
            handle.client.call_full("process_block_without_verify", [no_ver_blk, False])
        )
        assert_wire_h256(nv_h, "process_block_without_verify")
        wait_until(
            lambda: handle.client.get_tip_header()["hash"] == nv_h,
            timeout=10.0,
            desc="tip updated by process_block_without_verify without block_assembler",
        )
        assert (
            assert_jsonrpc_result(handle.client.call_full("truncate", [tip_before]))
            is None
        )
        wait_until(
            lambda: handle.client.get_tip_header()["hash"] == tip_before,
            timeout=10.0,
            desc="truncate restored tip_before without block_assembler",
        )


def _verify_ba_advanced_guard() -> None:
    custom_code_hash = "0x" + "11" * 32
    custom_args_19b = "0x" + "ab" * 19
    spec_ba = ManagedNodeSpec(
        name="cfg2_ba_advanced",
        ckb_overrides={
            "ckb_block_assembler_code_hash": custom_code_hash,
            "ckb_block_assembler_args": custom_args_19b,
            "ckb_block_assembler_hash_type": "type",
        },
    )
    with managed_chain_node(spec_ba) as handle:
        assert_jsonrpc_error(
            handle.client.call_full("get_block_template", []),
            -4,
            msg_contains="RPCModuleIsDisabled",
        )
        assert_jsonrpc_error(
            handle.client.call_full("generate_block", []),
            -1,
            msg_contains="BlockAssembler disabled",
        )

        handle.stop_process()
        handle.start_process(extra_args=["--ba-advanced"])
        tpl = assert_jsonrpc_result(handle.client.call_full("get_block_template", []))
        assert_block_template_schema(tpl)
        cb_lock, _cb_msg = unpack_cellbase_witness(
            bytes.fromhex(tpl["cellbase"]["data"]["witnesses"][0][2:])
        )
        assert cb_lock == {
            "code_hash": custom_code_hash,
            "hash_type": "type",
            "args": custom_args_19b,
        }


# TEST-MAP: CMM-CFG-02
# TEST-MAP: CMM-CFG-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-CFG-02", "CMM-CFG-03")
def test_cfg2_missing_block_assembler_and_ba_advanced() -> None:
    """Cfg-2b: Missing `[block_assembler]` (`-4` vs `-1`) and `--ba-advanced` lock guard."""
    _verify_missing_block_assembler()
    _verify_ba_advanced_guard()


# TEST-MAP: CMM-CFG-07
# TEST-MAP: CBH-CFG-10
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-CFG-07", "CBH-CFG-10")
def test_cfg2_eaglesong_integration_test_panic_and_filter_backfill() -> None:
    """Cfg-2c: Eaglesong + IntegrationTest panic (`CMM-CFG-07`) & Filter toggle (`CBH-CFG-10`)."""
    exit_code, output = _run_ckb_expect_startup_failure(
        ManagedNodeSpec(
            name="cfg2_eaglesong_it_panic",
            spec_overrides={"pow.func": "Eaglesong"},
            ckb_overrides={"ckb_rpc_modules": list(_DEFAULT_RPC_MODULES)},
        )
    )
    assert exit_code != 0
    assert (
        "Only run integration test on Dummy PoW chain" in output
    ), f"Expected Dummy PoW panic message, got:\n{output[-1500:]}"

    # Part 2 (CBH-CFG-10): Remove "Filter" -> all null; restore "Filter" -> auto backfill 0..tip.
    no_filter_protocols = [p for p in _ALL_SUPPORT_PROTOCOLS if p != "Filter"]
    spec_filter = ManagedNodeSpec(
        name="cfg2_filter_toggle",
        premine_blocks=5,
        ckb_overrides={"ckb_network_support_protocols": no_filter_protocols},
    )
    with managed_chain_node(spec_filter) as handle:
        # With "Filter" removed, genesis and all blocks 1..5 return None.
        _assert_stays_true(
            lambda: all(
                handle.client.get_block_filter(handle.client.get_block_hash(hex(h)))
                is None
                for h in range(6)
            ),
            duration=0.6,
            desc="get_block_filter remains None when Filter protocol disabled",
        )

        # Restore "Filter" and restart same data dir: BlockFilterService backfills 0..5.
        handle.stop_process()
        _upsert_toml_kv(
            handle.ckb_toml_path,
            "network",
            "support_protocols",
            json.dumps(list(_ALL_SUPPORT_PROTOCOLS)),
        )
        handle.start_process()
        _wait_block_filter_tip(handle.client, timeout=15.0)
        asserter = ChainAsserter(handle.client)
        asserter.assert_inv_chain_04_filter_chain(range(6))


# ---------------------------------------------------------------------------
# 6. Cluster 3 — Cfg-3 (L1 Core, 2 atomic IDs)
#    CMM-CFG-04, CMM-CFG-05
# ---------------------------------------------------------------------------


def _unpack_tpl_cellbase(client: RPCClient) -> Tuple[Dict[str, str], bytes]:
    tpl = client.get_block_template()
    return unpack_cellbase_witness(
        bytes.fromhex(tpl["cellbase"]["data"]["witnesses"][0][2:])
    )


def _verify_block_assembler_witness_modes() -> None:
    custom_args = "0x" + "24" * 20
    hello_bytes = b"hello"
    custom_bytes = b"custom"
    expected_lock = {
        "code_hash": _SECP256K1_CODE_HASH,
        "hash_type": "type",
        "args": custom_args,
    }
    spec = ManagedNodeSpec(
        name="cfg3_ba_witness",
        ckb_overrides={
            "ckb_block_assembler_code_hash": _SECP256K1_CODE_HASH,
            "ckb_block_assembler_args": custom_args,
            "ckb_block_assembler_hash_type": "type",
            "ckb_block_assembler_message": "0x" + hello_bytes.hex(),
        },
        block_assembler_extra=(("use_binary_version_as_message_prefix", "true"),),
    )
    with managed_chain_node(spec) as handle:
        # (a) use_binary_version_as_message_prefix = true + custom message
        lock_a, msg_a = _unpack_tpl_cellbase(handle.client)
        assert lock_a == expected_lock
        assert len(msg_a) > 4 + len(hello_bytes)
        assert msg_a.endswith(b" " + hello_bytes), f"Unexpected prefixed msg: {msg_a!r}"
        prefix_text = msg_a[4 : -(len(hello_bytes) + 1)].decode("utf-8")
        assert (
            "ckb" in prefix_text.lower() or "0." in prefix_text
        ), f"Expected binary version prefix, got {prefix_text!r}"

        # (b) use_binary_version_as_message_prefix = false + custom message
        # CKB encodes `versionbits(4B) + b" " + prefix(empty) + b" " + custom_msg`.
        handle.stop_process()
        _upsert_toml_kv(
            handle.ckb_toml_path,
            "block_assembler",
            "use_binary_version_as_message_prefix",
            "false",
        )
        _upsert_toml_kv(
            handle.ckb_toml_path,
            "block_assembler",
            "message",
            f'"0x{custom_bytes.hex()}"',
        )
        handle.start_process()
        lock_b, msg_b = _unpack_tpl_cellbase(handle.client)
        assert lock_b == expected_lock and msg_b[4:] == b"  " + custom_bytes

        # (c) use_binary_version_as_message_prefix = false + empty message
        # CKB encodes `versionbits(4B) + b" "` when both prefix and message are empty.
        handle.stop_process()
        _upsert_toml_kv(handle.ckb_toml_path, "block_assembler", "message", '"0x"')
        handle.start_process()
        lock_c, msg_c = _unpack_tpl_cellbase(handle.client)
        assert lock_c == expected_lock and msg_c[4:] == b" "

        # Mine past finalization_delay_length (12 blocks) and verify reward lock.
        mine_empty_blocks(handle.client, 13)
        cb_outs = handle.client.get_block_by_number("0xc", "0x2", False)[
            "transactions"
        ][0]["outputs"]
        assert len(cb_outs) == 1 and cb_outs[0]["lock"] == expected_lock


def _drain_notify_queue(
    recorder: _NotifyRecorderServer, path_filter: str
) -> Optional[Dict[str, Any]]:
    while True:
        try:
            rec = recorder.records.get_nowait()
        except queue.Empty:
            return None
        if rec["path"] == path_filter:
            return rec


def _verify_notify_zero_interval(
    recorder: _NotifyRecorderServer, tmp_path: Path
) -> None:
    rec_port = recorder.server_address[1]
    script_out_zero = tmp_path / "ba_script_zero.log"
    script_zero = _write_executable_script(
        tmp_path / "ba_notify_zero.sh",
        f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{script_out_zero}"\n',
    )
    zero_path = "/zero-interval"
    spec_zero = ManagedNodeSpec(
        name="cfg3_notify_zero",
        premine_blocks=0,
        ckb_overrides={
            "ckb_block_assembler_notify": [f"http://127.0.0.1:{rec_port}{zero_path}"],
            "ckb_block_assembler_notify_timeout_millis": 2_000,
        },
        block_assembler_extra=(
            ("update_interval_millis", "0"),
            ("notify_scripts", json.dumps([str(script_zero)])),
        ),
    )
    with managed_chain_node(spec_zero) as handle:
        wait_until(
            lambda: "update_interval_millis set to zero interval"
            in _read_text_safe(handle.log_path),
            timeout=10.0,
            desc="CKB logged update_interval_millis=0 warning",
        )
        while _drain_notify_queue(recorder, zero_path) is not None:
            pass
        pre_script_lines = len(_read_lines(script_out_zero))

        dao_ctx = discover_dao_context(handle.client)
        tx_obj = build_transfer_tx(
            TxBuildParams(
                inputs=[dao_ctx.dev_ctx.account1_cell],
                fee=5_000,
                cell_deps=[dao_ctx.dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        tx_h = handle.client.send_transaction(tx_obj, "passthrough")
        wait_tx_pool_synced(handle.client)
        assert (
            proposal_short_id(tx_h) in handle.client.get_block_template()["proposals"]
        )
        _assert_stays_true(
            lambda: _drain_notify_queue(recorder, zero_path) is None
            and len(_read_lines(script_out_zero)) == pre_script_lines,
            duration=1.0,
            desc="update_interval_millis=0 suppresses periodic HTTP notify & notify_scripts",
        )


def _verify_notify_active_interval(
    recorder: _NotifyRecorderServer, tmp_path: Path
) -> None:
    rec_port = recorder.server_address[1]
    auth_token = "chain-v2-ba-secret-token"
    script_out_dir = tmp_path / "ba_script_pos_out"
    script_out_dir.mkdir(parents=True, exist_ok=True)
    script_pos = _write_executable_script(
        tmp_path / "ba_notify_pos.sh",
        (
            "#!/bin/sh\n"
            f'tmp_file="{script_out_dir}/.tmp_$$"\n'
            f'final_file="{script_out_dir}/tpl_$$.json"\n'
            'printf "%s" "$1" > "$tmp_file" && mv "$tmp_file" "$final_file"\n'
        ),
    )
    pos_path = "/active-interval"
    spec_pos = ManagedNodeSpec(
        name="cfg3_notify_active",
        premine_blocks=1,
        ckb_overrides={
            "ckb_block_assembler_notify": [f"http://127.0.0.1:{rec_port}{pos_path}"],
            "ckb_block_assembler_notify_timeout_millis": 2_000,
            "ckb_block_assembler_notify_auth_token": auth_token,
        },
        block_assembler_extra=(
            ("update_interval_millis", "200"),
            ("notify_scripts", json.dumps([str(script_pos)])),
        ),
    )
    with managed_chain_node(spec_pos) as handle:
        mine_empty_blocks(handle.client, 1)
        rec = wait_until(
            lambda: _drain_notify_queue(recorder, pos_path),
            timeout=10.0,
            interval=0.05,
            desc="HTTP block_assembler notify with Bearer auth",
        )
        assert rec["method"] == "POST"
        assert rec["headers"]["authorization"] == f"Bearer {auth_token}"
        assert rec["headers"]["content-type"] == "application/json"
        assert_block_template_schema(json.loads(rec["body"].decode("utf-8")))

        script_file = wait_until(
            lambda: next(iter(sorted(script_out_dir.glob("tpl_*.json"))), None),
            timeout=10.0,
            interval=0.05,
            desc="notify_scripts wrote atomic block template JSON file",
        )
        assert_block_template_schema(
            json.loads(script_file.read_text(encoding="utf-8"))
        )


def _verify_block_assembler_notify_modes(tmp_path: Path) -> None:
    for label, tok_toml in (("empty", '""'), ("padded", '" tok "')):
        exit_code, _out = _run_ckb_expect_startup_failure(
            ManagedNodeSpec(
                name=f"cfg3_bad_tok_{label}",
                block_assembler_extra=(("notify_auth_token", tok_toml),),
            )
        )
        assert (
            exit_code == 65
        ), f"Expected ExitCode::Config (65) for {label}, got {exit_code}"

    with _http_notify_recorder() as recorder:
        _verify_notify_zero_interval(recorder, tmp_path)
        _verify_notify_active_interval(recorder, tmp_path)


# TEST-MAP: CMM-CFG-04
# TEST-MAP: CMM-CFG-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-CFG-04", "CMM-CFG-05")
def test_cfg3_block_assembler_witness_and_notify_matrix(tmp_path: Path) -> None:
    """Cfg-3: `[block_assembler]` witness encoding & notify/scripts/auth token matrix."""
    _verify_block_assembler_witness_modes()
    _verify_block_assembler_notify_modes(tmp_path)


# ---------------------------------------------------------------------------
# 7. Cluster 4 — Cfg-4 (L2 Full, 5 atomic IDs)
#    CBH-CFG-07, CBH-CFG-08, CBH-CFG-09, CPD-CFG-05, CPD-CFG-07
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CacheProbeContext:  # pylint: disable=too-many-instance-attributes
    data_out_points: Tuple[Dict[str, str], ...]
    data_tx_hash: str
    data_block_hash: str
    rich_block_hash: str
    rich_block_number: int
    fork_block_hash: str
    dao_out_point: Dict[str, str]
    finalized_block_hash: str
    tip_hash: str


def _build_12_data_cells_tx(dao_ctx: DaoGenesisContext) -> Dict[str, Any]:
    lock = dao_ctx.dev_ctx.account1_cell.lock
    per_cap = 200 * SHANNON_PER_CKB
    fee = 10_000
    outputs: List[OutputSpec] = [
        OutputSpec(
            per_cap,
            lock,
            data="0x"
            + (f"cache-cell-{idx:02d}-".encode("utf-8") + bytes([idx + 1]) * 16).hex(),
        )
        for idx in range(12)
    ]
    change = dao_ctx.dev_ctx.account1_cell.capacity - 12 * per_cap - fee
    outputs.append(OutputSpec(change, lock))
    return build_transfer_tx(
        TxBuildParams(
            inputs=[dao_ctx.dev_ctx.account1_cell],
            fee=fee,
            outputs=outputs,
            cell_deps=[dao_ctx.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _seed_store_cache_dataset(client: RPCClient) -> _CacheProbeContext:
    """Seed 12 distinct data cells, DAO deposit, uncle+proposal+extension block & fork."""
    dao_ctx = discover_dao_context(client)
    data_tx = _build_12_data_cells_tx(dao_ctx)
    data_tx_h = client.send_transaction(data_tx, "passthrough")
    data_resp = mine_tx_to_state(client, data_tx_h, "committed")

    dao_tx = build_dao_deposit_tx(
        dao_ctx=dao_ctx,
        source_cell=make_output_cell_input(data_tx, 12),
        deposit_capacity=500_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    dao_tx_h = client.send_transaction(dao_tx, "passthrough")
    mine_tx_to_state(client, dao_tx_h, "committed")

    parent_h = client.get_block_hash(hex(client.get_tip_block_number() - 1))
    side_blk = build_side_chain_block(
        client,
        parent_h,
        SideChainBlockOptions(
            nonce="0xcafe01",
            extra_proposals=["0x" + "12" * 10],
        ),
    )
    fork_h = client.submit_block("0x1", side_blk)
    assert fork_h is not None
    fork_view = client.get_fork_block(fork_h, "0x2")
    assert fork_view is not None

    # Keep genuine light-client MMR `extension` from template while adding proposals + uncle.
    rich_h = mine_block_pure(
        client,
        PureBlockBuildOptions(
            extra_proposals=["0x" + "56" * 10, "0x" + "78" * 10],
            extra_uncles=[build_uncle_from_block(fork_view)],
        ),
    )
    rich_num = int(client.get_header(rich_h, "0x1")["number"], 16)

    target_tip = int(data_resp["tx_status"]["block_number"], 16) + 12
    if client.get_tip_block_number() < target_tip:
        mine_empty_blocks(client, target_tip - client.get_tip_block_number())

    return _CacheProbeContext(
        data_out_points=tuple(
            {"tx_hash": data_tx_h, "index": hex(i)} for i in range(12)
        ),
        data_tx_hash=data_tx_h,
        data_block_hash=data_resp["tx_status"]["block_hash"],
        rich_block_hash=rich_h,
        rich_block_number=rich_num,
        fork_block_hash=fork_h,
        dao_out_point={"tx_hash": dao_tx_h, "index": "0x0"},
        finalized_block_hash=data_resp["tx_status"]["block_hash"],
        tip_hash=client.get_tip_header()["hash"],
    )


def _capture_cache_baseline(
    client: RPCClient, ctx: _CacheProbeContext
) -> Dict[str, Any]:
    tx_proof = client.get_transaction_proof([ctx.data_tx_hash], ctx.data_block_hash)
    tx_w_proof = client.get_transaction_and_witness_proof(
        [ctx.data_tx_hash], ctx.data_block_hash
    )
    return {
        "hdr0_v1": client.get_header_by_number("0x0", "0x1"),
        "hdr1_v1": client.get_header_by_number("0x1", "0x1"),
        "hdr_rich_v0": client.get_header(ctx.rich_block_hash, "0x0"),
        "hdr_rich_v1": client.get_header(ctx.rich_block_hash, "0x1"),
        "blk_rich_v0": client.get_block(ctx.rich_block_hash, "0x0"),
        "blk_rich_v2": client.get_block(ctx.rich_block_hash, "0x2", True),
        "blk_rich_num_v0": client.get_block_by_number(
            hex(ctx.rich_block_number), "0x0"
        ),
        "blk_rich_num_v2": client.get_block_by_number(
            hex(ctx.rich_block_number), "0x2", True
        ),
        "fork_v0": client.get_fork_block(ctx.fork_block_hash, "0x0"),
        "fork_v2": client.get_fork_block(ctx.fork_block_hash, "0x2"),
        "live_cells": [
            client.call_full("get_live_cell", [op, True])["result"]
            for op in ctx.data_out_points
        ],
        "tx_proof": tx_proof,
        "verify_tx_proof": client.verify_transaction_proof(tx_proof),
        "tx_w_proof": tx_w_proof,
        "verify_tx_w_proof": client.verify_transaction_and_witness_proof(tx_w_proof),
        "econ_state": client.get_block_economic_state(ctx.finalized_block_hash),
        "dao_withdraw": client.calculate_dao_maximum_withdraw(
            ctx.dao_out_point, ctx.tip_hash
        ),
    }


def _set_all_store_caches(
    toml_path: Path, block_cache_size: int, cell_data_cache_size: int
) -> None:
    _upsert_toml_kv(toml_path, "store", "header_cache_size", str(block_cache_size))
    _upsert_toml_kv(
        toml_path, "store", "cell_data_cache_size", str(cell_data_cache_size)
    )
    _upsert_toml_kv(
        toml_path, "store", "block_proposals_cache_size", str(block_cache_size)
    )
    _upsert_toml_kv(
        toml_path, "store", "block_tx_hashes_cache_size", str(block_cache_size)
    )
    _upsert_toml_kv(
        toml_path, "store", "block_uncles_cache_size", str(block_cache_size)
    )
    _upsert_toml_kv(
        toml_path, "store", "block_extensions_cache_size", str(block_cache_size)
    )


# TEST-MAP: CBH-CFG-07
# TEST-MAP: CBH-CFG-08
# TEST-MAP: CBH-CFG-09
# TEST-MAP: CPD-CFG-05
# TEST-MAP: CPD-CFG-07
@pytest.mark.l2_full
@pytest.mark.atomic_ids(
    "CBH-CFG-07", "CBH-CFG-08", "CBH-CFG-09", "CPD-CFG-05", "CPD-CFG-07"
)
def test_cfg4_store_cache_zero_and_eviction_matrix() -> None:
    """Cfg-4: All 6 `[store]` LRU caches at 0 (bypass) & 1/2 (eviction) match baseline."""
    spec = ManagedNodeSpec(name="cfg4_store_caches", premine_blocks=4)
    with managed_chain_node(spec) as handle:
        ctx = _seed_store_cache_dataset(handle.client)
        baseline = _capture_cache_baseline(handle.client, ctx)
        assert len(baseline["blk_rich_v2"]["block"]["uncles"]) == 1
        assert len(baseline["blk_rich_v2"]["block"]["proposals"]) == 2
        assert_wire_h256(
            baseline["blk_rich_v2"]["block"]["extension"], "rich_block.extension"
        )
        assert baseline["econ_state"] is not None
        assert len(baseline["live_cells"]) == 12
        for cell_res in baseline["live_cells"]:
            assert cell_res["status"] == "live"
            assert cell_res["cell"]["data"]["content"] != "0x"

        # (1) Zero caches across all 6 StoreCache fields (bypass to RocksDB)
        handle.stop_process()
        _set_all_store_caches(
            handle.ckb_toml_path, block_cache_size=0, cell_data_cache_size=0
        )
        handle.start_process()
        zero_snap = _capture_cache_baseline(handle.client, ctx)
        assert zero_snap == baseline, "Zero-cache store outputs diverged from default"
        # Produce a new block & side-chain block under zero cache (CBH-CFG-09).
        mine_empty_blocks(handle.client, 1)
        new_parent = handle.client.get_block_hash(
            hex(handle.client.get_tip_block_number() - 1)
        )
        new_side = build_side_chain_block(
            handle.client, new_parent, SideChainBlockOptions(nonce="0x990")
        )
        assert handle.client.submit_block("0x1", new_side) is not None

        # (2) Minimal LRU caches (block caches = 1, cell_data_cache_size = 2)
        #     Sweep 12 distinct data cells twice to force repeated LRU evictions!
        handle.stop_process()
        _set_all_store_caches(
            handle.ckb_toml_path, block_cache_size=1, cell_data_cache_size=2
        )
        handle.start_process()
        for _sweep in range(2):
            evict_snap = _capture_cache_baseline(handle.client, ctx)
            assert evict_snap == baseline, "Minimal-LRU eviction outputs diverged"


# ---------------------------------------------------------------------------
# 8. Cluster 5 — Cfg-5 (L2 Full, 12 atomic IDs)
#    CES-OUT-09..11, CES-OUT-25, CES-OUT-26, CES-CFG-05..09, CPD-CFG-08, CMM-CFG-09
# ---------------------------------------------------------------------------


def _assemble_single_tx_block(
    client: RPCClient, tpl: Dict[str, Any], tx_obj: Dict[str, Any]
) -> Dict[str, Any]:
    mod_tpl = deepcopy(tpl)
    mod_tpl["transactions"] = [
        {
            "hash": calc_tx_hash(tx_obj),
            "required": False,
            "cycles": "0x0",
            "depends": None,
            "data": tx_obj,
        }
    ]
    mod_tpl["dao"] = client.calculate_dao_field(mod_tpl)
    return build_block_from_template_pure(
        mod_tpl,
        PureBlockBuildOptions(include_proposals=False, include_uncles=False),
    )


def _build_exact_size_block(
    client: RPCClient,
    source_cell: InputCell,
    dep_group: Dict[str, Any],
    target_bytes: int,
) -> Dict[str, Any]:
    """Build a valid block whose `serialized_size_without_uncle_proposals == target_bytes`."""
    tpl = client.get_block_template()
    base_params = TxBuildParams(
        inputs=[source_cell],
        fee=5_000,
        cell_deps=[dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    probe_tx = build_sized_tx(base_params, 1_000, pad_via="witnesses")
    probe_blk = _assemble_single_tx_block(client, tpl, probe_tx)
    needed_tx_bytes = 1_000 + (
        target_bytes - serialized_size_without_uncle_proposals(probe_blk)
    )
    exact_tx = build_sized_tx(base_params, needed_tx_bytes, pad_via="witnesses")
    blk = _assemble_single_tx_block(client, tpl, exact_tx)
    actual = serialized_size_without_uncle_proposals(blk)
    if actual != target_bytes:
        exact_tx = build_sized_tx(
            base_params, needed_tx_bytes + (target_bytes - actual), pad_via="witnesses"
        )
        blk = _assemble_single_tx_block(client, tpl, exact_tx)
    assert serialized_size_without_uncle_proposals(blk) == target_bytes
    return blk


def _verify_cfg5_consensus_and_proposals(client: RPCClient) -> Dict[str, Any]:
    consensus = assert_consensus_schema(client.get_consensus())
    assert_wire_h256(
        consensus["secp256k1_blake160_sighash_all_type_hash"],
        "secp256k1_blake160_sighash_all_type_hash",
    )
    assert "secp256k1_blake160_multisig_all_type_hash" in consensus
    assert consensus["secp256k1_blake160_multisig_all_type_hash"] is None

    assert int(consensus["max_block_bytes"], 16) == 10_000
    assert int(consensus["max_block_cycles"], 16) == 500_000_000
    assert int(consensus["max_block_proposals_limit"], 16) == 5
    assert unpack_epoch_number_with_fraction(
        int(consensus["cellbase_maturity"], 16)
    ) == (4, 0, 1)
    assert int(consensus["initial_primary_epoch_reward"], 16) == 200_000_000_000_000
    assert int(consensus["secondary_epoch_reward"], 16) == 60_000_000_000_000
    assert int(consensus["primary_epoch_reward_halving_interval"], 16) == 100
    assert consensus["orphan_rate_target"] == {"numer": "0x1", "denom": "0x14"}

    tpl = client.get_block_template()
    assert int(tpl["bytes_limit"], 16) == 10_000
    assert int(tpl["cycles_limit"], 16) == 500_000_000

    six_props = [f"0x{idx + 1:020x}" for idx in range(6)]
    blk_6p = build_block_from_template_pure(
        tpl, PureBlockBuildOptions(extra_proposals=six_props)
    )
    assert_jsonrpc_error(client.call_full("submit_block", [tpl["work_id"], blk_6p]), -3)
    blk_5p = build_block_from_template_pure(
        tpl, PureBlockBuildOptions(extra_proposals=six_props[:5])
    )
    h_5p = assert_jsonrpc_result(
        client.call_full("submit_block", [tpl["work_id"], blk_5p])
    )
    assert_wire_h256(h_5p, "submit_block(5_proposals)")
    wait_until(
        lambda: client.get_tip_header()["hash"] == h_5p,
        timeout=10.0,
        desc="5-proposal block tip",
    )
    return consensus


def _verify_cfg5_byte_boundary(
    client: RPCClient,
    dep: Dict[str, Any],
    cell_a: InputCell,
    cell_b: InputCell,
) -> None:
    for target_len, cell, expect_ok in (
        (10_001, cell_a, False),
        (10_000, cell_b, True),
    ):
        probe = _build_exact_size_block(client, cell, dep, target_len)
        pid = proposal_short_id(calc_tx_hash(probe["transactions"][1]))
        mine_block_pure(client, PureBlockBuildOptions(extra_proposals=[pid]))
        mine_empty_blocks(client, 1)
        blk = _build_exact_size_block(client, cell, dep, target_len)
        resp = client.call_full("submit_block", ["0x1", blk])
        if expect_ok:
            blk_h = assert_wire_h256(
                assert_jsonrpc_result(resp), "submit_block(10000B)"
            )
            wait_until(
                lambda h=blk_h: client.get_tip_header()["hash"] == h,
                timeout=10.0,
                desc="exact 10_000B block tip",
            )
        else:
            assert_jsonrpc_error(resp, -3, msg_contains="ExceededMaximumBlockBytes")


def _verify_cfg5_bytes_econ_and_epoch(
    client: RPCClient, consensus: Dict[str, Any]
) -> None:
    dao_ctx = discover_dao_context(client)
    lock = dao_ctx.dev_ctx.account1_cell.lock
    chunk = 1_000_000 * SHANNON_PER_CKB
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dao_ctx.dev_ctx.account1_cell],
            fee=7_777,
            outputs=[
                OutputSpec(chunk, lock),
                OutputSpec(chunk, lock),
                OutputSpec(
                    dao_ctx.dev_ctx.account1_cell.capacity - 2 * chunk - 7_777, lock
                ),
            ],
            cell_deps=[dao_ctx.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_resp = mine_tx_to_state(
        client, client.send_transaction(split_tx, "passthrough"), "committed"
    )
    split_blk_num = int(split_resp["tx_status"]["block_number"], 16)
    split_blk_hash = split_resp["tx_status"]["block_hash"]

    _verify_cfg5_byte_boundary(
        client,
        dao_ctx.dev_ctx.secp256k1_dep_group,
        make_output_cell_input(split_tx, 0),
        make_output_cell_input(split_tx, 1),
    )

    delay = int(consensus["tx_proposal_window"]["farthest"], 16) + 1
    assert delay == 11
    rem_pre = (split_blk_num + delay - 1) - client.get_tip_block_number()
    if rem_pre > 0:
        mine_empty_blocks(client, rem_pre)
    assert client.get_block_economic_state(split_blk_hash) is None
    mine_empty_blocks(client, 1)
    econ = ChainAsserter(client).assert_inv_chain_08_economic_state(split_blk_hash)
    assert econ is not None
    assert int(econ["issuance"]["primary"], 16) == 200_000_000_000_000 // 20
    assert int(econ["issuance"]["secondary"], 16) == 60_000_000_000_000 // 20

    cur_ep = client.get_current_epoch()
    ep_end = int(cur_ep["start_number"], 16) + int(cur_ep["length"], 16)
    if ep_end > client.get_tip_block_number():
        mine_empty_blocks(client, ep_end - client.get_tip_block_number())
    tip_at_ep = client.get_tip_block_number()
    client.generate_epochs("0x1")
    assert client.get_tip_block_number() == tip_at_ep + 20


# TEST-MAP: CES-OUT-09
# TEST-MAP: CES-CFG-05
# TEST-MAP: CPD-CFG-08
# TEST-MAP: CMM-CFG-09
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CES-OUT-09", "CES-CFG-05", "CPD-CFG-08", "CMM-CFG-09")
def test_cfg5_custom_dev_spec_consensus_economic_and_limits() -> None:
    """Cfg-5a: Custom dev spec (`create_type_id=false`, 8 `[params]`, economic & block limits)."""
    custom_params: Dict[str, Any] = {
        "params.max_block_bytes": 10_000,
        "params.max_block_cycles": 500_000_000,
        "params.max_block_proposals_limit": 5,
        "params.cellbase_maturity": 4,
        "params.initial_primary_epoch_reward": 200_000_000_000_000,
        "params.secondary_epoch_reward": 60_000_000_000_000,
        "params.primary_epoch_reward_halving_interval": 100,
        "params.orphan_rate_target": [1, 20],
        "params.genesis_epoch_length": 20,
        "params.epoch_duration_target": 160,
    }
    spec = ManagedNodeSpec(
        name="cfg5_custom_dev",
        premine_blocks=2,
        spec_overrides=custom_params,
        disable_multisig_type_id=True,
    )
    with managed_chain_node(spec) as handle:
        consensus = _verify_cfg5_consensus_and_proposals(handle.client)
        _verify_cfg5_bytes_econ_and_epoch(handle.client, consensus)

    for field_name, val in (
        ("tx_proposal_window", [2, 6]),
        ("proposer_reward_ratio", [3, 10]),
    ):
        exit_code, err_out = _run_ckb_expect_startup_failure(
            ManagedNodeSpec(
                name=f"cfg5_deny_{field_name}",
                spec_overrides={f"params.{field_name}": val},
            )
        )
        assert exit_code != 0 and f"unknown field `{field_name}`" in err_out


# TEST-MAP: CES-CFG-06
# TEST-MAP: CES-CFG-08
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CES-CFG-06", "CES-CFG-08")
def test_cfg5_epoch_difficulty_and_ibd_genesis_timestamp() -> None:
    """Cfg-5b: Epoch/DAA params (`div_ceil(81,8)==11`, permanent=true/false) & genesis IBD."""
    # (1) CES-CFG-06 permanent_difficulty_in_dummy = true + epoch_duration_target = 81
    #     + CES-CFG-08 genesis.timestamp = 0 -> IBD == True, median_time == "0x0"
    spec_perm = ManagedNodeSpec(
        name="cfg5_epoch_perm",
        spec_overrides={
            "genesis.timestamp": 0,
            "genesis.compact_target": 0x20020000,
            "params.genesis_epoch_length": 6,
            "params.epoch_duration_target": 81,
            "params.permanent_difficulty_in_dummy": True,
        },
    )
    with managed_chain_node(spec_perm) as handle:
        client = handle.client
        asserter = ChainAsserter(client)
        info0 = client.get_blockchain_info()
        assert info0["is_initial_block_download"] is True
        assert info0["median_time"] == "0x0"
        assert int(info0["epoch"], 16) == (6 << 40)
        assert int(info0["difficulty"], 16) == compact_to_difficulty(0x20020000)

        ep0 = assert_epoch_view_schema(client.get_current_epoch())
        assert (
            int(ep0["number"], 16),
            int(ep0["start_number"], 16),
            int(ep0["length"], 16),
            int(ep0["compact_target"], 16),
        ) == (0, 0, 6, 0x20020000)

        # Cross into Epoch 1: div_ceil(81, 8) == 11 (0xb), distinct from floor 10!
        mine_empty_blocks(client, 6)
        ep1 = assert_epoch_view_schema(client.get_current_epoch())
        assert int(ep1["number"], 16) == 1
        assert int(ep1["start_number"], 16) == 6
        assert (
            int(ep1["length"], 16) == 11
        ), f"Expected div_ceil(81, 8) == 11, got {ep1!r}"
        assert int(ep1["compact_target"], 16) == 0x20020000
        assert client.get_epoch_by_number("0x1") == ep1
        snap1 = asserter.capture()
        asserter.assert_inv_chain_10_epochs(snap1)
        asserter.assert_inv_chain_11_blockchain_info(snap1)

    # (2) CES-CFG-06 permanent_difficulty_in_dummy = false + CES-CFG-08 genesis.timestamp = now
    now_ms = int(time.time() * 1000)
    spec_dyn = ManagedNodeSpec(
        name="cfg5_epoch_dyn_ibd",
        spec_overrides={
            "genesis.timestamp": now_ms,
            "genesis.compact_target": 0x20020000,
            "params.genesis_epoch_length": 6,
            "params.epoch_duration_target": 81,
            "params.permanent_difficulty_in_dummy": False,
        },
    )
    with managed_chain_node(spec_dyn) as handle:
        client = handle.client
        asserter = ChainAsserter(client)
        # CES-CFG-08: genesis.timestamp = now_ms -> IBD immediately False at height 0!
        info_now = client.get_blockchain_info()
        assert info_now["is_initial_block_download"] is False
        assert int(info_now["median_time"], 16) == now_ms
        assert client.get_consensus()["permanent_difficulty_in_dummy"] is False

        # Mine 6 blocks with fast synthetic timestamps (2s apart -> 12s << 81s target)
        # so NC-Max DAA dynamically changes epoch length/difficulty on Epoch 1!
        for step in range(1, 7):
            mine_block_pure(
                client,
                PureBlockBuildOptions(timestamp_ms=now_ms + step * 2_000),
            )
        ep1_dyn = assert_epoch_view_schema(client.get_current_epoch())
        assert int(ep1_dyn["number"], 16) == 1
        assert int(ep1_dyn["start_number"], 16) == 6
        assert (
            int(ep1_dyn["compact_target"], 16) != 0x20020000
            or int(ep1_dyn["length"], 16) != 11
        ), f"Expected dynamic DAA adjustment with permanent=false, got {ep1_dyn!r}"
        snap_dyn = asserter.capture()
        asserter.assert_inv_chain_10_epochs(snap_dyn)
        asserter.assert_inv_chain_11_blockchain_info(snap_dyn)


def _assert_hardfork_features_map(
    consensus: Dict[str, Any], expected: Dict[str, str]
) -> None:
    features = consensus["hardfork_features"]
    assert [entry["rfc"] for entry in features] == list(_EXPECTED_HARDFORK_RFCS)
    actual_map = {entry["rfc"]: entry["epoch_number"] for entry in features}
    assert actual_map == expected, f"hardfork mismatch: {actual_map} != {expected}"


@dataclass(frozen=True)
class _Rfc0043Spec:
    """Parameter bundle for `_rfc0043_eval_state_oracle` (keeps <=5 args)."""

    period: int
    start: int
    timeout: int
    min_activation_epoch: int
    threshold: Tuple[int, int] = (3, 4)


def _rfc0043_eval_state_oracle(
    epoch: int,
    spec: _Rfc0043Spec,
    period_signals: Dict[int, Tuple[int, int]],
) -> str:
    """Independent RFC0043 5-state machine oracle (`spec/src/versionbits/mod.rs`)."""
    # Align to last period boundary <= epoch.
    target = epoch - ((epoch + 1) % spec.period)
    if target < 0:
        return "defined"
    state = "defined"
    boundary = spec.period - 1
    while boundary <= target:
        if state == "defined":
            if boundary >= spec.timeout:
                state = "failed"
            elif boundary >= spec.start:
                state = "started"
        elif state == "started":
            if boundary >= spec.timeout:
                state = "failed"
            else:
                signaled, total = period_signals.get(boundary, (0, spec.period))
                if signaled >= (total * spec.threshold[0]) // spec.threshold[1]:
                    state = "locked_in"
        elif state == "locked_in":
            if boundary >= spec.min_activation_epoch:
                state = "active"
        boundary += spec.period
    return state


def _verify_rfc0043_signal_and_oracle(client: RPCClient) -> None:
    """Verify CES-OUT-26: dev ActiveMode::Always invariance + RFC0043 5-state oracle."""
    # Signal bit carrier check: CellbaseWitness.message[0..4] LE u32,
    # valid iff (ver & 0xE0000000) == 0 and (ver & (1 << bit)) != 0.
    signal_cases = [
        (0x00000000, False),  # bit 1 clear
        (0x00000002, True),  # bit 1 set, top 3 bits 0 -> valid signal
        (0x20000002, False),  # top 3 bits non-zero -> ignored
    ]
    for ver_word, expect_sig in signal_cases:
        msg_bytes = struct.pack("<I", ver_word) + b"rfc0043"
        assert (
            (ver_word & 0xE0000000) == 0 and (ver_word & (1 << 1)) != 0
        ) is expect_sig
        blk_hash = mine_block_pure(
            client, PureBlockBuildOptions(cellbase_witness_message=msg_bytes)
        )
        blk = client.get_block(blk_hash, "0x2", False)
        _, onchain_msg = unpack_cellbase_witness(
            bytes.fromhex(blk["transactions"][0]["witnesses"][0][2:])
        )
        assert onchain_msg == msg_bytes
        assert struct.unpack_from("<I", onchain_msg, 0)[0] == ver_word
    # Cross a full 10-epoch period with mixed versionbits messages.
    for ep_step in range(10):
        vb_msg = build_versionbits_message(signal_bits=(1,) if ep_step % 2 == 0 else ())
        blk_hash = mine_block_pure(
            client, PureBlockBuildOptions(cellbase_witness_message=vb_msg)
        )
        blk = client.get_block(blk_hash, "0x2", False)
        _, onchain_msg = unpack_cellbase_witness(
            bytes.fromhex(blk["transactions"][0]["witnesses"][0][2:])
        )
        assert onchain_msg == vb_msg

    tip_hdr = client.get_tip_header("0x1")
    cur_ep = client.get_current_epoch()
    assert int(tip_hdr["number"], 16) >= 13
    dep_info = assert_deployments_info_schema(client.get_deployments_info())
    assert dep_info["hash"] == tip_hdr["hash"]
    assert dep_info["epoch"] == cur_ep["number"]
    lc_dep = dep_info["deployments"]["light_client"]
    assert lc_dep["state"] == "active" and lc_dep["since"] == "0x0"

    # Independent RFC0043 5-state machine contract assertions (defined->started->locked_in->active
    # and defined->started->failed on timeout).
    assert _rfc0043_eval_state_oracle(0, _Rfc0043Spec(10, 10, 50, 30), {}) == "defined"
    assert _rfc0043_eval_state_oracle(19, _Rfc0043Spec(10, 10, 50, 30), {}) == "started"
    assert (
        _rfc0043_eval_state_oracle(29, _Rfc0043Spec(10, 10, 50, 35), {29: (8, 10)})
        == "locked_in"
    )
    assert (
        _rfc0043_eval_state_oracle(39, _Rfc0043Spec(10, 10, 50, 35), {29: (8, 10)})
        == "active"
    )
    assert (
        _rfc0043_eval_state_oracle(
            59,
            _Rfc0043Spec(10, 10, 50, 35),
            {29: (6, 10), 39: (6, 10), 49: (6, 10)},
        )
        == "failed"
    )


# TEST-MAP: CES-OUT-10
# TEST-MAP: CES-OUT-11
# TEST-MAP: CES-OUT-25
# TEST-MAP: CES-OUT-26
# TEST-MAP: CES-CFG-07
@pytest.mark.l2_full
@pytest.mark.atomic_ids(
    "CES-OUT-10", "CES-OUT-11", "CES-OUT-25", "CES-OUT-26", "CES-CFG-07"
)
def test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline() -> None:
    """Cfg-5c: Three-chain hardfork/softfork/deployments matrix (`FIND-CH-14`) & RFC0043."""
    # (1) Dev default (ckb2023 = 0)
    with managed_chain_node(ManagedNodeSpec(name="cfg5_dev_default")) as handle:
        asserter = ChainAsserter(handle.client)
        snap = asserter.capture()
        asserter.assert_inv_chain_13_consensus_and_deployments(snap)
        _assert_hardfork_features_map(
            snap.consensus, {rfc: "0x0" for rfc in _EXPECTED_HARDFORK_RFCS}
        )
        lc_sf = snap.consensus["softforks"]["light_client"]
        assert lc_sf == {"status": "rfc0043", "rfc0043": _DEV_RFC0043_LIGHT_CLIENT}
        assert_wire_int(lc_sf["rfc0043"]["bit"], "softforks.light_client.bit", 1, 1)
        assert snap.deployments_info["deployments"] == {
            "light_client": {
                **_DEV_RFC0043_LIGHT_CLIENT,
                "state": "active",
                "since": "0x0",
            }
        }

    # (2) Dev custom ckb2023 = 5 + short epoch for RFC0043 baseline (CES-OUT-26)
    spec_dev_hf = ManagedNodeSpec(
        name="cfg5_dev_ckb2023_5",
        spec_overrides={
            "params.genesis_epoch_length": 1,
            "params.epoch_duration_target": 8,
            "params.hardfork.ckb2023": 5,
        },
    )
    with managed_chain_node(spec_dev_hf) as handle:
        asserter = ChainAsserter(handle.client)
        snap = asserter.capture()
        asserter.assert_inv_chain_13_consensus_and_deployments(snap)
        expected_dev5 = {
            rfc: ("0x5" if rfc in ("0048", "0049") else "0x0")
            for rfc in _EXPECTED_HARDFORK_RFCS
        }
        _assert_hardfork_features_map(snap.consensus, expected_dev5)
        _verify_rfc0043_signal_and_oracle(handle.client)

    # (3) ckb_testnet & (4) ckb mainnet — intentionally set ckb2023 = 5 to prove
    #     public chains silently ignore custom ckb2023 and return deployments == {}!
    public_chains = [
        (
            "ckb_testnet",
            {"0028": "0xc29", "0032": "0xc29", "0048": "0x25da", "0049": "0x25da"},
            "0x164f",
        ),
        (
            "ckb",
            {"0028": "0x1526", "0032": "0x1526", "0048": "0x3005", "0049": "0x3005"},
            "0x21cb",
        ),
    ]
    for chain_name, non_zero_hfs, buried_epoch in public_chains:
        spec_pub = ManagedNodeSpec(
            name=f"cfg5_{chain_name}",
            spec_overrides={
                "name": chain_name,
                "params.hardfork.ckb2023": 5,
            },
        )
        with managed_chain_node(spec_pub) as handle:
            asserter = ChainAsserter(handle.client)
            snap = asserter.capture()
            asserter.assert_inv_chain_13_consensus_and_deployments(snap)
            assert snap.consensus["id"] == chain_name
            expected_hf = {
                rfc: non_zero_hfs.get(rfc, "0x0") for rfc in _EXPECTED_HARDFORK_RFCS
            }
            _assert_hardfork_features_map(snap.consensus, expected_hf)
            assert snap.consensus["softforks"] == {
                "light_client": {
                    "status": "buried",
                    "active": True,
                    "epoch": buried_epoch,
                }
            }
            assert snap.deployments_info["deployments"] == {}


# TEST-MAP: CES-CFG-09
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CES-CFG-09")
@pytest.mark.parametrize(
    ("case_label", "spec_override", "expected_err"),
    [
        (
            "genesis_epoch_length_0",
            {"params.genesis_epoch_length": 0},
            "genesis_epoch_length",
        ),
        (
            "epoch_duration_target_0",
            {"params.epoch_duration_target": 0},
            "epoch_duration_target",
        ),
        (
            "orphan_rate_denom_0",
            {"params.orphan_rate_target": [1, 0]},
            "orphan_rate_target",
        ),
        (
            "unknown_param_key",
            {"params.nonexistent_param_cfg09": 1},
            "nonexistent_param_cfg09",
        ),
    ],
    ids=[
        "genesis_epoch_length_0",
        "epoch_duration_target_0",
        "orphan_rate_denom_0",
        "unknown_param_key",
    ],
)
def test_cfg5_invalid_spec_params_startup_rejected(
    case_label: str, spec_override: Dict[str, Any], expected_err: str
) -> None:
    """Cfg-5d: Invalid `chain.spec` `[params]` rejected immediately at startup."""
    exit_code, output = _run_ckb_expect_startup_failure(
        ManagedNodeSpec(
            name=f"cfg5_invalid_{case_label}",
            spec_overrides=spec_override,
        )
    )
    assert exit_code != 0
    assert (
        expected_err.lower() in output.lower()
    ), f"Expected {expected_err!r} in startup error output:\n{output[-1500:]}"


# ---------------------------------------------------------------------------
# 9. Cluster 6 — Cfg-6 (L2 Full, 2 atomic IDs)
#    CMM-CFG-08, CMM-CFG-12
# ---------------------------------------------------------------------------


def _read_lines(path: Path) -> List[str]:
    return [ln.strip() for ln in _read_text_safe(path).splitlines() if ln.strip()]


def _verify_eaglesong_pow_verifier() -> None:
    eaglesong_modules = [m for m in _DEFAULT_RPC_MODULES if m != "IntegrationTest"]
    spec_eagle = ManagedNodeSpec(
        name="cfg6_eaglesong_miner",
        spec_overrides={"pow.func": "Eaglesong"},
        ckb_overrides={"ckb_rpc_modules": eaglesong_modules},
    )
    with managed_chain_node(spec_eagle) as handle:
        tpl = assert_jsonrpc_result(handle.client.call_full("get_block_template", []))
        assert_block_template_schema(tpl)
        unsolved_blk = build_block_from_template_pure(
            tpl, PureBlockBuildOptions(nonce="0x0")
        )
        err_pow = assert_jsonrpc_error(
            handle.client.call_full("submit_block", [tpl["work_id"], unsolved_blk]),
            -3,
            msg_contains="InvalidNonce",
        )
        assert "Pow" in str(err_pow), f"Expected Pow error, got {err_pow!r}"
        zero_root_blk = build_block_from_template_pure(
            tpl, PureBlockBuildOptions(nonce="0x0", use_zero_roots=True)
        )
        assert_jsonrpc_error(
            handle.client.call_full("submit_block", [tpl["work_id"], zero_root_blk]),
            -3,
            msg_contains="InvalidNonce",
        )


def _verify_new_block_notify_matrix(tmp_path: Path) -> None:
    notify_out = tmp_path / "new_block_hashes.txt"
    notify_script = _write_executable_script(
        tmp_path / "record_new_block.sh",
        f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{notify_out}"\n',
    )
    spec_notify = ManagedNodeSpec(
        name="cfg6_new_block_notify",
        extra_toml_append=(
            "[notify]\n" f'new_block_notify_script = "{notify_script}"\n'
        ),
    )
    with managed_chain_node(spec_notify) as handle:
        client = handle.client
        expected_hashes: List[str] = []

        write_ops: List[Tuple[str, Callable[[], Optional[str]]]] = [
            ("submit_block", lambda: mine_block_pure(client)),
            ("generate_block", client.generate_block),
            (
                "generate_block_with_template",
                lambda: client.generate_block_with_template(
                    client.get_block_template()
                ),
            ),
            (
                "process_block_without_verify",
                lambda: client.process_block_without_verify(
                    build_block_from_template_pure(client.get_block_template()), False
                ),
            ),
        ]
        for label, action in write_ops:
            blk_hash = action()
            assert blk_hash is not None
            expected_hashes.append(blk_hash)
            wait_until(
                lambda h=blk_hash: h in _read_lines(notify_out),
                timeout=10.0,
                desc=f"notify triggered by {label}",
            )
        assert _read_lines(notify_out) == expected_hashes

        # Negative triggers: side-chain, duplicate block, and truncate MUST NOT trigger.
        parent_h = client.get_block_hash(hex(client.get_tip_block_number() - 1))
        side_blk = build_side_chain_block(
            client, parent_h, SideChainBlockOptions(nonce="0x99999")
        )
        side_h = client.submit_block("0x1", side_blk)
        assert side_h is not None and side_h != expected_hashes[-1]

        dup_blk = _strip_block_hashes(
            client.get_block(expected_hashes[-1], "0x2", False)
        )
        client.call_full("submit_block", ["0x1", dup_blk])

        assert client.truncate(expected_hashes[1]) is None
        wait_until(
            lambda: client.get_tip_header()["hash"] == expected_hashes[1],
            timeout=10.0,
            desc="truncate completed",
        )
        _assert_stays_true(
            lambda: _read_lines(notify_out) == expected_hashes,
            duration=0.8,
            desc="side-chain, duplicate block, and truncate do not trigger notify script",
        )


# TEST-MAP: CMM-CFG-08
# TEST-MAP: CMM-CFG-12
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CMM-CFG-08", "CMM-CFG-12")
def test_cfg6_eaglesong_pow_verifier_and_new_block_notify_script(
    tmp_path: Path,
) -> None:
    """Cfg-6: `Pow::Eaglesong` `PowVerifier` `-3` (`CMM-CFG-08`) & `[notify]` matrix."""
    _verify_eaglesong_pow_verifier()
    _verify_new_block_notify_matrix(tmp_path)
