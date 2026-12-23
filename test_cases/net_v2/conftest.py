"""Shared lightweight multi-node fixtures & deadline pollers for Domain 4 (NET).

Builds on `framework.light_fixture.LightDevNode` and `framework.net_asserter` to
provide zero-block single-node, dual-node, and custom multi-node cluster fixtures
with dynamic ports, custom `[network]`/`[rpc]`/chain-spec support, zero bare
`time.sleep()` calls, automatic failure log archiving, and leak-free cleanup.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
)
import uuid

import pytest
import requests
import toml

from framework.helper.miner import make_tip_height_number
from framework.light_fixture import (
    ChildProcessExitedError,
    LightDevNode,
    LightNodeOptions,
    resolve_config_path,
    wait_rpc_ready,
)
from framework.net_asserter import (
    NetAsserter,
    assert_cidr_or_ip,
    select_dialable_p2p_address,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.util import get_project_root

T = TypeVar("T")

_STRING_BOOL_OVERRIDE_KEYS = frozenset(
    {
        "ckb_logger_color",
        "ckb_logger_log_to_file",
        "ckb_logger_log_to_stdout",
        "ckb_network_whitelist_only",
        "ckb_network_upnp",
        "ckb_network_discovery_local_address",
        "ckb_network_bootnode_mode",
        "ckb_network_reuse_tcp_with_ws",
        "ckb_rpc_reject_ill_transactions",
        "ckb_rpc_enable_deprecated_rpc",
    }
)
_TCP_PORT_RE = re.compile(r"/tcp/([1-9][0-9]{0,4})(?:/|\Z)")
_TRANSIENT_RPC_ERROR: Any = object()
_MAX_PROBE_HTTP_TIMEOUT = 0.5

__all__ = [
    "ManagedNetNode",
    "NetDualNodes",
    "NetNodeFactory",
    "NetNodeSpec",
    "connect_pair",
    "disconnect_pair",
    "mine_blocks",
    "wait_banned_contains",
    "wait_banned_count",
    "wait_peer_absent",
    "wait_peer_count",
    "wait_peer_ping_rtt",
    "wait_peer_present",
    "wait_sync_tip",
    "wait_until",
]


def wait_until(
    predicate: Callable[[], T],
    timeout: float = 15.0,
    interval: float = 0.05,
    desc: str = "condition",
) -> T:
    """Poll `predicate` with strict monotonic deadline without bare `time.sleep()`."""
    assert timeout >= 0, f"timeout must be non-negative, got {timeout!r}"
    deadline = time.monotonic() + timeout
    waiter = threading.Event()
    last_value: Any = None
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Timed out ({timeout:.2f}s) waiting for {desc}: {last_value!r}"
            )
        last_value = predicate()
        now = time.monotonic()
        if last_value:
            if now > deadline:
                raise TimeoutError(
                    f"Timed out ({timeout:.2f}s) waiting for {desc} "
                    f"(satisfied after deadline): {last_value!r}"
                )
            return last_value
        remaining = deadline - now
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out ({timeout:.2f}s) waiting for {desc}: {last_value!r}"
            )
        waiter.wait(min(interval, remaining))


def _probe_rpc(
    client: Any,
    method: str,
    params: Sequence[Any] = (),
    *,
    deadline: float,
) -> Any:
    """Execute a single-shot, deadline-bounded RPC probe without internal retry sleep."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return _TRANSIENT_RPC_ERROR
    http_timeout = max(0.005, min(_MAX_PROBE_HTTP_TIMEOUT, remaining))
    try:
        if isinstance(client, RPCClient):
            return client.call(
                method,
                list(params),
                try_count=1,
                timeout=http_timeout,
                verbose=False,
            )
        return getattr(client, method)(*params)
    except requests.RequestException:
        return _TRANSIENT_RPC_ERROR


