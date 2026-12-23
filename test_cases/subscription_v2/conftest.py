"""Shared lightweight fixtures for Domain 5 (Subscription: WS / TCP) v2 tests.

Builds directly on `framework.light_fixture.LightDevNode` to provide:
- `sub_golden_node`: module-scoped single dev node with HTTP + WS + TCP enabled,
  full Subscription/Chain/Pool/Miner/IntegrationTest/Debug modules, 15 pre-mined
  blocks, dynamic zero-conflict ports, and `info`-level logger for `log` Topic.
- `sub_dual_nodes`: module-scoped pair of connected HTTP + WS + TCP dev nodes
  synced to 15 blocks for controlled Reorg subscription tests.
- `sub_custom_node_factory`: isolated custom node factory supporting port/module
  toggles, `[notify]`, `[logger]` / `[logger.extra.*]`, `CKB_LOG` env overrides,
  and `[block_assembler]` removal, with guaranteed zero-leak cleanup.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import socket
import subprocess
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
import requests

from framework.helper.miner import make_tip_height_number, wait_for_indexer
from framework.helper.tx_pool_builder import wait_until
from framework.light_fixture import (
    ChildProcessExitedError,
    DEFAULT_PREMINE_BLOCKS,
    LightDevNode,
    LightNodeOptions,
    PortInUseError,
    find_free_port,
    is_port_in_use,
    wait_rpc_ready,
)
from framework.rpc import RPCClient
from framework.subscription_asserter import SubscriptionAsserter
from framework.subscription_client import (
    TcpSubscriptionClient,
    WsClientOptions,
    WsSubscriptionClient,
)
from framework.test_node import CkbNode

DEFAULT_SUB_MODULES: Tuple[str, ...] = (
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


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}: {value!r}")


def _render_toml_table(table_name: str, mapping: Dict[str, Any]) -> str:
    lines = [f"\n[{table_name}]"]
    for key, val in mapping.items():
        lines.append(f"{key} = {_format_toml_value(val)}")
    return "\n".join(lines) + "\n"


def _strip_block_assembler_section(toml_path: Path) -> None:
    lines = toml_path.read_text(encoding="utf-8").splitlines(keepends=True)
    filtered: List[str] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if stripped == "[block_assembler]":
            skipping = True
            continue
        if skipping and stripped.startswith("[") and not stripped.startswith("#"):
            skipping = False
        if not skipping:
            filtered.append(line)
    toml_path.write_text("".join(filtered), encoding="utf-8")


def _read_log_tail(log_path: Path, max_chars: int = 2000) -> str:
    if not log_path.is_file():
        return "<node.log not created>"
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    return text[-max_chars:] if len(text) > max_chars else text


def _allocate_distinct_port(used_ports: set, host: str = "127.0.0.1") -> int:
    while True:
        port = find_free_port(host)
        if port not in used_ports:
            used_ports.add(port)
            return port


def _probe_ws_ready(host: str, port: int) -> bool:
    try:
        resp = requests.get(f"http://{host}:{port}/ping", timeout=0.5)
        return resp.status_code == 200 and resp.text.strip() == "pong"
    except requests.RequestException:
        return False


def _probe_tcp_ready(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


@dataclass(frozen=True)
class SubNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Configuration spec for launching a Domain 5 subscription-capable dev node."""

    name: str = "sub_dev"
    premine_blocks: int = DEFAULT_PREMINE_BLOCKS
    enable_ws: bool = True
    enable_tcp: bool = True
    ws_port: Optional[int] = None
    tcp_port: Optional[int] = None
    rpc_port: Optional[int] = None
    p2p_port: Optional[int] = None
    wait_ws: Optional[bool] = None
    wait_tcp: Optional[bool] = None
    modules: Optional[Sequence[str]] = None
    logger: Optional[Dict[str, Any]] = None
    notify: Optional[Dict[str, Any]] = None
    ckb_config_overrides: Dict[str, Any] = field(default_factory=dict)
    env_overrides: Dict[str, Optional[str]] = field(default_factory=dict)
    remove_block_assembler: bool = False
    extra_toml: str = ""
    wait_indexer: bool = True
    ready_timeout: float = 20.0


