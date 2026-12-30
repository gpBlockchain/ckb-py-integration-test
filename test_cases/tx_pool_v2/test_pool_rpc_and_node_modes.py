# pylint: disable=too-many-lines
"""Domain 2 (FG-POOL-06 / 2.B.6): RPC Modules, Multi-Transport, Well-Known & Node Modes.

Covers the exact 21 atomic test points assigned to `FG-POOL-06` in
`docs/test-design/domains/tx-pool.md`:
- `GT-*`  (5): `GT-ST-11`, `GT-CFG-01`, `GT-CFG-03` (L1); `GT-CFG-12`, `GT-CFG-13` (L2)
- `STX-*` (5): `STX-ST-13`, `STX-CFG-01`, `STX-CFG-03`, `STX-CFG-04`, `STX-CFG-05` (L1)
- `TPQ-*` (4): `TPQ-ST-06`, `TPQ-CFG-01`, `TPQ-CFG-03` (L1); `TPQ-CFG-08` (L2)
- `TPO-*` (7): `TPO-ST-10`, `TPO-CFG-01`, `TPO-CFG-02`, `TPO-CFG-03`,
               `TPO-CFG-05`, `TPO-CFG-06` (L1); `TPO-CFG-10` (L2)

Also includes a smoke verification for `Pow::Dummy` `IntegrationTest`
(`send_test_transaction`, `tx_pool_ready`) and `Experiment` RPCs
(`dry_run_transaction`, `estimate_fee_rate`).
Zero bare `time.sleep` calls; all synchronization uses `wait_until` or socket deadlines.
"""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import uuid

import pytest
import requests
from websocket import WebSocketTimeoutException, create_connection

from framework.config import ACCOUNT_PRIVATE_1, ALWAYS_SUCCESS_CONTRACT_PATH
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_rbf_replacement_tx,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    ckb_blake2b_hex,
    discover_dev_context,
    make_output_cell_input,
    mine_empty_blocks,
    mine_tx_to_state,
    proposal_short_id,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import (
    ChildProcessExitedError,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    backup_node_logs,
    find_free_port,
    resolve_config_path,
)
from framework.rpc import RPCClient, UNSET
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    TxPoolAsserter,
    assert_pool_snapshot_consistent,
    assert_pool_tx_detail_schema,
    assert_tx_pool_info_schema,
    assert_tx_verbosity_triplet,
    assert_wire_h256,
    assert_wire_hex_uint,
)

pytestmark = [pytest.mark.domain_tx_pool]

_BATCH_LIMIT = 5
_BATCH_LIMIT_MSG = f"batch size is too large, expect it less than: {_BATCH_LIMIT}"
_NORMAL_FEE = 5_000
_LOW_FEE = 10
_HIGH_FEE = 50_000
_FUND_UTXO_CAPACITY = 1_000 * SHANNON_PER_CKB
_UNKNOWN_H256 = "0x" + "5a" * 32
_ZERO_H256 = "0x" + "00" * 32
_CUSTOM_LOCK_EXACT_HASH = "0x" + "11" * 32
_CUSTOM_LOCK_EMPTY_HASH = "0x" + "22" * 32
_UNKNOWN_SCRIPT_HASH = "0x" + "99" * 32
_DEFAULT_RPC_MODULES = [
    "Net",
    "Pool",
    "Miner",
    "Chain",
    "Stats",
    "Subscription",
    "Experiment",
    "Debug",
    "IntegrationTest",
]
# Minimal ELF64 RISC-V header followed by illegal 16-bit compressed 0x0000 words
# used historically to represent a defected binary for `reject_ill_transactions`.
_DEFECTED_ELF_HEX = (
    "0x"
    + (
        b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8 + b"\x02\x00\xf3\x00" + b"\x00" * 44
    ).hex()
)


def _always_success_bytes_and_hash() -> Tuple[bytes, str]:
    """Load the bundled `always_success` RISC-V binary and its blake2b data hash."""
    raw = Path(ALWAYS_SUCCESS_CONTRACT_PATH).read_bytes()
    return raw, ckb_blake2b_hex(raw)


def _format_extra_well_known_toml(type_code_hash: str) -> str:
    """Render TOML entries for custom well-known lock and type scripts."""
    return (
        "\n"
        "[[rpc.extra_well_known_lock_scripts]]\n"
        f'code_hash = "{_CUSTOM_LOCK_EXACT_HASH}"\n'
        'hash_type = "type"\n'
        'args = "0x1234"\n'
        "\n"
        "[[rpc.extra_well_known_lock_scripts]]\n"
        f'code_hash = "{_CUSTOM_LOCK_EMPTY_HASH}"\n'
        'hash_type = "type"\n'
        'args = "0x"\n'
        "\n"
        "[[rpc.extra_well_known_type_scripts]]\n"
        f'code_hash = "{type_code_hash}"\n'
        'hash_type = "data1"\n'
        'args = "0xabcd"\n'
        "\n"
        "[[rpc.extra_well_known_type_scripts]]\n"
        f'code_hash = "{type_code_hash}"\n'
        'hash_type = "data1"\n'
        'args = "0x"\n'
    )


def _strip_block_assembler_section(toml_path: Path) -> None:
    """Remove the `[block_assembler]` table from a rendered `ckb.toml` file."""
    lines = toml_path.read_text(encoding="utf-8").splitlines(keepends=True)
    filtered: List[str] = []
    skipping = False
    removed = False
    for line in lines:
        stripped = line.strip()
        if stripped == "[block_assembler]":
            skipping = True
            removed = True
            continue
        if skipping and stripped.startswith("[") and not stripped.startswith("#"):
            skipping = False
        if not skipping:
            filtered.append(line)
    assert removed, f"[block_assembler] section not found in {toml_path}"
    toml_path.write_text("".join(filtered), encoding="utf-8")


def _apply_file_replacements(
    file_path: Path, replacements: Sequence[Tuple[str, str]]
) -> None:
    """Apply exact substring replacements to a config/spec file."""
    content = file_path.read_text(encoding="utf-8")
    for old_text, new_text in replacements:
        assert old_text in content, f"Expected {old_text!r} in {file_path}"
        content = content.replace(old_text, new_text, 1)
    file_path.write_text(content, encoding="utf-8")


def _read_log_tail(log_path: Path, max_chars: int = 3000) -> str:
    if not log_path.is_file():
        return "<node.log not created>"
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    return text[-max_chars:] if len(text) > max_chars else text