def _wait_rpc_value(
    client: Any,
    method: str,
    params: Sequence[Any],
    *,
    deadline: float,
    desc: str,
) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Timed out waiting for {desc}")

    def _call() -> Optional[Tuple[bool, Any]]:
        val = _probe_rpc(client, method, params, deadline=deadline)
        if val is _TRANSIENT_RPC_ERROR:
            return None
        return (True, val)

    matched = wait_until(_call, timeout=remaining, desc=desc)
    assert matched is not None
    return matched[1]


def _resolve_client(node_or_client: Any) -> RPCClient:
    if hasattr(node_or_client, "client") and isinstance(
        node_or_client.client, RPCClient
    ):
        return node_or_client.client
    if hasattr(node_or_client, "getClient"):
        return node_or_client.getClient()
    return node_or_client


def _resolve_p2p_port(node_or_managed: Any) -> Optional[int]:
    port = getattr(node_or_managed, "p2p_port", None)
    return (
        port
        if isinstance(port, int) and not isinstance(port, bool) and port > 0
        else None
    )


def wait_peer_count(
    node: Any, expected_count: int, *, timeout: float = 15.0
) -> List[Dict[str, Any]]:
    """Wait until `local_node_info.connections == len(get_peers()) == expected_count`."""
    client = _resolve_client(node)
    deadline = time.monotonic() + timeout

    def _ready() -> Optional[Tuple[bool, List[Dict[str, Any]]]]:
        info = _probe_rpc(client, "local_node_info", (), deadline=deadline)
        if info is _TRANSIENT_RPC_ERROR:
            return None
        peers = _probe_rpc(client, "get_peers", (), deadline=deadline)
        if peers is _TRANSIENT_RPC_ERROR:
            return None
        if (
            int(info["connections"], 16) == expected_count
            and len(peers) == expected_count
        ):
            return (True, peers)
        return None

    matched = wait_until(
        _ready, timeout=timeout, desc=f"peer count == {expected_count}"
    )
    assert matched is not None
    return matched[1]