@dataclass(frozen=True)
class SubNodeHandle:  # pylint: disable=too-many-instance-attributes
    """Handle to a running Domain 5 CKB node with HTTP, WS, and TCP helpers."""

    node: CkbNode
    client: RPCClient
    rpc_host: str
    rpc_port: int
    p2p_port: int
    ws_port: Optional[int]
    tcp_port: Optional[int]
    log_path: Path

    @property
    def rpc_url(self) -> str:
        """HTTP JSON-RPC base URL."""
        return self.node.rpcUrl

    @property
    def ws_url(self) -> Optional[str]:
        """WebSocket endpoint URL when WS is enabled."""
        if self.ws_port is None:
            return None
        return f"ws://{self.rpc_host}:{self.ws_port}"

    @property
    def ckb_dir(self) -> str:
        """Working directory of this isolated CKB node."""
        return self.node.ckb_dir

    @property
    def ckb_toml_path(self) -> str:
        """Rendered `ckb.toml` file path."""
        return self.node.ckb_toml_path

    def getClient(self) -> RPCClient:  # pylint: disable=invalid-name
        """Return HTTP RPC client (compatible with `CkbNode.getClient()`)."""
        return self.client

    def open_ws(
        self,
        timeout: float = 10.0,
        options: Optional[WsClientOptions] = None,
    ) -> WsSubscriptionClient:
        """Open a duplex `WsSubscriptionClient` connected to this node."""
        if self.ws_port is None:
            raise RuntimeError(f"WS listener is not enabled on node {self.rpc_url}")
        return WsSubscriptionClient(
            self.rpc_host, self.ws_port, timeout=timeout, options=options
        )

    def open_tcp(self, timeout: float = 10.0) -> TcpSubscriptionClient:
        """Open a duplex `TcpSubscriptionClient` connected to this node."""
        if self.tcp_port is None:
            raise RuntimeError(f"TCP listener is not enabled on node {self.rpc_url}")
        return TcpSubscriptionClient(self.rpc_host, self.tcp_port, timeout=timeout)


def _build_base_overrides(spec: SubNodeSpec) -> Dict[str, Any]:
    overrides = dict(spec.ckb_config_overrides)
    if spec.modules is not None:
        overrides["ckb_rpc_modules"] = list(spec.modules)
    elif "ckb_rpc_modules" not in overrides:
        overrides["ckb_rpc_modules"] = list(DEFAULT_SUB_MODULES)

    logger_cfg = spec.logger or {}
    overrides.setdefault("ckb_logger_filter", logger_cfg.get("filter", "info"))
    for src_key, tpl_key, default_bool in (
        ("color", "ckb_logger_color", True),
        ("log_to_file", "ckb_logger_log_to_file", True),
        ("log_to_stdout", "ckb_logger_log_to_stdout", True),
    ):
        if tpl_key not in overrides:
            val = logger_cfg.get(src_key, default_bool)
            overrides[tpl_key] = (
                ("true" if val else "false") if isinstance(val, bool) else str(val)
            )
    return overrides