def _can_connect_tcp(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _allocate_unique_ports(count: int) -> List[int]:
    """Allocate `count` distinct free localhost TCP ports."""
    ports: List[int] = []
    while len(ports) < count:
        port = find_free_port("127.0.0.1")
        if port not in ports:
            ports.append(port)
    return ports


@dataclass(frozen=True)
class CustomNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Options for launching a custom-configured isolated dev CKB node."""

    name: str
    premine_blocks: int = 0
    ckb_overrides: Dict[str, Any] = field(default_factory=dict)
    enable_ws: bool = False
    enable_tcp: bool = False
    extra_toml_append: str = ""
    remove_block_assembler: bool = False
    dev_toml_replacements: Tuple[Tuple[str, str], ...] = ()
    readiness_method: str = "get_tip_block_number"
    ready_timeout: float = 20.0


@dataclass(frozen=True)
class RunningCustomNode:
    """Handle to a running custom CKB node and its transport endpoints."""

    node: CkbNode
    client: RPCClient
    log_path: Path
    ws_port: Optional[int] = None
    tcp_port: Optional[int] = None


def _rpc_probe_ok(client: RPCClient, method: str, require_true: bool = False) -> bool:
    """Return True if calling `method` returns a JSON-RPC result (and True if required)."""
    try:
        resp = client.call_full(method, [], timeout=1.0)
    except (requests.RequestException, ValueError):
        return False
    if "result" not in resp:
        return False
    return resp["result"] is True if require_true else True


def _wait_custom_node_ready(
    proc: subprocess.Popen,
    running: RunningCustomNode,
    spec: CustomNodeSpec,
) -> None:
    """Wait until RPC (and optional WS/TCP listeners & tx_pool) are ready."""
    modules = spec.ckb_overrides.get("ckb_rpc_modules", _DEFAULT_RPC_MODULES)
    check_pool = "Pool" in modules and spec.readiness_method != "tx_pool_ready"

    def _is_ready() -> bool:
        if proc.poll() is not None:
            raise ChildProcessExitedError(
                proc.returncode, _read_log_tail(running.log_path)
            )
        primary_ok = _rpc_probe_ok(
            running.client,
            spec.readiness_method,
            require_true=spec.readiness_method == "tx_pool_ready",
        )
        pool_ok = not check_pool or _rpc_probe_ok(
            running.client, "tx_pool_ready", require_true=True
        )
        ws_ok = running.ws_port is None or _can_connect_tcp(
            "127.0.0.1", running.ws_port
        )
        tcp_ok = running.tcp_port is None or _can_connect_tcp(
            "127.0.0.1", running.tcp_port
        )
        return primary_ok and pool_ok and ws_ok and tcp_ok

    wait_until(
        _is_ready,
        timeout=spec.ready_timeout,
        interval=0.05,
        desc=f"custom node {spec.name!r} ready ({spec.readiness_method})",
    )


def _prepare_custom_node(
    spec: CustomNodeSpec,
) -> Tuple[CkbNode, Optional[int], Optional[int]]:
    """Create isolated node directory, render configs, and apply custom mutations."""
    port_count = 2 + int(spec.enable_ws) + int(spec.enable_tcp)
    ports = _allocate_unique_ports(port_count)
    rpc_port, p2p_port = ports[0], ports[1]
    idx = 2
    ws_port: Optional[int] = None
    tcp_port: Optional[int] = None
    overrides = dict(spec.ckb_overrides)
    if spec.enable_ws:
        ws_port = ports[idx]
        idx += 1
        overrides["ckb_ws_listen_address"] = f"127.0.0.1:{ws_port}"
    if spec.enable_tcp:
        tcp_port = ports[idx]
        overrides["ckb_tcp_listen_address"] = f"127.0.0.1:{tcp_port}"

    unique_dir = f"light_dev/{spec.name}_{rpc_port}_{uuid.uuid4().hex[:8]}"
    node = CkbNode.init_dev_by_port(
        resolve_config_path(), unique_dir, rpc_port, p2p_port
    )
    os.makedirs(node.ckb_dir, exist_ok=False)
    node.prepare(other_ckb_config=overrides)

    toml_path = Path(node.ckb_toml_path)
    if spec.remove_block_assembler:
        _strip_block_assembler_section(toml_path)
    if spec.extra_toml_append:
        with open(toml_path, "a", encoding="utf-8") as handle:
            handle.write(spec.extra_toml_append)
    if spec.dev_toml_replacements:
        _apply_file_replacements(
            Path(node.ckb_specs_config_path), spec.dev_toml_replacements
        )
    return node, ws_port, tcp_port


@contextmanager
def custom_dev_node(
    spec: CustomNodeSpec,
    request: Optional[pytest.FixtureRequest] = None,
) -> Iterator[RunningCustomNode]:
    """Launch an isolated custom dev CKB node and guarantee zero-leak cleanup."""
    node, ws_port, tcp_port = _prepare_custom_node(spec)
    log_path = Path(node.ckb_dir) / "node.log"
    initial_failed = (
        getattr(getattr(request, "session", None), "testsfailed", 0)
        if request is not None
        else 0
    )
    failed = False
    proc: Optional[subprocess.Popen] = None
    log_handle = None
    try:
        # pylint: disable=consider-using-with
        log_handle = open(log_path, "wb")
        proc = subprocess.Popen(
            ["./ckb", "run", "--skip-spec-check"],
            cwd=node.ckb_dir,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        node.ckb_pid = proc.pid
        running = RunningCustomNode(
            node=node,
            client=node.getClient(),
            log_path=log_path,
            ws_port=ws_port,
            tcp_port=tcp_port,
        )
        _wait_custom_node_ready(proc, running, spec)
        if spec.premine_blocks > 0:
            mine_empty_blocks(running.client, spec.premine_blocks)
        yield running
    except BaseException:
        failed = True
        raise
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        node.ckb_pid = -1
        if log_handle is not None:
            log_handle.close()
        session = getattr(request, "session", None) if request is not None else None
        if failed or (
            session is not None and getattr(session, "testsfailed", 0) > initial_failed
        ):
            if os.path.isdir(node.ckb_dir):
                backup_node_logs(node, spec.name)
        shutil.rmtree(node.ckb_dir, ignore_errors=True)


class TcpJsonRpcClient:
    """Line-delimited JSON-RPC 2.0 client over Python standard-library `socket`."""

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._reader = self._sock.makefile("rb")
        self._next_id = 1

    def __enter__(self) -> "TcpJsonRpcClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the buffered reader and underlying TCP socket."""
        try:
            self._reader.close()
        finally:
            self._sock.close()

    def call_full(
        self, method: str, params: Any = UNSET, req_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Send one JSON-RPC request line and parse the single-line JSON response."""
        call_id = req_id if req_id is not None else self._next_id
        self._next_id += 1
        payload: Dict[str, Any] = {"id": call_id, "jsonrpc": "2.0", "method": method}
        if params is not UNSET:
            payload["params"] = params
        raw_line = (json.dumps(payload) + "\n").encode("utf-8")
        self._sock.sendall(raw_line)
        resp_line = self._reader.readline()
        assert resp_line, f"TCP RPC closed unexpectedly on {method}"
        return json.loads(resp_line.decode("utf-8"))

    def recv_notification(self, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
        """Read one newline-delimited subscription frame within `timeout` seconds."""
        self._sock.settimeout(timeout)
        try:
            line = self._reader.readline()
        except socket.timeout:
            return None
        if not line:
            return None
        return json.loads(line.decode("utf-8"))


class WsJsonRpcClient:
    """JSON-RPC 2.0 client over WebSocket (`websocket-client`)."""

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self._ws = create_connection(f"ws://{host}:{port}", timeout=timeout)
        self._next_id = 1

    def __enter__(self) -> "WsJsonRpcClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the WebSocket connection."""
        self._ws.close()

    def call_full(
        self, method: str, params: Any = UNSET, req_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Send one JSON-RPC text frame and parse the JSON response frame."""
        call_id = req_id if req_id is not None else self._next_id
        self._next_id += 1
        payload: Dict[str, Any] = {"id": call_id, "jsonrpc": "2.0", "method": method}
        if params is not UNSET:
            payload["params"] = params
        self._ws.send(json.dumps(payload))
        return json.loads(self._ws.recv())

    def recv_notification(self, timeout: float = 5.0) -> Optional[Dict[str, Any]]:
        """Receive one WebSocket subscription push frame within `timeout` seconds."""
        self._ws.settimeout(timeout)
        try:
            frame = self._ws.recv()
        except (WebSocketTimeoutException, socket.timeout):
            return None
        return json.loads(frame) if frame else None


def _wait_subscription_match(
    sub_client: Any,
    predicate: Callable[[Any], bool],
    timeout: float = 10.0,
    desc: str = "subscription event",
) -> Any:
    """Wait for a subscription notification whose decoded payload satisfies `predicate`."""
    deadline = time.monotonic() + timeout
    seen: List[Any] = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for {desc}; seen={seen!r}")
        frame = sub_client.recv_notification(timeout=min(0.5, remaining))
        if frame is None:
            continue
        if frame.get("method") != "subscribe":
            continue
        decoded = json.loads(frame["params"]["result"])
        seen.append(decoded)
        if predicate(decoded):
            return decoded


def _assert_transport_parity(
    http_client: RPCClient,
    ws_client: WsJsonRpcClient,
    tcp_client: TcpJsonRpcClient,
    method: str,
    params: Any = UNSET,
) -> Dict[str, Any]:
    """Invoke `(method, params)` across HTTP/WS/TCP and assert exact JSON parity."""
    req_id = 777
    resp_http = http_client.call_full(method, params, req_id=req_id)
    resp_ws = ws_client.call_full(method, params, req_id=req_id)
    resp_tcp = tcp_client.call_full(method, params, req_id=req_id)
    assert resp_ws == resp_http, (
        f"WS vs HTTP mismatch on {method}({params!r}):\n"
        f"  HTTP={resp_http!r}\n  WS={resp_ws!r}"
    )
    assert resp_tcp == resp_http, (
        f"TCP vs HTTP mismatch on {method}({params!r}):\n"
        f"  HTTP={resp_http!r}\n  TCP={resp_tcp!r}"
    )
    return resp_http


def _make_secp_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    fee: int = _NORMAL_FEE,
    data: str = "0x",
    extra_deps: Sequence[Dict[str, Any]] = (),
) -> Tuple[Dict[str, Any], str]:
    """Build and sign a single-input secp256k1 transfer transaction."""
    out_spec = OutputSpec(capacity=inp.capacity - fee, lock=dict(inp.lock), data=data)
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=fee,
            outputs=[out_spec],
            cell_deps=[dev_ctx.secp256k1_dep_group, *extra_deps],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    return tx_dict, calc_tx_hash(tx_dict)


def _split_utxos(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    count: int,
    extra_output: Optional[OutputSpec] = None,
) -> Tuple[List[InputCell], Optional[Dict[str, Any]]]:
    """Split `account1_cell` into `count` funded UTXOs (+ optional contract cell)."""
    source = dev_ctx.account1_cell
    outputs: List[OutputSpec] = [
        OutputSpec(capacity=_FUND_UTXO_CAPACITY, lock=dict(source.lock))
        for _ in range(count)
    ]
    if extra_output is not None:
        outputs.append(extra_output)
    split_fee = 20_000
    used_cap = sum(o.capacity for o in outputs) + split_fee
    outputs.append(
        OutputSpec(capacity=source.capacity - used_cap, lock=dict(source.lock))
    )
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[source],
            fee=split_fee,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash = client.send_transaction(split_tx, "passthrough")
    mine_tx_to_state(client, split_hash, "committed")
    utxos = [make_output_cell_input(split_tx, idx) for idx in range(count)]
    dep_ref = (
        {"out_point": {"tx_hash": split_hash, "index": hex(count)}, "dep_type": "code"}
        if extra_output is not None
        else None
    )
    return utxos, dep_ref


@dataclass
class MultiModeEnv:  # pylint: disable=too-many-instance-attributes
    """Shared Config-R1 node context (HTTP + WS + TCP + batch_limit=5 + extra well-known)."""

    running: RunningCustomNode
    dev_ctx: DevGenesisContext
    always_success_hash: str
    always_success_dep: Dict[str, Any]
    utxos: List[InputCell]
    _cursor: int = 0

    def take_utxo(self) -> InputCell:
        """Pop one fresh committed UTXO for test isolation."""
        assert self._cursor < len(self.utxos), "Exhausted pre-funded UTXOs in R1 env"
        cell = self.utxos[self._cursor]
        self._cursor += 1
        return cell


@pytest.fixture(scope="module", name="rpc_multimode_env")
def fixture_rpc_multimode_env(
    request: pytest.FixtureRequest,
) -> Iterator[MultiModeEnv]:
    """Config-R1 node: WS + TCP + batch_limit=5 + extra_well_known_* + 20MiB body limit."""
    binary, binary_hash = _always_success_bytes_and_hash()
    spec = CustomNodeSpec(
        name="pool_v2_r1_modes",
        premine_blocks=8,
        ckb_overrides={
            "ckb_rpc_modules": list(_DEFAULT_RPC_MODULES),
            "ckb_rpc_batch_limit": _BATCH_LIMIT,
            "ckb_rpc_max_request_body_size": 20_971_520,
            "ckb_rpc_reject_ill_transactions": "true",
        },
        enable_ws=True,
        enable_tcp=True,
        extra_toml_append=_format_extra_well_known_toml(binary_hash),
    )
    with custom_dev_node(spec, request=request) as running:
        dev_ctx = discover_dev_context(running.client)
        contract_out = OutputSpec(
            capacity=_FUND_UTXO_CAPACITY,
            lock=dict(dev_ctx.account1_cell.lock),
            data="0x" + binary.hex(),
        )
        utxos, contract_dep = _split_utxos(
            running.client, dev_ctx, count=48, extra_output=contract_out
        )
        assert contract_dep is not None
        yield MultiModeEnv(
            running=running,
            dev_ctx=dev_ctx,
            always_success_hash=binary_hash,
            always_success_dep=contract_dep,
            utxos=utxos,
        )


def _clear_pool_and_wait(client: RPCClient) -> None:
    """Clear tx_pool and poll until `pending` and `proposed` are both zero."""
    assert client.clear_tx_pool() is None
    wait_until(
        lambda: client.tx_pool_info()["pending"] == "0x0"
        and client.tx_pool_info()["proposed"] == "0x0",
        timeout=10.0,
        interval=0.05,
        desc="tx_pool cleared",
    )


def _stage_rejected_tx_hash(env: MultiModeEnv) -> str:
    """Submit a low-fee tx that gets rejected (-1104) and recorded in `recent_reject`."""
    low_tx, low_hash = _make_secp_tx(env.dev_ctx, env.take_utxo(), fee=_LOW_FEE)
    resp = env.running.client.call_full("send_transaction", [low_tx, "passthrough"])
    assert_jsonrpc_error(resp, -1104)
    wait_until(
        lambda: env.running.client.get_transaction(low_hash, "0x2", False)["tx_status"][
            "status"
        ]
        == "rejected",
        timeout=10.0,
        interval=0.05,
        desc="rejected tx recorded in recent_reject",
    )
    return low_hash


# TEST-MAP: GT-ST-11
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-ST-11")
def test_http_ws_tcp_parity_get_transaction(rpc_multimode_env: MultiModeEnv) -> None:
    """GT-ST-11: HTTP/WS/TCP exact parity for `get_transaction` across all states & errors."""
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)

    committed_tx, committed_hash = _make_secp_tx(
        rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo()
    )
    assert client.send_transaction(committed_tx, "passthrough") == committed_hash
    mine_tx_to_state(client, committed_hash, "committed")

    pending_tx, pending_hash = _make_secp_tx(
        rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo()
    )
    assert client.send_transaction(pending_tx, "passthrough") == pending_hash
    rejected_hash = _stage_rejected_tx_hash(rpc_multimode_env)

    assert rpc_multimode_env.running.ws_port is not None
    assert rpc_multimode_env.running.tcp_port is not None
    with (
        WsJsonRpcClient("127.0.0.1", rpc_multimode_env.running.ws_port) as ws_cli,
        TcpJsonRpcClient("127.0.0.1", rpc_multimode_env.running.tcp_port) as tcp_cli,
    ):
        for tx_hash, expected_status in (
            (committed_hash, "committed"),
            (pending_hash, "pending"),
            (rejected_hash, "rejected"),
            (_UNKNOWN_H256, "unknown"),
        ):
            for verbosity in ("0x0", "0x1", "0x2"):
                resp = _assert_transport_parity(
                    client,
                    ws_cli,
                    tcp_cli,
                    "get_transaction",
                    [tx_hash, verbosity, False],
                )
                result = assert_jsonrpc_result(resp)
                assert result["tx_status"]["status"] == expected_status

        err_resp = _assert_transport_parity(
            client, ws_cli, tcp_cli, "get_transaction", ["not_an_h256"]
        )
        assert_jsonrpc_error(err_resp, -32602)

    _clear_pool_and_wait(client)


# TEST-MAP: TPQ-ST-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("TPQ-ST-06")
def test_http_ws_tcp_parity_tx_pool_queries(rpc_multimode_env: MultiModeEnv) -> None:
    """TPQ-ST-06: HTTP/WS/TCP exact parity for `tx_pool_info`/`get_raw_tx_pool`/`detail`."""
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)

    pending_tx, pending_hash = _make_secp_tx(
        rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo()
    )
    assert client.send_transaction(pending_tx, "passthrough") == pending_hash

    assert rpc_multimode_env.running.ws_port is not None
    assert rpc_multimode_env.running.tcp_port is not None
    with (
        WsJsonRpcClient("127.0.0.1", rpc_multimode_env.running.ws_port) as ws_cli,
        TcpJsonRpcClient("127.0.0.1", rpc_multimode_env.running.tcp_port) as tcp_cli,
    ):
        valid_calls: Sequence[Tuple[str, Any]] = (
            ("tx_pool_info", []),
            ("get_raw_tx_pool", [False]),
            ("get_raw_tx_pool", [True]),
            ("get_pool_tx_detail_info", [pending_hash]),
            ("get_pool_tx_detail_info", [_UNKNOWN_H256]),
        )
        for method, params in valid_calls:
            resp = _assert_transport_parity(client, ws_cli, tcp_cli, method, params)
            assert_jsonrpc_result(resp)

        invalid_calls: Sequence[Tuple[str, Any]] = (
            ("tx_pool_info", [1]),
            ("get_raw_tx_pool", ["bad_bool"]),
            ("get_pool_tx_detail_info", ["bad_h256"]),
        )
        for method, params in invalid_calls:
            resp = _assert_transport_parity(client, ws_cli, tcp_cli, method, params)
            assert_jsonrpc_error(resp, -32602)

    _clear_pool_and_wait(client)


def _send_and_await_new_tx_event(
    sender_client: Any,
    sub_client: Any,
    tx_dict: Dict[str, Any],
    expected_hash: str,
    label: str,
) -> Dict[str, Any]:
    """Send a valid tx via `sender_client` and await its `new_transaction` push."""
    assert (
        assert_jsonrpc_result(
            sender_client.call_full("send_transaction", [tx_dict, "passthrough"])
        )
        == expected_hash
    )
    return _wait_subscription_match(
        sub_client,
        lambda item: item["transaction"]["hash"] == expected_hash,
        desc=f"new_transaction push for {label}",
    )


def _assert_invalid_send_tx_parity(
    env: MultiModeEnv, ws_cli: WsJsonRpcClient, tcp_cli: TcpJsonRpcClient
) -> None:
    """Verify invalid `send_transaction` error responses match across HTTP/WS/TCP."""
    low_tx, _ = _make_secp_tx(env.dev_ctx, env.take_utxo(), fee=_LOW_FEE)
    unknown_inp_tx = {
        **low_tx,
        "inputs": [
            {
                "previous_output": {"tx_hash": _UNKNOWN_H256, "index": "0x0"},
                "since": "0x0",
            }
        ],
    }
    unknown_lock_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[env.take_utxo()],
            fee=_NORMAL_FEE,
            outputs=[
                OutputSpec(
                    capacity=_FUND_UTXO_CAPACITY - _NORMAL_FEE,
                    lock={
                        "code_hash": _UNKNOWN_SCRIPT_HASH,
                        "hash_type": "type",
                        "args": "0x01",
                    },
                )
            ],
            cell_deps=[env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    for bad_params, expected_code in (
        (["not_a_tx"], -32602),
        ([unknown_lock_tx, "well_known_scripts_only"], -1102),
        ([low_tx, "passthrough"], -1104),
        ([unknown_inp_tx, "passthrough"], -301),
    ):
        err = _assert_transport_parity(
            env.running.client, ws_cli, tcp_cli, "send_transaction", bad_params
        )
        assert_jsonrpc_error(err, expected_code)


def _assert_rbf_rejection_event(
    env: MultiModeEnv,
    utxo: InputCell,
    replaced_hash: str,
    sender_cli: Any,
    sub_rej: Any,
) -> None:
    """Replace `replaced_hash` via RBF and assert `rejected_transaction` push."""
    rbf_tx = build_rbf_replacement_tx(
        TxBuildParams(
            inputs=[utxo],
            fee=_NORMAL_FEE,
            cell_deps=[env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        new_fee=_HIGH_FEE,
    )
    assert assert_jsonrpc_result(
        sender_cli.call_full("send_transaction", [rbf_tx, "passthrough"])
    ) == calc_tx_hash(rbf_tx)
    rej_event = _wait_subscription_match(
        sub_rej,
        lambda item: isinstance(item, list)
        and len(item) == 2
        and item[0]["transaction"]["hash"] == replaced_hash,
        desc="TCP rejected_transaction for RBF-replaced tx",
    )
    assert rej_event[1]["type"] == "RBFRejected"


# TEST-MAP: STX-ST-13
@pytest.mark.l1_core
@pytest.mark.atomic_ids("STX-ST-13")
def test_http_ws_tcp_parity_send_transaction_and_subscriptions(
    rpc_multimode_env: MultiModeEnv,
) -> None:
    """STX-ST-13: HTTP/WS/TCP `send_transaction` parity + WS/TCP subscription events."""
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)

    assert rpc_multimode_env.running.ws_port is not None
    assert rpc_multimode_env.running.tcp_port is not None
    with (
        WsJsonRpcClient("127.0.0.1", rpc_multimode_env.running.ws_port) as ws_cli,
        TcpJsonRpcClient("127.0.0.1", rpc_multimode_env.running.tcp_port) as tcp_cli,
        WsJsonRpcClient("127.0.0.1", rpc_multimode_env.running.ws_port) as ws_sub_new,
        TcpJsonRpcClient(
            "127.0.0.1", rpc_multimode_env.running.tcp_port
        ) as tcp_sub_rej,
    ):
        assert_jsonrpc_result(ws_sub_new.call_full("subscribe", ["new_transaction"]))
        assert_jsonrpc_result(
            tcp_sub_rej.call_full("subscribe", ["rejected_transaction"])
        )

        # 1. Valid send_transaction over HTTP, WS, and TCP + live `new_transaction` push
        utxo_http = rpc_multimode_env.take_utxo()
        tx_http, hash_http = _make_secp_tx(rpc_multimode_env.dev_ctx, utxo_http)
        ev_http = _send_and_await_new_tx_event(
            client, ws_sub_new, tx_http, hash_http, "HTTP tx"
        )
        assert assert_wire_hex_uint(ev_http["fee"], "sub.fee") == _NORMAL_FEE

        for sender, label in ((ws_cli, "WS tx"), (tcp_cli, "TCP tx")):
            tx_dict, tx_hash = _make_secp_tx(
                rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo()
            )
            _send_and_await_new_tx_event(sender, ws_sub_new, tx_dict, tx_hash, label)

        # 2. RBF replacement triggers live `rejected_transaction` push on TCP (INV-SUB-01)
        _assert_rbf_rejection_event(
            rpc_multimode_env, utxo_http, hash_http, ws_cli, tcp_sub_rej
        )

        # 3. Invalid send_transaction error parity across HTTP / WS / TCP
        _assert_invalid_send_tx_parity(rpc_multimode_env, ws_cli, tcp_cli)

    _clear_pool_and_wait(client)


def _submit_async_and_wait_pending(
    env: MultiModeEnv, transport_cli: Any, label: str
) -> str:
    """Submit a fresh tx via `send_test_transaction` on `transport_cli` and wait pending."""
    tx_dict, tx_hash = _make_secp_tx(env.dev_ctx, env.take_utxo())
    assert (
        assert_jsonrpc_result(
            transport_cli.call_full("send_test_transaction", [tx_dict, "passthrough"])
        )
        == tx_hash
    )
    wait_until(
        lambda: env.running.client.get_transaction(tx_hash, "0x2", False)["tx_status"][
            "status"
        ]
        == "pending",
        timeout=10.0,
        interval=0.05,
        desc=f"{label} send_test_transaction enters pool",
    )
    return tx_hash


# TEST-MAP: TPO-ST-10
@pytest.mark.l1_core
@pytest.mark.atomic_ids("TPO-ST-10")
@pytest.mark.known_ckb_bug("FIND-11")
def test_http_ws_tcp_parity_tx_pool_ops_and_dry_run_smoke(
    rpc_multimode_env: MultiModeEnv,
) -> None:
    """1. 构造正常、低费率与缺失输入的交易，在三种传输上核对正常响应。
    2. 加入非标准输出，逐个比对三种传输的错误码和异步入池结果。
    3. 将旧接口返回的执行开销与估算值对账。

    Also locks `FIND-11`: `dry_run_transaction` lacks a `deprecated.` prefix and stays
    enabled when `rpc.enable_deprecated_rpc = false`.
    """
    # 1. 构造正常、低费率与缺失输入的交易，在三种传输上核对正常响应。
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)

    valid_tx, _ = _make_secp_tx(
        rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo()
    )
    low_tx, _ = _make_secp_tx(
        rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo(), fee=_LOW_FEE
    )
    unknown_inp_tx = {
        **valid_tx,
        "inputs": [
            {
                "previous_output": {"tx_hash": _UNKNOWN_H256, "index": "0x0"},
                "since": "0x0",
            }
        ],
    }

    assert rpc_multimode_env.running.ws_port is not None
    assert rpc_multimode_env.running.tcp_port is not None
    with (
        WsJsonRpcClient("127.0.0.1", rpc_multimode_env.running.ws_port) as ws_cli,
        TcpJsonRpcClient("127.0.0.1", rpc_multimode_env.running.tcp_port) as tcp_cli,
    ):
        for method, params in (
            ("tx_pool_ready", []),
            ("test_tx_pool_accept", [valid_tx, "passthrough"]),
            ("estimate_cycles", [valid_tx]),
            ("get_fee_rate_statistics", []),
            ("get_fee_rate_statics", []),
            ("get_fee_rate_statistics", ["0x15"]),
            ("get_fee_rate_statics", ["0x15"]),
            ("remove_transaction", [_UNKNOWN_H256]),
        ):
            assert "result" in _assert_transport_parity(
                client, ws_cli, tcp_cli, method, params
            )
        assert assert_jsonrpc_result(client.call_full("tx_pool_ready", [])) is True

        # 2. 加入非标准输出，逐个比对三种传输的错误码和异步入池结果。
        custom_tx = deepcopy(valid_tx)
        custom_tx["outputs"][0]["lock"]["code_hash"] = _UNKNOWN_H256
        for method, params, code in (
            ("tx_pool_ready", [1], -32602),
            ("clear_tx_pool", [1], -32602),
            ("remove_transaction", ["bad_h256"], -32602),
            ("test_tx_pool_accept", [low_tx, "passthrough"], -1104),
            ("test_tx_pool_accept", [custom_tx, "well_known_scripts_only"], -1102),
            ("test_tx_pool_accept", [unknown_inp_tx, "passthrough"], -301),
            ("estimate_cycles", [unknown_inp_tx], -301),
            ("get_fee_rate_statistics", ["bad_uint"], -32602),
            ("get_fee_rate_statics", ["bad_uint"], -32602),
            ("send_test_transaction", ["bad_tx"], -32602),
        ):
            assert_jsonrpc_error(
                _assert_transport_parity(client, ws_cli, tcp_cli, method, params), code
            )

        ws_hash = _submit_async_and_wait_pending(rpc_multimode_env, ws_cli, "WS")
        assert (
            assert_jsonrpc_result(tcp_cli.call_full("remove_transaction", [ws_hash]))
            is True
        )
        _submit_async_and_wait_pending(rpc_multimode_env, tcp_cli, "TCP")
        assert assert_jsonrpc_result(ws_cli.call_full("clear_tx_pool", [])) is None
        assert client.tx_pool_info()["pending"] == "0x0"

        # `dry_run_transaction` smoke (FIND-11: enabled despite enable_deprecated_rpc=false)

        # 3. 将旧接口返回的执行开销与估算值对账。
        est_cycles = assert_jsonrpc_result(
            client.call_full("estimate_cycles", [valid_tx])
        )["cycles"]
        dry_resp = _assert_transport_parity(
            client, ws_cli, tcp_cli, "dry_run_transaction", [valid_tx]
        )
        dry_cycles = assert_jsonrpc_result(dry_resp)["cycles"]
        assert assert_wire_hex_uint(dry_cycles, "dry_run.cycles") == int(est_cycles, 16)


def _send_batch_and_check_limit(
    client: RPCClient,
    calls_five: List[Dict[str, Any]],
    extra_call: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Assert batch of 5 succeeds and batch of 6 fails with `-32602`."""
    ok_http = client.call_raw(calls_five)
    assert ok_http.status_code == 200, f"Batch 5 HTTP status: {ok_http.status_code}"
    ok_body = ok_http.json()
    assert isinstance(ok_body, list) and len(ok_body) == _BATCH_LIMIT
    for item in ok_body:
        assert_jsonrpc_result(item)

    too_many_http = client.call_raw([*calls_five, extra_call])
    assert too_many_http.status_code == 200
    assert_jsonrpc_error(too_many_http.json(), -32602, _BATCH_LIMIT_MSG)
    return ok_body


# TEST-MAP: GT-CFG-03
# TEST-MAP: TPQ-CFG-03
# TEST-MAP: TPO-CFG-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-CFG-03", "TPQ-CFG-03", "TPO-CFG-06")
def test_rpc_batch_limit_across_queries_and_ops(
    rpc_multimode_env: MultiModeEnv,
) -> None:
    """GT-CFG-03, TPQ-CFG-03, TPO-CFG-06: `rpc_batch_limit=5` accepts 5, rejects 6 (-32602)."""
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)
    valid_tx, _ = _make_secp_tx(
        rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo()
    )

    # GT-CFG-03: 5x get_transaction succeeds, 6x -> -32602
    gt_five = [
        {
            "id": idx,
            "jsonrpc": "2.0",
            "method": "get_transaction",
            "params": [_UNKNOWN_H256, "0x2", False],
        }
        for idx in range(1, _BATCH_LIMIT + 1)
    ]
    _send_batch_and_check_limit(
        client,
        gt_five,
        {
            "id": 6,
            "jsonrpc": "2.0",
            "method": "get_transaction",
            "params": [_UNKNOWN_H256],
        },
    )

    # TPQ-CFG-03: 5x mixed pool query RPCs succeeds, 6x -> -32602
    tpq_five = [
        {"id": 1, "jsonrpc": "2.0", "method": "tx_pool_info", "params": []},
        {"id": 2, "jsonrpc": "2.0", "method": "get_raw_tx_pool", "params": [False]},
        {"id": 3, "jsonrpc": "2.0", "method": "get_raw_tx_pool", "params": [True]},
        {
            "id": 4,
            "jsonrpc": "2.0",
            "method": "get_pool_tx_detail_info",
            "params": [_UNKNOWN_H256],
        },
        {"id": 5, "jsonrpc": "2.0", "method": "tx_pool_info", "params": []},
    ]
    _send_batch_and_check_limit(
        client,
        tpq_five,
        {"id": 6, "jsonrpc": "2.0", "method": "tx_pool_info", "params": []},
    )

    # TPO-CFG-06: 5x mixed TPO RPCs succeeds, 6x -> -32602
    tpo_five = [
        {"id": 1, "jsonrpc": "2.0", "method": "tx_pool_ready", "params": []},
        {
            "id": 2,
            "jsonrpc": "2.0",
            "method": "test_tx_pool_accept",
            "params": [valid_tx, "passthrough"],
        },
        {"id": 3, "jsonrpc": "2.0", "method": "estimate_cycles", "params": [valid_tx]},
        {"id": 4, "jsonrpc": "2.0", "method": "get_fee_rate_statistics", "params": []},
        {"id": 5, "jsonrpc": "2.0", "method": "get_fee_rate_statics", "params": []},
    ]
    _send_batch_and_check_limit(
        client,
        tpo_five,
        {"id": 6, "jsonrpc": "2.0", "method": "tx_pool_ready", "params": []},
    )


def _assert_small_body_limit_ignored(request: pytest.FixtureRequest) -> None:
    """Verify `max_request_body_size=100KiB` still accepts a ~150KiB JSON `send_transaction`."""
    small_limit_spec = CustomNodeSpec(
        name="pool_v2_body_limit_100k",
        premine_blocks=2,
        ckb_overrides={
            "ckb_rpc_modules": list(_DEFAULT_RPC_MODULES),
            "ckb_rpc_max_request_body_size": 102_400,
            "ckb_rpc_reject_ill_transactions": "false",
        },
    )
    with custom_dev_node(small_limit_spec, request=request) as small_node:
        dev_ctx = discover_dev_context(small_node.client)
        sized_tx = build_sized_tx(
            TxBuildParams(
                inputs=[dev_ctx.account1_cell],
                fee=500_000,
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            ),
            target_size_in_block=80_000,
            pad_via="outputs_data",
        )
        wire_payload = json.dumps(
            {
                "id": 1,
                "jsonrpc": "2.0",
                "method": "send_transaction",
                "params": [sized_tx, "passthrough"],
            }
        )
        assert len(wire_payload.encode("utf-8")) > 150_000
        http_resp = small_node.client.call_raw(wire_payload)
        assert http_resp.status_code == 200
        assert assert_jsonrpc_result(http_resp.json()) == calc_tx_hash(sized_tx)


# TEST-MAP: STX-CFG-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("STX-CFG-05")
@pytest.mark.known_ckb_bug("FIND-03")
def test_send_tx_batch_limit_and_max_request_body_size_sentinel(
    rpc_multimode_env: MultiModeEnv,
    request: pytest.FixtureRequest,
) -> None:
    """STX-CFG-05 (`FIND-03`): `rpc_batch_limit=5` works; `max_request_body_size` is ignored.

    Locks `FIND-03` (`rpc/src/server.rs:119-129`): Axum `DefaultBodyLimit` stays pinned at
    2 MiB regardless of `rpc.max_request_body_size` (20 MiB still returns 413 on >2 MiB;
    100 KiB still accepts a ~150 KiB valid `send_transaction` request with HTTP 200).
    """
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)

    batch_pairs = [
        _make_secp_tx(rpc_multimode_env.dev_ctx, rpc_multimode_env.take_utxo())
        for _ in range(_BATCH_LIMIT + 1)
    ]
    five_calls = [
        {
            "id": idx + 1,
            "jsonrpc": "2.0",
            "method": "send_transaction",
            "params": [tx_dict, "passthrough"],
        }
        for idx, (tx_dict, _) in enumerate(batch_pairs[:_BATCH_LIMIT])
    ]
    sixth_call = {
        "id": _BATCH_LIMIT + 1,
        "jsonrpc": "2.0",
        "method": "send_transaction",
        "params": [batch_pairs[_BATCH_LIMIT][0], "passthrough"],
    }
    batch_results = _send_batch_and_check_limit(client, five_calls, sixth_call)
    for item, (_, expected_hash) in zip(batch_results, batch_pairs[:_BATCH_LIMIT]):
        assert item["result"] == expected_hash
    _clear_pool_and_wait(client)

    oversize_payload = (
        '{"id":1,"jsonrpc":"2.0","method":"get_transaction","params":["0x'
        + ("a" * (2 * 1024 * 1024 + 4096))
        + '"]}'
    )
    resp_413 = client.call_raw(oversize_payload)
    assert (
        resp_413.status_code == 413
    ), f"Expected Axum 2 MiB HTTP 413 despite 20 MiB config, got {resp_413.status_code}"

    _assert_small_body_limit_ignored(request)


def _build_well_known_tx(
    env: MultiModeEnv,
    lock: Dict[str, str],
    type_script: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, Any], str]:
    """Build a valid tx with custom output `lock` and optional `always_success` type."""
    utxo = env.take_utxo()
    deps = [env.dev_ctx.secp256k1_dep_group]
    if type_script is not None:
        deps.append(env.always_success_dep)
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[utxo],
            fee=_NORMAL_FEE,
            outputs=[
                OutputSpec(
                    capacity=utxo.capacity - _NORMAL_FEE,
                    lock=lock,
                    type_script=type_script,
                )
            ],
            cell_deps=deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    return tx_dict, calc_tx_hash(tx_dict)