def wait_peer_present(
    node: Any, peer_id: str, *, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `peer_id` appears in `get_peers()` and return its `RemoteNode` dict."""
    client = _resolve_client(node)
    deadline = time.monotonic() + timeout

    def _find() -> Optional[Dict[str, Any]]:
        peers = _probe_rpc(client, "get_peers", (), deadline=deadline)
        if peers is _TRANSIENT_RPC_ERROR:
            return None
        for peer in peers:
            if peer.get("node_id") == peer_id:
                return peer
        return None

    found = wait_until(_find, timeout=timeout, desc=f"peer {peer_id} present")
    assert isinstance(found, dict)
    return found


def wait_peer_absent(node: Any, peer_id: str, *, timeout: float = 15.0) -> None:
    """Wait until `peer_id` is absent from `get_peers()`."""
    client = _resolve_client(node)
    deadline = time.monotonic() + timeout

    def _absent() -> bool:
        peers = _probe_rpc(client, "get_peers", (), deadline=deadline)
        if peers is _TRANSIENT_RPC_ERROR:
            return False
        return all(peer.get("node_id") != peer_id for peer in peers)

    wait_until(_absent, timeout=timeout, desc=f"peer {peer_id} absent")


def wait_peer_ping_rtt(node: Any, peer_id: str, *, timeout: float = 15.0) -> int:
    """Wait until `peer_id` reports a non-null `last_ping_duration` and return RTT ms."""
    client = _resolve_client(node)
    deadline = time.monotonic() + timeout

    def _get_rtt() -> Optional[Tuple[bool, int]]:
        peers = _probe_rpc(client, "get_peers", (), deadline=deadline)
        if peers is _TRANSIENT_RPC_ERROR:
            return None
        for peer in peers:
            if (
                peer.get("node_id") == peer_id
                and peer.get("last_ping_duration") is not None
            ):
                return (True, int(peer["last_ping_duration"], 16))
        return None

    matched = wait_until(_get_rtt, timeout=timeout, desc=f"ping RTT {peer_id}")
    assert matched is not None
    return matched[1]


def wait_sync_tip(
    node: Any,
    expected_height: int,
    *,
    expected_hash: Optional[str] = None,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    """Wait until `sync_state()` tip & unverified tip reach `expected_height` (and hash)."""
    client = _resolve_client(node)
    deadline = time.monotonic() + timeout

    def _synced() -> Optional[Dict[str, Any]]:
        state = _probe_rpc(client, "sync_state", (), deadline=deadline)
        if state is _TRANSIENT_RPC_ERROR:
            return None
        tip_num = int(state["tip_number"], 16)
        unv_num = int(state["unverified_tip_number"], 16)
        if tip_num != expected_height or unv_num != expected_height:
            return None
        if expected_hash is not None and (
            state["tip_hash"] != expected_hash
            or state["unverified_tip_hash"] != expected_hash
        ):
            return None
        return state

    state = wait_until(
        _synced, timeout=timeout, desc=f"sync tip height == {expected_height}"
    )
    assert isinstance(state, dict)
    return state


def wait_banned_count(
    node: Any, expected_count: int, *, timeout: float = 15.0
) -> List[Dict[str, Any]]:
    """Wait until `len(get_banned_addresses()) == expected_count`."""
    client = _resolve_client(node)
    deadline = time.monotonic() + timeout

    def _ready() -> Optional[Tuple[bool, List[Dict[str, Any]]]]:
        banned = _probe_rpc(client, "get_banned_addresses", (), deadline=deadline)
        if banned is _TRANSIENT_RPC_ERROR:
            return None
        if len(banned) == expected_count:
            return (True, banned)
        return None

    matched = wait_until(
        _ready,
        timeout=timeout,
        desc=f"banned_addresses count == {expected_count}",
    )
    assert matched is not None
    return matched[1]


def wait_banned_contains(
    node: Any, subnet_or_ip: str, *, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `subnet_or_ip` appears in `get_banned_addresses()` and return entry."""
    client = _resolve_client(node)
    canonical = assert_cidr_or_ip(subnet_or_ip, "subnet_or_ip")
    deadline = time.monotonic() + timeout

    def _find() -> Optional[Dict[str, Any]]:
        banned = _probe_rpc(client, "get_banned_addresses", (), deadline=deadline)
        if banned is _TRANSIENT_RPC_ERROR:
            return None
        for entry in banned:
            if entry.get("address") == canonical:
                return entry
        return None

    matched = wait_until(_find, timeout=timeout, desc=f"banned entry {canonical}")
    assert isinstance(matched, dict)
    return matched


def connect_pair(
    dialer: Any,
    listener: Any,
    *,
    prefer_ws: bool = False,
    timeout: float = 15.0,
) -> str:
    """Dial `listener` from `dialer` using a validated loopback multiaddr and wait both sides."""
    dialer_client = _resolve_client(dialer)
    listener_client = _resolve_client(listener)
    deadline = time.monotonic() + timeout
    dialer_info = _wait_rpc_value(
        dialer_client, "local_node_info", (), deadline=deadline, desc="dialer info"
    )
    listener_info = _wait_rpc_value(
        listener_client, "local_node_info", (), deadline=deadline, desc="listener info"
    )
    dialer_id = dialer_info["node_id"]
    listener_id = listener_info["node_id"]
    dial_addr = select_dialable_p2p_address(
        listener_info,
        fallback_port=_resolve_p2p_port(listener),
        prefer_ws=prefer_ws,
    )
    _wait_rpc_value(
        dialer_client,
        "add_node",
        (listener_id, dial_addr),
        deadline=deadline,
        desc="add_node",
    )

    def _both_connected() -> bool:
        d_peers = _probe_rpc(dialer_client, "get_peers", (), deadline=deadline)
        if d_peers is _TRANSIENT_RPC_ERROR:
            return False
        if not any(p.get("node_id") == listener_id for p in d_peers):
            return False
        l_peers = _probe_rpc(listener_client, "get_peers", (), deadline=deadline)
        if l_peers is _TRANSIENT_RPC_ERROR:
            return False
        return any(p.get("node_id") == dialer_id for p in l_peers)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(
            f"Timed out waiting for bidirectional connection {dialer_id} <-> {listener_id}"
        )
    wait_until(
        _both_connected,
        timeout=remaining,
        desc=f"bidirectional connection {dialer_id} <-> {listener_id}",
    )
    return dial_addr


def disconnect_pair(initiator: Any, target: Any, *, timeout: float = 15.0) -> None:
    """Disconnect `target` from `initiator` via `remove_node` and wait both sides clear."""
    init_client = _resolve_client(initiator)
    target_client = _resolve_client(target)
    deadline = time.monotonic() + timeout
    init_info = _wait_rpc_value(
        init_client, "local_node_info", (), deadline=deadline, desc="initiator info"
    )
    target_info = _wait_rpc_value(
        target_client, "local_node_info", (), deadline=deadline, desc="target info"
    )
    init_id = init_info["node_id"]
    target_id = target_info["node_id"]
    _wait_rpc_value(
        init_client, "remove_node", (target_id,), deadline=deadline, desc="remove_node"
    )

    def _both_disconnected() -> bool:
        i_peers = _probe_rpc(init_client, "get_peers", (), deadline=deadline)
        if i_peers is _TRANSIENT_RPC_ERROR:
            return False
        if any(p.get("node_id") == target_id for p in i_peers):
            return False
        t_peers = _probe_rpc(target_client, "get_peers", (), deadline=deadline)
        if t_peers is _TRANSIENT_RPC_ERROR:
            return False
        return all(p.get("node_id") != init_id for p in t_peers)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(
            f"Timed out waiting for bidirectional disconnect {init_id} <-> {target_id}"
        )
    wait_until(
        _both_disconnected,
        timeout=remaining,
        desc=f"bidirectional disconnect {init_id} <-> {target_id}",
    )


def mine_blocks(node: Any, count: int) -> int:
    """Mine `count` blocks on `node` via `generate_block` and return the new tip height."""
    assert count >= 0, f"count must be non-negative, got {count}"
    ckb_node = node.node if isinstance(node, ManagedNetNode) else node
    client = _resolve_client(ckb_node)
    target_height = client.get_tip_block_number() + count
    if count > 0:
        make_tip_height_number(ckb_node, target_height)
    return target_height


def _normalize_net_overrides(raw_overrides: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    overrides = dict(raw_overrides or {})
    for key in _STRING_BOOL_OVERRIDE_KEYS:
        if key in overrides and isinstance(overrides[key], bool):
            overrides[key] = "true" if overrides[key] else "false"
    return overrides


def _infer_p2p_port_from_overrides(overrides: Dict[str, Any]) -> Optional[int]:
    listen_addrs = overrides.get("ckb_network_listen_addresses")
    if not isinstance(listen_addrs, list):
        return None
    for addr in listen_addrs:
        if isinstance(addr, str):
            match = _TCP_PORT_RE.search(addr)
            if match:
                return int(match.group(1))
    return None


def _request_has_failed(request: Any, initial_failed: int) -> bool:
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


@dataclass
class NetNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Configuration spec for launching a Domain 4 node via `ManagedNetNode`."""

    name: str = "net_v2"
    premine_blocks: int = 0
    ckb_config_overrides: Optional[Dict[str, Any]] = None
    wait_indexer: bool = False
    ready_timeout: float = 20.0
    rpc_port: Optional[int] = None
    p2p_port: Optional[int] = None
    genesis_message: Optional[str] = None
    chain_name: Optional[str] = None
    spec_mutator: Optional[Callable[[Dict[str, Any]], None]] = None
    config_path: Optional[CkbNodeConfigPath] = None


def _prepare_custom_spec_path(
    spec: NetNodeSpec, stack: ExitStack
) -> Optional[CkbNodeConfigPath]:
    if (
        spec.genesis_message is None
        and spec.chain_name is None
        and spec.spec_mutator is None
    ):
        return spec.config_path

    base = resolve_config_path(spec.config_path)
    root = Path(get_project_root())
    src_spec = root / base.ckb_spec_path
    parsed = toml.loads(src_spec.read_text(encoding="utf-8"))
    if spec.chain_name is not None:
        parsed["name"] = spec.chain_name
    if spec.genesis_message is not None:
        parsed.setdefault("genesis", {}).setdefault("genesis_cell", {})[
            "message"
        ] = spec.genesis_message
    if spec.spec_mutator is not None:
        spec.spec_mutator(parsed)

    tmp_spec_dir = root / "tmp" / "light_dev"
    tmp_spec_dir.mkdir(parents=True, exist_ok=True)
    spec_file = tmp_spec_dir / f"spec_{spec.name}_{uuid.uuid4().hex[:8]}.toml"
    spec_file.write_text(toml.dumps(parsed), encoding="utf-8")
    stack.callback(spec_file.unlink, missing_ok=True)
    rel_spec = str(spec_file.relative_to(root))
    return CkbNodeConfigPath(
        base.ckb_config_path,
        base.ckb_miner_config_path,
        rel_spec,
        base.ckb_bin_path,
    )


class ManagedNetNode:
    """Lifecycle wrapper around `LightDevNode` supporting graceful restart and SIGKILL."""

    def __init__(self, managed: LightDevNode, node: CkbNode) -> None:
        self._managed = managed
        self.node = node
        self.asserter = NetAsserter(node.getClient())

    @property
    def client(self) -> RPCClient:
        return self.node.getClient()

    @property
    def rpc_url(self) -> str:
        return self.node.rpcUrl

    @property
    def rpc_port(self) -> int:
        return self._managed.rpc_port

    @property
    def p2p_port(self) -> int:
        return self._managed.p2p_port

    @property
    def ckb_dir(self) -> Path:
        return Path(self.node.ckb_dir)

    def getClient(self) -> RPCClient:  # pylint: disable=invalid-name
        """Compatibility alias matching `CkbNode.getClient()`."""
        return self.node.getClient()

    def p2p_address(self, *, prefer_ws: bool = False) -> str:
        """Return a validated loopback-dialable multiaddr for this node."""
        return select_dialable_p2p_address(
            self.client.local_node_info(),
            fallback_port=self.p2p_port,
            prefer_ws=prefer_ws,
        )

    def graceful_stop(self) -> None:
        """Send SIGTERM and wait for clean exit, keeping `ckb_dir` intact."""
        self._managed.stop(save_logs=False, clean=False)

    def hard_kill(self) -> None:
        """Send SIGKILL immediately (skips `Drop` persistence), keeping `ckb_dir` intact."""
        # pylint: disable=protected-access
        proc = self._managed._process
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        self._managed.stop(save_logs=False, clean=False)

    def start_again(self, timeout: float = 20.0) -> CkbNode:
        """Re-launch CKB in the existing `ckb_dir` preserving on-disk data and keys."""
        # pylint: disable=protected-access
        assert self._managed._process is None, "Node process is already running"
        log_path = self.ckb_dir / "node.log"
        # pylint: disable=consider-using-with
        log_handle = open(log_path, "ab")
        proc = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=str(self.ckb_dir),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        self._managed._log_file = log_handle
        self._managed._process = proc
        self.node.ckb_pid = proc.pid
        wait_rpc_ready(
            self.node,
            timeout=timeout,
            process=proc,
            expected_p2p_port=self.p2p_port,
        )
        return self.node

    def graceful_restart(self, timeout: float = 20.0) -> CkbNode:
        """Gracefully stop (SIGTERM) and re-launch in the same data directory."""
        self.graceful_stop()
        return self.start_again(timeout=timeout)

    def kill_and_restart(self, timeout: float = 20.0) -> CkbNode:
        """Force-kill (SIGKILL) and re-launch in the same data directory."""
        self.hard_kill()
        return self.start_again(timeout=timeout)

    def stop(self, save_logs: bool = False, clean: bool = True) -> Optional[Path]:
        """Stop process and remove owned temp directory."""
        return self._managed.stop(save_logs=save_logs, clean=clean)


class NetNodeFactory:
    """Factory spawning custom `[network]`/`[rpc]`/chain-spec nodes with guaranteed cleanup."""

    def __init__(self, stack: ExitStack, request: Any = None) -> None:
        self._stack = stack
        self._request = request
        self._initial_failed = (
            getattr(getattr(request, "session", None), "testsfailed", 0)
            if request is not None
            else 0
        )

    def _build_light_options(self, spec: NetNodeSpec) -> LightNodeOptions:
        overrides = _normalize_net_overrides(spec.ckb_config_overrides)
        inferred_p2p = (
            spec.p2p_port
            if spec.p2p_port is not None
            else _infer_p2p_port_from_overrides(overrides)
        )
        config_path = _prepare_custom_spec_path(spec, self._stack)
        return LightNodeOptions(
            name=spec.name,
            premine_blocks=spec.premine_blocks,
            ckb_config_overrides=overrides,
            rpc_port=spec.rpc_port,
            p2p_port=inferred_p2p,
            wait_indexer=spec.wait_indexer,
            ready_timeout=spec.ready_timeout,
            config_path=config_path,
        )

    def create(
        self, spec: Optional[NetNodeSpec] = None, **kwargs: Any
    ) -> ManagedNetNode:
        """Launch a managed node from `NetNodeSpec` or keyword fields; auto-cleans on exit."""
        if spec is None:
            valid_fields = {f.name for f in fields(NetNodeSpec)}
            unknown = set(kwargs) - valid_fields
            if unknown:
                raise TypeError(f"Unknown NetNodeSpec arguments: {sorted(unknown)}")
            effective_spec = NetNodeSpec(**kwargs)
        else:
            if kwargs:
                raise TypeError(
                    "Pass either a NetNodeSpec or keyword arguments, not both"
                )
            effective_spec = spec

        options = self._build_light_options(effective_spec)
        managed = LightDevNode(options=options)

        @contextmanager
        def _guard() -> Iterator[ManagedNetNode]:
            failed = False
            try:
                node = managed.start(keep_logs_on_error=True)
                wrapped = ManagedNetNode(managed=managed, node=node)
                yield wrapped
            except BaseException:
                failed = True
                raise
            finally:
                should_save = failed or _request_has_failed(
                    self._request, self._initial_failed
                )
                managed.stop(save_logs=should_save, clean=True)

        return self._stack.enter_context(_guard())

    def __call__(
        self, spec: Optional[NetNodeSpec] = None, **kwargs: Any
    ) -> ManagedNetNode:
        return self.create(spec=spec, **kwargs)

    def create_cluster(self, specs: Sequence[NetNodeSpec]) -> List[ManagedNetNode]:
        """Launch multiple managed nodes as a cluster; all cleaned up on exit."""
        return [self.create(spec=item) for item in specs]

    def expect_startup_failure(
        self, spec: NetNodeSpec, timeout: float = 10.0
    ) -> Tuple[int, str]:
        """Verify a node configuration exits non-zero at startup and return `(code, log)`."""
        fail_spec = NetNodeSpec(
            name=spec.name,
            premine_blocks=0,
            ckb_config_overrides=spec.ckb_config_overrides,
            wait_indexer=False,
            ready_timeout=timeout,
            rpc_port=spec.rpc_port,
            p2p_port=spec.p2p_port,
            genesis_message=spec.genesis_message,
            chain_name=spec.chain_name,
            spec_mutator=spec.spec_mutator,
            config_path=spec.config_path,
        )
        options = self._build_light_options(fail_spec)
        options.max_bind_retries = 1
        managed = LightDevNode(options=options)
        try:
            managed.start(keep_logs_on_error=False)
            raise AssertionError(
                f"Expected CKB startup failure for {spec.name!r}, but node started cleanly"
            )
        except ChildProcessExitedError as exc:
            return exc.returncode, exc.log_tail
        finally:
            managed.stop(save_logs=False, clean=True)


@dataclass
class NetDualNodes:
    """Dual lightweight node bundle supporting both tuple unpacking and helper calls."""

    managed_a: ManagedNetNode
    managed_b: ManagedNetNode

    @property
    def node_a(self) -> CkbNode:
        return self.managed_a.node

    @property
    def node_b(self) -> CkbNode:
        return self.managed_b.node

    @property
    def asserter_a(self) -> NetAsserter:
        return self.managed_a.asserter

    @property
    def asserter_b(self) -> NetAsserter:
        return self.managed_b.asserter

    def __iter__(self) -> Iterator[CkbNode]:
        yield self.node_a
        yield self.node_b

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int) -> CkbNode:
        return (self.node_a, self.node_b)[index]

    def connect_pair(self, *, prefer_ws: bool = False, timeout: float = 15.0) -> str:
        """Connect `node_a` (outbound) to `node_b` (inbound) and wait for both sides."""
        return connect_pair(
            self.managed_a, self.managed_b, prefer_ws=prefer_ws, timeout=timeout
        )

    def disconnect_pair(self, *, timeout: float = 15.0) -> None:
        """Disconnect `node_a` and `node_b` and wait until both clear `get_peers()`."""
        disconnect_pair(self.managed_a, self.managed_b, timeout=timeout)

    def wait_peer_count(
        self, node: Any, expected_count: int, *, timeout: float = 15.0
    ) -> List[Dict[str, Any]]:
        """Wait for `node` to report `expected_count` connected peers."""
        return wait_peer_count(node, expected_count, timeout=timeout)

    def wait_sync_tip(
        self,
        node: Any,
        expected_height: int,
        *,
        expected_hash: Optional[str] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        """Wait for `node` to reach `expected_height` (and optional `expected_hash`)."""
        return wait_sync_tip(
            node, expected_height, expected_hash=expected_hash, timeout=timeout
        )

    def wait_banned_count(
        self, node: Any, expected_count: int, *, timeout: float = 15.0
    ) -> List[Dict[str, Any]]:
        """Wait for `node` to report `expected_count` banned address entries."""
        return wait_banned_count(node, expected_count, timeout=timeout)

    def mine_blocks(self, node: Any, count: int) -> int:
        """Mine `count` blocks on `node` and return new tip height."""
        return mine_blocks(node, count)


@pytest.fixture(scope="module", name="net_zero_block_node")
def fixture_net_zero_block_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Module-scoped 0-block cold-start node for fast protocol/parameter suites (4.B.1)."""
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        managed = factory.create(
            NetNodeSpec(name="net_zero_block", premine_blocks=0, wait_indexer=False)
        )
        yield managed.node


@pytest.fixture(scope="module", name="net_dual_nodes")
def fixture_net_dual_nodes(request: pytest.FixtureRequest) -> Iterator[NetDualNodes]:
    """Module-scoped dual light nodes (0-block default or indirect-param pre-mined)."""
    params = getattr(request, "param", None) or {}
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        managed_a = factory.create(
            NetNodeSpec(
                name=params.get("name_a", "net_dual_a"),
                premine_blocks=int(params.get("premine_a", 0)),
                ckb_config_overrides=params.get("overrides_a"),
                wait_indexer=bool(params.get("wait_indexer", False)),
            )
        )
        managed_b = factory.create(
            NetNodeSpec(
                name=params.get("name_b", "net_dual_b"),
                premine_blocks=int(params.get("premine_b", 0)),
                ckb_config_overrides=params.get("overrides_b"),
                wait_indexer=bool(params.get("wait_indexer", False)),
            )
        )
        yield NetDualNodes(managed_a=managed_a, managed_b=managed_b)


@pytest.fixture(name="net_custom_node_factory")
def fixture_net_custom_node_factory(
    request: pytest.FixtureRequest,
) -> Iterator[NetNodeFactory]:
    """Function-scoped factory for custom `[network]`/`[rpc]`/spec nodes & clusters."""
    with ExitStack() as stack:
        yield NetNodeFactory(stack=stack, request=request)