class _ManagedSubDevNode(LightDevNode):
    """`LightDevNode` extension adding WS/TCP ports, `[notify]`, `[logger]`, and env."""

    def __init__(self, spec: SubNodeSpec) -> None:
        self.spec = spec
        self.ws_port: Optional[int] = None
        self.tcp_port: Optional[int] = None
        base_overrides = _build_base_overrides(spec)
        options = LightNodeOptions(
            name=spec.name,
            premine_blocks=spec.premine_blocks,
            ckb_config_overrides=base_overrides,
            rpc_port=spec.rpc_port,
            p2p_port=spec.p2p_port,
            wait_indexer=spec.wait_indexer,
            ready_timeout=spec.ready_timeout,
        )
        super().__init__(options=options)
        self._dynamic_ports = (
            self._dynamic_ports and spec.ws_port is None and spec.tcp_port is None
        )

    def _effective_wait_ws(self) -> bool:
        if self.ws_port is None:
            return False
        return self.spec.enable_ws if self.spec.wait_ws is None else self.spec.wait_ws

    def _effective_wait_tcp(self) -> bool:
        if self.tcp_port is None:
            return False
        return (
            self.spec.enable_tcp if self.spec.wait_tcp is None else self.spec.wait_tcp
        )

    def _init_node_instance(self) -> None:
        super()._init_node_instance()
        used = {self.rpc_port, self.p2p_port}

        if self.spec.enable_ws or self.spec.ws_port is not None:
            self.ws_port = (
                self.spec.ws_port
                if self.spec.ws_port is not None
                else _allocate_distinct_port(used, self.rpc_host)
            )
            used.add(self.ws_port)
            self._overrides["ckb_ws_listen_address"] = f"{self.rpc_host}:{self.ws_port}"
        else:
            self.ws_port = None
            self._overrides.pop("ckb_ws_listen_address", None)

        if self.spec.enable_tcp or self.spec.tcp_port is not None:
            self.tcp_port = (
                self.spec.tcp_port
                if self.spec.tcp_port is not None
                else _allocate_distinct_port(used, self.rpc_host)
            )
            used.add(self.tcp_port)
            self._overrides["ckb_tcp_listen_address"] = (
                f"{self.rpc_host}:{self.tcp_port}"
            )
        else:
            self.tcp_port = None
            self._overrides.pop("ckb_tcp_listen_address", None)

    def _assert_ports_available(self) -> None:
        super()._assert_ports_available()
        if (
            self.ws_port is not None
            and self._effective_wait_ws()
            and is_port_in_use(self.ws_port, self.rpc_host)
        ):
            raise PortInUseError(
                f"Target WS port {self.rpc_host}:{self.ws_port} is already in use"
            )
        if (
            self.tcp_port is not None
            and self._effective_wait_tcp()
            and is_port_in_use(self.tcp_port, self.rpc_host)
        ):
            raise PortInUseError(
                f"Target TCP port {self.rpc_host}:{self.tcp_port} is already in use"
            )

    def _mutate_rendered_toml(self) -> None:
        assert self.node is not None
        toml_path = Path(self.node.ckb_toml_path)
        if self.spec.remove_block_assembler:
            _strip_block_assembler_section(toml_path)

        append_chunks: List[str] = []
        if self.spec.notify:
            append_chunks.append(_render_toml_table("notify", self.spec.notify))

        extra_loggers = (self.spec.logger or {}).get("extra")
        if isinstance(extra_loggers, dict):
            for extra_name, extra_cfg in extra_loggers.items():
                if isinstance(extra_cfg, dict):
                    append_chunks.append(
                        _render_toml_table(f"logger.extra.{extra_name}", extra_cfg)
                    )

        if self.spec.extra_toml:
            append_chunks.append("\n" + self.spec.extra_toml.lstrip("\n"))

        if append_chunks:
            with open(toml_path, "a", encoding="utf-8") as handle:
                handle.write("".join(append_chunks))

    def _build_child_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        # Strip ambient CKB_LOG so [logger].filter in ckb.toml is deterministic.
        env.pop("CKB_LOG", None)
        for key, val in self.spec.env_overrides.items():
            if val is None:
                env.pop(key, None)
            else:
                env[key] = str(val)
        return env

    def _wait_ws_tcp_ready(self, log_path: Path) -> None:
        need_ws = self._effective_wait_ws()
        need_tcp = self._effective_wait_tcp()
        if not need_ws and not need_tcp:
            return

        def _ready() -> bool:
            if self._process is not None and self._process.poll() is not None:
                raise ChildProcessExitedError(
                    self._process.returncode, _read_log_tail(log_path)
                )
            ws_ok = not need_ws or (
                self.ws_port is not None
                and _probe_ws_ready(self.rpc_host, self.ws_port)
            )
            tcp_ok = not need_tcp or (
                self.tcp_port is not None
                and _probe_tcp_ready(self.rpc_host, self.tcp_port)
            )
            return ws_ok and tcp_ok

        wait_until(
            _ready,
            timeout=self.options.ready_timeout,
            interval=0.05,
            desc=f"WS/TCP listeners ready (ws={self.ws_port}, tcp={self.tcp_port})",
        )

    def _start_once(self) -> CkbNode:
        assert self.node is not None
        self._assert_ports_available()
        os.makedirs(self.node.ckb_dir, exist_ok=False)
        self._owns_node_dir = True
        self.node.prepare(other_ckb_config=dict(self._overrides))
        self._mutate_rendered_toml()

        log_path = Path(self.node.ckb_dir) / "node.log"
        # pylint: disable=consider-using-with
        self._log_file = open(log_path, "wb")
        self._process = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=self.node.ckb_dir,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            env=self._build_child_env(),
        )
        self.node.ckb_pid = self._process.pid

        wait_rpc_ready(
            self.node,
            timeout=self.options.ready_timeout,
            process=self._process,
            expected_p2p_port=self.p2p_port,
        )
        self._wait_ws_tcp_ready(log_path)

        if self.options.premine_blocks > 0:
            make_tip_height_number(self.node, self.options.premine_blocks)
        if self.options.wait_indexer:
            wait_for_indexer(
                self.node,
                self.options.premine_blocks,
                timeout=self.options.ready_timeout,
            )
        return self.node

    def make_handle(self) -> SubNodeHandle:
        """Build a `SubNodeHandle` for this started node."""
        assert self.node is not None
        return SubNodeHandle(
            node=self.node,
            client=_SubRpcClient(self.node.getClient().url),
            rpc_host=self.rpc_host,
            rpc_port=self.rpc_port,
            p2p_port=self.p2p_port,
            ws_port=self.ws_port,
            tcp_port=self.tcp_port,
            log_path=Path(self.node.ckb_dir) / "node.log",
        )