def _assert_well_known_exact_accepted(
    env: MultiModeEnv,
    lock_s: Dict[str, str],
    type_s: Optional[Dict[str, str]],
) -> None:
    """Assert exact well-known output passes accept, sync send, and async test send."""
    client = env.running.client
    tx_accept, _ = _build_well_known_tx(env, lock_s, type_s)
    acc_res = assert_jsonrpc_result(
        client.call_full("test_tx_pool_accept", [tx_accept, "well_known_scripts_only"])
    )
    assert assert_wire_hex_uint(acc_res["fee"], "accept.fee") == _NORMAL_FEE

    tx_send, send_hash = _build_well_known_tx(env, lock_s, type_s)
    assert (
        assert_jsonrpc_result(
            client.call_full("send_transaction", [tx_send, "well_known_scripts_only"])
        )
        == send_hash
    )
    assert (
        client.get_transaction(send_hash, "0x2", False)["tx_status"]["status"]
        == "pending"
    )

    tx_async, async_hash = _build_well_known_tx(env, lock_s, type_s)
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "send_test_transaction", [tx_async, "well_known_scripts_only"]
            )
        )
        == async_hash
    )
    wait_until(
        lambda h=async_hash: client.get_transaction(h, "0x2", False)["tx_status"][
            "status"
        ]
        == "pending",
        timeout=10.0,
        interval=0.05,
        desc=f"send_test_transaction exact well-known {async_hash[:10]}",
    )