def _request_failed(request: Any, initial_failed: int) -> bool:
    if request is None:
        return False
    session = getattr(request, "session", None)
    if session is not None and getattr(session, "testsfailed", 0) > initial_failed:
        return True
    node = getattr(request, "node", None)
    for phase in ("rep_setup", "rep_call", "rep_teardown"):
        rep = getattr(node, phase, None)
        if rep is not None and getattr(rep, "failed", False):
            return True
    return False


@contextmanager
def managed_sub_node(
    spec: Optional[SubNodeSpec] = None,
    keep_logs_on_error: bool = True,
    request: Any = None,
) -> Iterator[SubNodeHandle]:
    """Context manager launching an isolated subscription-enabled CKB dev node."""
    managed = _ManagedSubDevNode(spec or SubNodeSpec())
    initial_failed = (
        getattr(getattr(request, "session", None), "testsfailed", 0)
        if request is not None
        else 0
    )
    failed = False
    try:
        managed.start(keep_logs_on_error=keep_logs_on_error)
        yield managed.make_handle()
    except BaseException:
        failed = True
        raise
    finally:
        should_save = keep_logs_on_error and (
            failed or _request_failed(request, initial_failed)
        )
        managed.stop(save_logs=should_save, clean=True)


class _SubRpcClient(RPCClient):
    """`RPCClient` subclass ensuring `generate_block()` never hits a stale tx-pool template."""

    def generate_block(self) -> str:
        return generate_distinct_blocks(self, 1)[0]


def _is_rpc_module_disabled(resp: Dict[str, Any]) -> bool:
    """Return True when a JSON-RPC response reports `-4` (`RPCModuleIsDisabled`)."""
    err = resp.get("error")
    return isinstance(err, dict) and err.get("code") == -4


def generate_distinct_blocks(
    client: RPCClient,
    count: int = 1,
    timeout: float = 10.0,
) -> List[str]:
    """Mine `count` strictly sequential tip blocks without stale-template duplicates.

    When the `Pool` RPC module is disabled (`-4 RPCModuleIsDisabled`), falls back to
    calling `generate_block` directly without requiring `tx_pool_info`.
    """
    if _is_rpc_module_disabled(client.call_full("tx_pool_info", [])):
        return [client.call("generate_block", [], verbose=False) for _ in range(count)]

    tip_header = client.call("get_tip_header", [None], verbose=False)
    target_height = int(tip_header["number"], 16)
    tip_hash = tip_header["hash"]
    wait_until(
        lambda: client.call("tx_pool_info", [], verbose=False)["tip_hash"] == tip_hash,
        timeout=timeout,
        interval=0.005,
        desc=f"tx_pool tip sync before mining #{target_height + 1}",
    )
    hashes: List[str] = []
    seen = {tip_hash}
    for _ in range(count):
        target_height += 1
        blk_hash = client.call("generate_block", [], verbose=False)
        wait_until(
            lambda h=blk_hash, n=target_height: (
                client.call("tx_pool_info", [], verbose=False)["tip_hash"] == h
                and int(client.call("get_tip_block_number", [], verbose=False), 16) >= n
            ),
            timeout=timeout,
            interval=0.005,
            desc=f"distinct block #{target_height} ({blk_hash}) tx_pool sync",
        )
        assert blk_hash not in seen, f"Duplicate block hash generated: {blk_hash}"
        seen.add(blk_hash)
        hashes.append(blk_hash)
    return hashes