# TEST-MAP: STX-CFG-03
# TEST-MAP: TPO-CFG-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("STX-CFG-03", "TPO-CFG-05")
@pytest.mark.known_ckb_bug("FIND-01")
def test_extra_well_known_scripts_and_prefix_bug_sentinel(
    rpc_multimode_env: MultiModeEnv,
) -> None:
    """STX-CFG-03 & TPO-CFG-05 (`FIND-01`): `extra_well_known_*_scripts` exact vs prefix bug.

    Locks `FIND-01` (`rpc/src/module/pool.rs:912-919`): `is_well_known_script` compares
    `packed::Bytes::as_slice()` (with 4-byte LE length header) instead of `raw_data()`,
    so exact-length args pass while longer args sharing the configured prefix fail `-1102`.
    When fixed upstream, the prefix cases below should flip from `-1102` to accepted.
    """
    client = rpc_multimode_env.running.client
    _clear_pool_and_wait(client)
    type_hash = rpc_multimode_env.always_success_hash
    secp_lock = dict(rpc_multimode_env.dev_ctx.account1_cell.lock)

    exact_cases = (
        (
            {
                "code_hash": _CUSTOM_LOCK_EXACT_HASH,
                "hash_type": "type",
                "args": "0x1234",
            },
            None,
        ),
        (
            {"code_hash": _CUSTOM_LOCK_EMPTY_HASH, "hash_type": "type", "args": "0x"},
            None,
        ),
        (secp_lock, {"code_hash": type_hash, "hash_type": "data1", "args": "0xabcd"}),
        (secp_lock, {"code_hash": type_hash, "hash_type": "data1", "args": "0x"}),
    )
    for lock_s, type_s in exact_cases:
        _assert_well_known_exact_accepted(rpc_multimode_env, lock_s, type_s)

    _clear_pool_and_wait(client)

    rejected_cases = (
        (
            {
                "code_hash": _CUSTOM_LOCK_EXACT_HASH,
                "hash_type": "type",
                "args": "0x123456",
            },
            None,
            "NotWellKnownLockScript",
        ),
        (
            {"code_hash": _CUSTOM_LOCK_EMPTY_HASH, "hash_type": "type", "args": "0x01"},
            None,
            "NotWellKnownLockScript",
        ),
        (
            secp_lock,
            {"code_hash": type_hash, "hash_type": "data1", "args": "0xabcdef"},
            "NotWellKnownTypeScript",
        ),
        (
            secp_lock,
            {"code_hash": type_hash, "hash_type": "data1", "args": "0x01"},
            "NotWellKnownTypeScript",
        ),
        (
            {
                "code_hash": _CUSTOM_LOCK_EXACT_HASH,
                "hash_type": "data",
                "args": "0x1234",
            },
            None,
            "NotWellKnownLockScript",
        ),
        (
            {"code_hash": _UNKNOWN_SCRIPT_HASH, "hash_type": "type", "args": "0x"},
            None,
            "NotWellKnownLockScript",
        ),
    )
    for lock_s, type_s, expected_marker in rejected_cases:
        tx_bad, bad_hash = _build_well_known_tx(rpc_multimode_env, lock_s, type_s)
        for method in (
            "send_transaction",
            "test_tx_pool_accept",
            "send_test_transaction",
        ):
            resp = client.call_full(method, [tx_bad, "well_known_scripts_only"])
            assert_jsonrpc_error(resp, -1102, expected_marker)
        assert (
            client.get_transaction(bad_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )


# TEST-MAP: STX-CFG-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("STX-CFG-04")
@pytest.mark.known_ckb_bug("FIND-11")
def test_reject_ill_transactions_dead_config_sentinel(
    rpc_multimode_env: MultiModeEnv,
    request: pytest.FixtureRequest,
) -> None:
    """STX-CFG-04 (`FIND-11`): `rpc.reject_ill_transactions` is a dead no-op (never -1103)."""
    # 1. With reject_ill_transactions = true (Config-R1): defected ELF still commits
    client_true = rpc_multimode_env.running.client
    _clear_pool_and_wait(client_true)
    tx_true, hash_true = _make_secp_tx(
        rpc_multimode_env.dev_ctx,
        rpc_multimode_env.take_utxo(),
        data=_DEFECTED_ELF_HEX,
    )
    assert (
        assert_jsonrpc_result(
            client_true.call_full("send_transaction", [tx_true, "passthrough"])
        )
        == hash_true
    )
    mine_tx_to_state(client_true, hash_true, "committed")

    # 2. With reject_ill_transactions = false: identical behavior, commits cleanly
    spec_false = CustomNodeSpec(
        name="pool_v2_reject_ill_false",
        premine_blocks=2,
        ckb_overrides={
            "ckb_rpc_modules": list(_DEFAULT_RPC_MODULES),
            "ckb_rpc_reject_ill_transactions": "false",
        },
    )
    with custom_dev_node(spec_false, request=request) as node_false:
        dev_ctx = discover_dev_context(node_false.client)
        tx_false, hash_false = _make_secp_tx(
            dev_ctx, dev_ctx.account1_cell, data=_DEFECTED_ELF_HEX
        )
        assert (
            assert_jsonrpc_result(
                node_false.client.call_full(
                    "send_transaction", [tx_false, "passthrough"]
                )
            )
            == hash_false
        )
        mine_tx_to_state(node_false.client, hash_false, "committed")


def _assert_disabled_module_calls(
    client: RPCClient,
    module_name: str,
    calls: Sequence[Tuple[str, Any]],
) -> None:
    """Verify every `(method, params)` returns `-4` citing `module_name` before serde."""
    expected_phrase = f"module `{module_name}`"
    for method, params in calls:
        resp = client.call_full(method, params)
        err = assert_jsonrpc_error(resp, -4, expected_phrase)
        assert "rpc.modules" in err["message"]


# TEST-MAP: GT-CFG-01
# TEST-MAP: TPO-CFG-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-CFG-01", "TPO-CFG-02")
def test_disable_chain_module_returns_minus_4(request: pytest.FixtureRequest) -> None:
    """GT-CFG-01 & TPO-CFG-02: removing `Chain` disables `get_transaction`/`estimate_cycles`/fee."""
    modules_without_chain = [m for m in _DEFAULT_RPC_MODULES if m != "Chain"]
    assert "Pool" in modules_without_chain
    assert "Experiment" in modules_without_chain
    assert "Stats" in modules_without_chain

    spec = CustomNodeSpec(
        name="pool_v2_no_chain",
        premine_blocks=0,
        ckb_overrides={"ckb_rpc_modules": modules_without_chain},
        readiness_method="tx_pool_ready",
    )
    with custom_dev_node(spec, request=request) as running:
        _assert_disabled_module_calls(
            running.client,
            "Chain",
            (
                ("get_transaction", [_UNKNOWN_H256]),
                ("get_transaction", ["not_an_h256"]),
                ("estimate_cycles", [{}]),
                ("estimate_cycles", ["not_a_tx"]),
                ("get_fee_rate_statistics", []),
                ("get_fee_rate_statistics", ["bad_uint"]),
                ("get_fee_rate_statics", []),
                ("get_fee_rate_statics", ["bad_uint"]),
            ),
        )
        # Pool methods remain operational on the same node
        assert (
            assert_jsonrpc_result(running.client.call_full("tx_pool_ready", [])) is True
        )
        assert_jsonrpc_result(running.client.call_full("tx_pool_info", []))
        assert_jsonrpc_result(running.client.call_full("get_raw_tx_pool", [False]))
        assert_jsonrpc_result(
            running.client.call_full("get_pool_tx_detail_info", [_UNKNOWN_H256])
        )
        assert (
            assert_jsonrpc_result(running.client.call_full("clear_tx_pool", [])) is None
        )


# TEST-MAP: STX-CFG-01
# TEST-MAP: TPQ-CFG-01
# TEST-MAP: TPO-CFG-01
# TEST-MAP: STX-IN-30
# TEST-MAP: TPO-IN-21
@pytest.mark.l1_core
@pytest.mark.atomic_ids(
    "STX-CFG-01", "TPQ-CFG-01", "TPO-CFG-01", "STX-IN-30", "TPO-IN-21"
)
def test_disable_pool_module_returns_minus_4(request: pytest.FixtureRequest) -> None:
    """STX-CFG-01, TPQ-CFG-01, TPO-CFG-01: removing `Pool` disables all Pool RPCs (-4)."""
    modules_without_pool = [m for m in _DEFAULT_RPC_MODULES if m != "Pool"]
    assert "Chain" in modules_without_pool

    spec = CustomNodeSpec(
        name="pool_v2_no_pool",
        premine_blocks=0,
        ckb_overrides={"ckb_rpc_modules": modules_without_pool},
        readiness_method="get_tip_block_number",
    )
    with custom_dev_node(spec, request=request) as running:
        _assert_disabled_module_calls(
            running.client,
            "Pool",
            (
                ("send_transaction", [{}]),
                ("send_transaction", ["not_a_tx"]),
                ("get_raw_tx_pool", [False]),
                ("get_raw_tx_pool", ["bad_bool"]),
                ("tx_pool_info", []),
                ("tx_pool_info", [1]),
                ("get_pool_tx_detail_info", [_UNKNOWN_H256]),
                ("get_pool_tx_detail_info", ["bad_h256"]),
                ("test_tx_pool_accept", [{}]),
                ("test_tx_pool_accept", ["bad_tx"]),
                ("remove_transaction", [_UNKNOWN_H256]),
                ("remove_transaction", ["bad_h256"]),
                ("clear_tx_pool", []),
                ("clear_tx_pool", [1]),
                ("tx_pool_ready", []),
                ("tx_pool_ready", [1]),
            ),
        )
        # Chain methods remain operational on the same node
        gt_res = assert_jsonrpc_result(
            running.client.call_full("get_transaction", [_UNKNOWN_H256])
        )
        assert gt_res["tx_status"]["status"] == "unknown"
        assert (
            assert_jsonrpc_result(
                running.client.call_full("get_fee_rate_statistics", [])
            )
            is None
        )
        empty_tx = {
            "version": "0x0",
            "cell_deps": [],
            "header_deps": [],
            "inputs": [],
            "outputs": [],
            "outputs_data": [],
            "witnesses": [],
        }
        est_res = assert_jsonrpc_result(
            running.client.call_full("estimate_cycles", [empty_tx])
        )
        assert est_res["cycles"] == "0x0"


# TEST-MAP: TPO-CFG-03
# TEST-MAP: TPO-IN-21
@pytest.mark.l1_core
@pytest.mark.atomic_ids("TPO-CFG-03", "TPO-IN-21")
def test_disable_integration_test_and_non_dummy_pow_panic(
    request: pytest.FixtureRequest,
) -> None:
    """TPO-CFG-03: removing `IntegrationTest` returns `-4`; non-Dummy PoW panics on boot."""
    # (a) Dev chain without IntegrationTest -> -4 on valid and malformed params
    modules_no_it = [m for m in _DEFAULT_RPC_MODULES if m != "IntegrationTest"]
    spec = CustomNodeSpec(
        name="pool_v2_no_integration_test",
        premine_blocks=0,
        ckb_overrides={"ckb_rpc_modules": modules_no_it},
    )
    with custom_dev_node(spec, request=request) as running:
        _assert_disabled_module_calls(
            running.client,
            "IntegrationTest",
            (
                ("send_test_transaction", [{}]),
                ("send_test_transaction", ["bad_tx"]),
            ),
        )
        assert (
            assert_jsonrpc_result(running.client.call_full("tx_pool_ready", [])) is True
        )

    # (b) Enabling IntegrationTest on non-Dummy PoW panics immediately during boot
    panic_spec = CustomNodeSpec(
        name="pool_v2_non_dummy_pow_panic",
        ckb_overrides={"ckb_rpc_modules": list(_DEFAULT_RPC_MODULES)},
        dev_toml_replacements=(('func = "Dummy"', 'func = "Eaglesong"'),),
    )
    node, _, _ = _prepare_custom_node(panic_spec)
    try:
        completed = subprocess.run(
            ["./ckb", "run", "--skip-spec-check"],
            cwd=node.ckb_dir,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        combined = f"{completed.stdout}\n{completed.stderr}"
        assert (
            completed.returncode != 0
        ), f"Expected non-zero exit for non-Dummy PoW + IntegrationTest, got 0:\n{combined}"
        assert (
            "Only run integration test on Dummy PoW chain" in combined
        ), f"Missing expected panic message in output:\n{combined[-1000:]}"
    finally:
        shutil.rmtree(node.ckb_dir, ignore_errors=True)


def _connect_and_sync_custom_pair(
    node_a: RunningCustomNode, node_b: RunningCustomNode, timeout: float = 20.0
) -> None:
    """Connect `node_b` to `node_a` and wait until both chain & tx_pool tips match."""
    target_height = node_a.client.get_tip_block_number()
    target_hash = node_a.client.get_tip_header()["hash"]
    node_b.client.add_node(node_a.node.get_peer_id(), node_a.node.get_peer_address())

    def _synced() -> bool:
        if node_b.client.get_tip_block_number() != target_height:
            return False
        if node_b.client.get_tip_header()["hash"] != target_hash:
            return False
        info = node_b.client.tx_pool_info()
        return (
            int(info["tip_number"], 16) == target_height
            and info["tip_hash"] == target_hash
        )

    wait_until(_synced, timeout=timeout, interval=0.05, desc="non-mining pair sync")


def _wait_sync_to_source(
    source: RPCClient, target: RPCClient, timeout: float = 20.0
) -> None:
    """Wait until `target` chain and tx_pool tips catch up to `source`."""
    expected_num = source.get_tip_block_number()
    expected_hash = source.get_tip_header()["hash"]

    def _caught_up() -> bool:
        if target.get_tip_block_number() != expected_num:
            return False
        if target.get_tip_header()["hash"] != expected_hash:
            return False
        info = target.tx_pool_info()
        return (
            int(info["tip_number"], 16) == expected_num
            and info["tip_hash"] == expected_hash
        )

    wait_until(_caught_up, timeout=timeout, interval=0.05, desc="sync to mining node")


@dataclass
class NonMiningPairEnv:
    """Dual-node L2 fixture: Node A has `[block_assembler]`, Node B omits it."""

    mining: RunningCustomNode
    non_mining: RunningCustomNode
    dev_ctx: DevGenesisContext
    utxos: List[InputCell]
    _cursor: int = 0

    def take_utxo(self) -> InputCell:
        """Pop one fresh committed UTXO synced across both nodes."""
        cell = self.utxos[self._cursor]
        self._cursor += 1
        return cell


@pytest.fixture(scope="module", name="non_mining_pair_env")
def fixture_non_mining_pair_env(
    request: pytest.FixtureRequest,
) -> Iterator[NonMiningPairEnv]:
    """L2 dual-node fixture contrasting `mine_mode=true` (A) vs `mine_mode=false` (B)."""
    with ExitStack() as stack:
        node_a = stack.enter_context(
            custom_dev_node(
                CustomNodeSpec(
                    name="pool_v2_mining_a",
                    premine_blocks=5,
                    ckb_overrides={"ckb_rpc_modules": list(_DEFAULT_RPC_MODULES)},
                ),
                request=request,
            )
        )
        node_b = stack.enter_context(
            custom_dev_node(
                CustomNodeSpec(
                    name="pool_v2_non_mining_b",
                    premine_blocks=0,
                    ckb_overrides={"ckb_rpc_modules": list(_DEFAULT_RPC_MODULES)},
                    remove_block_assembler=True,
                ),
                request=request,
            )
        )
        _connect_and_sync_custom_pair(node_a, node_b)
        dev_ctx = discover_dev_context(node_a.client)
        utxos, _ = _split_utxos(node_a.client, dev_ctx, count=8)
        _wait_sync_to_source(node_a.client, node_b.client)
        yield NonMiningPairEnv(
            mining=node_a,
            non_mining=node_b,
            dev_ctx=dev_ctx,
            utxos=utxos,
        )


# TEST-MAP: GT-CFG-12
# TEST-MAP: TPQ-CFG-08
# TEST-MAP: TPO-CFG-10
@pytest.mark.l2_full
@pytest.mark.atomic_ids("GT-CFG-12", "TPQ-CFG-08", "TPO-CFG-10")
def test_non_mining_node_skips_proposed_and_clear_pool_succeeds(
    non_mining_pair_env: NonMiningPairEnv,
) -> None:
    """GT-CFG-12, TPQ-CFG-08, TPO-CFG-10(a): no `[block_assembler]` (`mine_mode=false`).

    Verifies that on non-mining Node B:
    - A proposed transaction remains `"pending"` in `get_transaction` and
      `get_pool_tx_detail_info`, with `tx_pool_info().proposed == "0x0"` and
      `get_raw_tx_pool().proposed == []`, while mining Node A transitions it to `"proposed"`.
    - Once committed in a block, Node B jumps directly `"pending" -> "committed"`
      (`detail.entry_status == "unknown"`).
    - `clear_tx_pool()` on Node B returns `None` and clears its pool cleanly.
    """
    cli_a = non_mining_pair_env.mining.client
    cli_b = non_mining_pair_env.non_mining.client
    _clear_pool_and_wait(cli_a)
    _clear_pool_and_wait(cli_b)

    # Confirm Node B has no block_assembler (`get_block_template` fails with -4)
    assert_jsonrpc_error(
        cli_b.call_full("get_block_template", []), -4, "block_assembler"
    )

    tx_1, hash_1 = _make_secp_tx(
        non_mining_pair_env.dev_ctx, non_mining_pair_env.take_utxo()
    )
    assert cli_a.send_transaction(tx_1, "passthrough") == hash_1
    wait_until(
        lambda: cli_b.get_transaction(hash_1, "0x2", False)["tx_status"]["status"]
        == "pending",
        timeout=15.0,
        interval=0.05,
        desc="tx_1 relayed to non-mining node B",
    )

    # Propose tx_1 on Node A and advance past proposal_window.closest into `proposed`
    mine_tx_to_state(cli_a, hash_1, "proposed")
    _wait_sync_to_source(cli_a, cli_b)

    # Node A (mine_mode=true) must show `proposed`
    assert (
        cli_a.get_transaction(hash_1, "0x2", False)["tx_status"]["status"] == "proposed"
    )
    assert cli_a.get_pool_tx_detail_info(hash_1)["entry_status"] == "proposed"
    assert hash_1 in cli_a.get_raw_tx_pool(False)["proposed"]

    # Node B (mine_mode=false) must stay `pending`, never `gap`/`proposed`
    assert (
        cli_b.get_transaction(hash_1, "0x2", False)["tx_status"]["status"] == "pending"
    )
    info_b = cli_b.tx_pool_info()
    raw_b = cli_b.get_raw_tx_pool(False)
    detail_b = cli_b.get_pool_tx_detail_info(hash_1)
    assert info_b["proposed"] == "0x0"
    assert raw_b["proposed"] == []
    assert hash_1 in raw_b["pending"]
    assert detail_b["entry_status"] == "pending"

    # Commit tx_1 on Node A -> Node B jumps directly pending -> committed / unknown detail
    mine_tx_to_state(cli_a, hash_1, "committed")
    _wait_sync_to_source(cli_a, cli_b)
    assert (
        cli_b.get_transaction(hash_1, "0x2", False)["tx_status"]["status"]
        == "committed"
    )
    assert cli_b.get_pool_tx_detail_info(hash_1)["entry_status"] == "unknown"
    assert cli_b.tx_pool_info()["pending"] == "0x0"
    assert cli_b.tx_pool_info()["proposed"] == "0x0"

    # TPO-CFG-10(a): `clear_tx_pool` on non-mining node B returns None and empties pool
    tx_2, hash_2 = _make_secp_tx(
        non_mining_pair_env.dev_ctx, non_mining_pair_env.take_utxo()
    )
    assert cli_b.send_transaction(tx_2, "passthrough") == hash_2
    assert cli_b.tx_pool_info()["pending"] == "0x1"
    assert assert_jsonrpc_result(cli_b.call_full("clear_tx_pool", [])) is None
    wait_until(
        lambda: cli_b.tx_pool_info()["pending"] == "0x0",
        timeout=10.0,
        interval=0.05,
        desc="non-mining node B cleared",
    )
    assert (
        cli_b.get_transaction(hash_2, "0x2", False)["tx_status"]["status"] == "unknown"
    )
    assert cli_b.tx_pool_ready() is True
    _clear_pool_and_wait(cli_a)


# TEST-MAP: TPO-CFG-10
@pytest.mark.l2_full
@pytest.mark.atomic_ids("TPO-CFG-10")
@pytest.mark.known_ckb_bug("FIND-02")
def test_block_assembler_clear_vs_remove_dirty_template_sentinel(
    non_mining_pair_env: NonMiningPairEnv,
) -> None:
    """TPO-CFG-10(b) (`FIND-02`): `clear_tx_pool` resets template; `remove_transaction` leaks.

    Locks `FIND-02` (`tx-pool/src/process.rs:445-460`): `remove_transaction` does not send
    a template reset/update message to `block_assembler`, leaving stale proposals in
    `get_block_template()` until a subsequent block or tx arrival, whereas `clear_tx_pool`
    sends `BlockAssemblerMessage::Reset` and empties the template immediately.
    """
    cli_a = non_mining_pair_env.mining.client
    _clear_pool_and_wait(cli_a)

    # 1. Stage tx_a, wait for block_assembler to cache its proposal, then remove_transaction
    tx_a, hash_a = _make_secp_tx(
        non_mining_pair_env.dev_ctx, non_mining_pair_env.take_utxo()
    )
    short_a = proposal_short_id(hash_a)
    assert cli_a.send_transaction(tx_a, "passthrough") == hash_a
    wait_until(
        lambda: short_a in cli_a.get_block_template()["proposals"],
        timeout=10.0,
        interval=0.05,
        desc="block template includes tx_a proposal",
    )
    assert cli_a.remove_transaction(hash_a) is True
    assert hash_a not in cli_a.get_raw_tx_pool(False)["pending"]
    dirty_tpl = cli_a.get_block_template()
    assert short_a in dirty_tpl["proposals"], (
        "FIND-02 sentinel: remove_transaction unexpectedly refreshed block template "
        "(if fixed upstream, flip this assertion)"
    )

    # 2. Stage tx_b, wait for proposal in template, then clear_tx_pool -> immediate Reset
    tx_b, hash_b = _make_secp_tx(
        non_mining_pair_env.dev_ctx, non_mining_pair_env.take_utxo()
    )
    short_b = proposal_short_id(hash_b)
    assert cli_a.send_transaction(tx_b, "passthrough") == hash_b
    wait_until(
        lambda: short_b in cli_a.get_block_template()["proposals"],
        timeout=10.0,
        interval=0.05,
        desc="block template includes tx_b proposal",
    )
    assert cli_a.clear_tx_pool() is None
    # `BlockAssemblerMessage::Reset` is delivered asynchronously via channel
    wait_until(
        lambda: cli_a.get_block_template()["proposals"] == []
        and cli_a.get_block_template()["transactions"] == [],
        timeout=5.0,
        interval=0.05,
        desc="block template reset after clear_tx_pool",
    )


def _wait_freezer_completed(log_path: Path, block_num: int) -> None:
    """Wait until `log_path` records Freezer append for `block_num` and completion."""
    append_marker = f"Freezer block append {block_num}"

    def _frozen() -> bool:
        text = log_path.read_text(encoding="utf-8", errors="ignore")
        return append_marker in text and "Freezer completed" in text

    wait_until(
        _frozen,
        timeout=90.0,
        interval=0.5,
        desc=f"Freezer append & completion for block #{block_num}",
    )


def _capture_committed_pair(
    client: RPCClient, tx_hash: str, cellbase_hash: str, est_cycles: int
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Verify and return `(normal_triplet, cellbase_triplet)` for a committed block."""
    normal = assert_tx_verbosity_triplet(
        client,
        tx_hash,
        ExpectedTxState(status="committed", cycles=est_cycles),
        only_committed=False,
    )
    cellbase = assert_tx_verbosity_triplet(
        client,
        cellbase_hash,
        ExpectedTxState(status="committed", is_cellbase=True),
        only_committed=False,
    )
    return normal, cellbase


# TEST-MAP: GT-CFG-13
@pytest.mark.l2_full
@pytest.mark.atomic_ids("GT-CFG-13")
def test_freezer_enabled_get_transaction_consistency(
    request: pytest.FixtureRequest,
) -> None:
    """GT-CFG-13: `store.freezer_enable=true` frozen block `get_transaction` parity.

    Uses `genesis_epoch_length = 1` and `epoch_duration_target = 8` so advancing 6 short
    epochs creates a lightweight chain (~60 blocks), then waits for the background
    Freezer tick to freeze and prune the early committed block from RocksDB before
    verifying `get_transaction(verbosity=0/1/2, only_committed=False/True)` parity for
    both a normal transaction and the block cellbase.
    """
    spec = CustomNodeSpec(
        name="pool_v2_freezer",
        premine_blocks=2,
        ckb_overrides={
            "ckb_rpc_modules": list(_DEFAULT_RPC_MODULES),
            "ckb_logger_filter": "info,ckb_freezer=trace,ckb_shared=trace",
            "ckb_store_freezer_enable": "true",
            "ckb_store_block_tx_hashes_cache_size": "0",
            "ckb_store_block_uncles_cache_size": "0",
        },
        dev_toml_replacements=(
            ("genesis_epoch_length = 1000", "genesis_epoch_length = 1"),
            ("epoch_duration_target = 14400", "epoch_duration_target = 8"),
        ),
    )
    with custom_dev_node(spec, request=request) as running:
        client = running.client
        dev_ctx = discover_dev_context(client)

        tx_dict, tx_hash = _make_secp_tx(dev_ctx, dev_ctx.account1_cell)
        est_cycles = int(client.estimate_cycles(tx_dict)["cycles"], 16)
        assert client.send_transaction(tx_dict, "passthrough") == tx_hash
        committed = mine_tx_to_state(client, tx_hash, "committed")
        block_num = int(committed["tx_status"]["block_number"], 16)
        block_hash = assert_wire_h256(
            committed["tx_status"]["block_hash"], "frozen_block_hash"
        )
        cellbase_hash = client.get_block(block_hash, "0x2", False)["transactions"][0][
            "hash"
        ]

        pre_pair = _capture_committed_pair(client, tx_hash, cellbase_hash, est_cycles)
        client.generate_epochs("0x6")
        wait_tx_pool_synced(client)
        assert client.get_blockchain_info()["is_initial_block_download"] is False

        _wait_freezer_completed(running.log_path, block_num)
        post_pair = _capture_committed_pair(client, tx_hash, cellbase_hash, est_cycles)
        assert post_pair == pre_pair
        TxPoolAsserter(client).assert_inv_chain_02_block_cycles(
            block_hash, expected_tx_hash=tx_hash
        )


# TEST-MAP: GT-CFG-02
# TEST-MAP: STX-CFG-02
# TEST-MAP: TPQ-CFG-02
# TEST-MAP: TPO-CFG-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-CFG-02", "STX-CFG-02", "TPQ-CFG-02", "TPO-CFG-04")
def test_deprecated_rpc_enabled_counterpart_parity(
    request: pytest.FixtureRequest,
) -> None:
    """Counterpart verification with `rpc.enable_deprecated_rpc = true` across all 4 groups."""
    spec = CustomNodeSpec(
        name="pool_v2_deprecated_true",
        premine_blocks=2,
        ckb_overrides={
            "ckb_rpc_modules": list(_DEFAULT_RPC_MODULES),
            "ckb_rpc_enable_deprecated_rpc": "true",
        },
    )
    with custom_dev_node(spec, request=request) as running:
        client = running.client
        dev_ctx = discover_dev_context(client)
        tx_dict, tx_hash = _make_secp_tx(dev_ctx, dev_ctx.account1_cell)

        # STX-CFG-02: send_transaction works with enable_deprecated_rpc=true
        assert (
            assert_jsonrpc_result(
                client.call_full("send_transaction", [tx_dict, "passthrough"])
            )
            == tx_hash
        )
        # GT-CFG-02: get_transaction works with enable_deprecated_rpc=true
        tx_view = assert_jsonrpc_result(
            client.call_full("get_transaction", [tx_hash, "0x2", False])
        )
        assert tx_view["tx_status"]["status"] == "pending"

        # TPQ-CFG-02: all 3 pool query RPCs work with enable_deprecated_rpc=true
        pool_info = assert_tx_pool_info_schema(
            assert_jsonrpc_result(client.call_full("tx_pool_info", []))
        )
        assert int(pool_info["pending"], 16) == 1
        raw_pool = assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True]))
        assert tx_hash in raw_pool["pending"]
        detail = assert_pool_tx_detail_schema(
            assert_jsonrpc_result(
                client.call_full("get_pool_tx_detail_info", [tx_hash])
            )
        )
        assert detail["entry_status"] == "pending"

        # TPO-CFG-04: deprecated aliases (`get_fee_rate_statics`, `dry_run_transaction`)
        # match canonical counterparts under enable_deprecated_rpc=true
        resp_statics = client.call_full("get_fee_rate_statics", [])
        resp_statistics = client.call_full("get_fee_rate_statistics", [])
        assert "error" not in resp_statics and "result" in resp_statics
        assert "error" not in resp_statistics and "result" in resp_statistics
        assert assert_jsonrpc_result(resp_statics) == assert_jsonrpc_result(
            resp_statistics
        )
        est_cycles = assert_jsonrpc_result(
            client.call_full("estimate_cycles", [tx_dict])
        )
        dry_cycles = assert_jsonrpc_result(
            client.call_full("dry_run_transaction", [tx_dict])
        )
        assert assert_wire_hex_uint(dry_cycles["cycles"], "dry_cycles") == int(
            est_cycles["cycles"], 16
        )


_FEE_ESTIMATOR_MIN_RATE = 1_000
_FEE_ESTIMATOR_MAX_BUCKET_RATE = 2_000_000
_FEE_ESTIMATOR_HIGH_FEE = 10_000_000_000_000
_FEE_ESTIMATOR_MODES = (
    "no_priority",
    "low_priority",
    "medium_priority",
    "high_priority",
)


def _assert_bounded_fee_rate(
    client: RPCClient,
    params: Sequence[Any],
    label: str,
) -> int:
    resp = client.call_full("estimate_fee_rate", list(params))
    raw_rate = assert_jsonrpc_result(resp)
    value = assert_wire_hex_uint(raw_rate, f"estimate_fee_rate[{label}]")
    assert _FEE_ESTIMATOR_MIN_RATE <= value <= _FEE_ESTIMATOR_MAX_BUCKET_RATE, (
        f"[{label}] fee_rate {value} outside "
        f"[{_FEE_ESTIMATOR_MIN_RATE}, {_FEE_ESTIMATOR_MAX_BUCKET_RATE}]"
    )
    return value


def _submit_high_fee_estimator_tx(
    client: RPCClient, dev_ctx: DevGenesisContext
) -> Tuple[str, Dict[str, Any]]:
    """Fund a dedicated UTXO and admit a tx whose fee rate exceeds MAX_BUCKET_FEE_RATE."""
    lock = dict(dev_ctx.account1_cell.lock)
    fund_cap = 360_000 * SHANNON_PER_CKB
    fund_fee = 10_000
    fund_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=fund_fee,
            outputs=[
                OutputSpec(fund_cap, lock),
                OutputSpec(dev_ctx.account1_cell.capacity - fund_cap - fund_fee, lock),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    fund_hash = client.send_transaction(fund_tx, "passthrough")
    mine_tx_to_state(client, fund_hash, "committed")

    high_fee_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[make_output_cell_input(fund_tx, 0)],
            fee=_FEE_ESTIMATOR_HIGH_FEE,
            outputs=[OutputSpec(fund_cap - _FEE_ESTIMATOR_HIGH_FEE, lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    high_fee_hash = client.send_transaction(high_fee_tx, "passthrough")
    assert high_fee_hash == calc_tx_hash(high_fee_tx)

    raw_pool = client.get_raw_tx_pool(True)
    assert high_fee_hash in raw_pool["pending"]
    entry = raw_pool["pending"][high_fee_hash]
    assert int(entry["fee"], 16) == _FEE_ESTIMATOR_HIGH_FEE
    weight_upper = max(int(entry["size"], 16), int(entry["cycles"], 16))
    assert (
        _FEE_ESTIMATOR_HIGH_FEE * 1_000 // weight_upper > _FEE_ESTIMATOR_MAX_BUCKET_RATE
    )
    assert client.tx_pool_info()["verify_queue_size"] == "0x0"
    return high_fee_hash, entry


# TEST-MAP: CFG-CFG-09
@pytest.mark.atomic_ids("CFG-CFG-09")
@pytest.mark.l0_smoke
def test_l0_estimate_fee_rate_high_fee_bounds_stability_and_priorities(
    request: pytest.FixtureRequest,
) -> None:
    """1. 在高费率待处理交易下分别验证各优先级和回退开关。
    2. 重复估算，核对结果稳定且链尖、待处理项和验证队列未变。
    3. 交易上链后再检查估算与池状态。
    """
    # 1. 在高费率待处理交易下分别验证各优先级和回退开关。
    spec = CustomNodeSpec(
        name="pool_v2_fee_estimator_behavior",
        premine_blocks=15,
        ckb_overrides={
            "ckb_rpc_modules": list(_DEFAULT_RPC_MODULES),
            "ckb_fee_estimator_algorithm": "WeightUnitsFlow",
        },
    )
    with custom_dev_node(spec, request=request) as running:
        client = running.client
        high_fee_hash, entry = _submit_high_fee_estimator_tx(
            client, discover_dev_context(client)
        )

        # Verify priority target behavior on WeightUnitsFlow (enable_fallback=False vs True):
        # At ~18 blocks post-boot, `high_priority` (requires 2 * 5 = 10 blocks) succeeds
        # without fallback, whereas longer targets (42 / 128 / 256 blocks) reject with
        # `lack of empirical data` unless `enable_fallback=True`.
        tip_hash_before = client.get_tip_header()["hash"]
        _assert_bounded_fee_rate(
            client, ["high_priority", False], "high_priority/no_fb"
        )
        for longer_mode in ("no_priority", "low_priority", "medium_priority"):
            assert_jsonrpc_error(
                client.call_full("estimate_fee_rate", [longer_mode, False]),
                -1,
                "lack of empirical data",
            )
        rates_with_fb = [
            _assert_bounded_fee_rate(client, [mode, True], f"{mode}/fb")
            for mode in _FEE_ESTIMATOR_MODES
        ]
        assert rates_with_fb == sorted(rates_with_fb)
        _assert_bounded_fee_rate(client, ["medium_priority"], "default_fallback")
        _assert_bounded_fee_rate(client, [], "default_omitted")
        _assert_bounded_fee_rate(client, [None, None], "default_nulls")
        assert_jsonrpc_error(
            client.call_full("estimate_fee_rate", ["invalid_priority", False]),
            -32602,
        )

        # Repeated-call determinism and strict non-mutation of tip and pending tx.

        # 2. 重复估算，核对结果稳定且链尖、待处理项和验证队列未变。
        repeated = [
            assert_wire_hex_uint(
                client.estimate_fee_rate("high_priority", False),
                f"repeated_{idx}",
            )
            for idx in range(5)
        ]
        assert len(set(repeated)) == 1
        assert _FEE_ESTIMATOR_MIN_RATE <= repeated[0] <= _FEE_ESTIMATOR_MAX_BUCKET_RATE
        assert client.get_tip_header()["hash"] == tip_hash_before
        assert client.get_raw_tx_pool(True)["pending"][high_fee_hash] == entry
        assert client.tx_pool_info()["verify_queue_size"] == "0x0"
        assert_pool_snapshot_consistent(client)

        # Commit the high-fee tx and verify estimator stays healthy post-commit.

        # 3. 交易上链后再检查估算与池状态。
        committed = mine_tx_to_state(client, high_fee_hash, "committed")
        assert committed["tx_status"]["status"] == "committed"
        pool_post_commit = client.get_raw_tx_pool(True)
        assert high_fee_hash not in pool_post_commit["pending"]
        assert high_fee_hash not in pool_post_commit["proposed"]
        _assert_bounded_fee_rate(client, ["high_priority", False], "post_commit_high")
        _assert_bounded_fee_rate(client, ["medium_priority", True], "post_commit_med")