def connect_and_sync_sub_pair(
    source: SubNodeHandle,
    target: SubNodeHandle,
    wait_indexer: bool = True,
    timeout: float = 20.0,
) -> None:
    """Connect `target` to `source` via P2P and wait until chain/pool/indexer sync."""
    target_height = source.client.get_tip_block_number()
    target_hash = source.client.get_tip_header()["hash"]
    target.client.add_node(source.node.get_peer_id(), source.node.get_peer_address())

    def _is_synced() -> bool:
        if target.client.get_tip_block_number() != target_height:
            return False
        if target.client.get_tip_header()["hash"] != target_hash:
            return False
        pool_info = target.client.tx_pool_info()
        if (
            int(pool_info["tip_number"], 16) != target_height
            or pool_info["tip_hash"] != target_hash
        ):
            return False
        if wait_indexer:
            idx_tip = target.client.get_indexer_tip()
            if idx_tip is None or int(idx_tip["block_number"], 16) < target_height:
                return False
        return True

    wait_until(
        _is_synced,
        timeout=timeout,
        interval=0.1,
        desc=f"sub pair sync to height {target_height}",
    )


@pytest.fixture(scope="module", name="sub_golden_node")
def fixture_sub_golden_node(
    request: pytest.FixtureRequest,
) -> Iterator[SubNodeHandle]:
    """Module-scoped 15-block warm dev node with HTTP + WS + TCP and `info` logger."""
    spec = SubNodeSpec(
        name="sub_golden",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        enable_ws=True,
        enable_tcp=True,
        wait_indexer=True,
    )
    with managed_sub_node(
        spec=spec, keep_logs_on_error=True, request=request
    ) as handle:
        yield handle


@pytest.fixture(scope="module", name="sub_dual_nodes")
def fixture_sub_dual_nodes(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[SubNodeHandle, SubNodeHandle]]:
    """Module-scoped pair of connected HTTP + WS + TCP dev nodes synced to 15 blocks."""
    with ExitStack() as stack:
        node_a = stack.enter_context(
            managed_sub_node(
                spec=SubNodeSpec(
                    name="sub_dual_a",
                    premine_blocks=DEFAULT_PREMINE_BLOCKS,
                    enable_ws=True,
                    enable_tcp=True,
                    wait_indexer=True,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        node_b = stack.enter_context(
            managed_sub_node(
                spec=SubNodeSpec(
                    name="sub_dual_b",
                    premine_blocks=0,
                    enable_ws=True,
                    enable_tcp=True,
                    wait_indexer=True,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_and_sync_sub_pair(node_a, node_b, wait_indexer=True)
        yield (node_a, node_b)


@pytest.fixture(name="sub_custom_node_factory")
def fixture_sub_custom_node_factory(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[..., SubNodeHandle]]:
    """Factory fixture spawning custom-configured isolated nodes with auto cleanup."""
    with ExitStack() as stack:

        def _spawn(
            spec: Optional[SubNodeSpec] = None,
            **kwargs: Any,
        ) -> SubNodeHandle:
            if spec is not None and kwargs:
                raise ValueError("Pass either `spec` or keyword arguments, not both")
            effective_spec = (
                spec
                if spec is not None
                else SubNodeSpec(
                    name=kwargs.pop("name", "sub_custom"),
                    premine_blocks=kwargs.pop("premine_blocks", 0),
                    wait_indexer=kwargs.pop("wait_indexer", False),
                    **kwargs,
                )
            )
            return stack.enter_context(
                managed_sub_node(
                    spec=effective_spec,
                    keep_logs_on_error=True,
                    request=request,
                )
            )

        yield _spawn


@pytest.fixture(scope="module", name="sub_asserter")
def fixture_sub_asserter(sub_golden_node: SubNodeHandle) -> SubscriptionAsserter:
    """Domain 5 multi-view reconciler bound to `sub_golden_node`."""
    return SubscriptionAsserter(sub_golden_node.client)
