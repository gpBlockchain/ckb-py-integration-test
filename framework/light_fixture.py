"""Lightweight single-node dev fixture and JSON-RPC assertion helpers.

Wraps `CkbNode.init_dev_by_port` to launch an isolated single dev node on
dynamically allocated free ports with a unique per-instance directory, pre-mine
a small number of blocks (default 15, sufficient for `cellbase_maturity`),
verify OS-level child process ownership independently of log level, preserve
diagnostic logs on pytest or runtime failure without issuing warnings, and tear
down only its own child process and self-created directory.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any, Dict, Iterator, Optional, Tuple
import uuid

import requests

from framework.helper.miner import make_tip_height_number, wait_for_indexer
from framework.rpc import RPCClient
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.util import get_project_root

LOGGER = logging.getLogger(__name__)

DEFAULT_PREMINE_BLOCKS = 15
CKB_BIN_ENV_VAR = "CKB_BIN_PATH"
RPC_LISTEN_MARKER = "Listen HTTP RPCServer on address:"
RPC_OVERRIDE_ALIASES = (
    "ckb_rpc_listen_address",
    "rpc_listen_address",
    "listen_address",
)


class PortInUseError(RuntimeError):
    """Raised when a target RPC or P2P TCP port is already occupied."""


class ChildProcessExitedError(RuntimeError):
    """Raised when the managed CKB child process exits before becoming ready."""

    def __init__(self, returncode: int, log_tail: str):
        self.returncode = returncode
        self.log_tail = log_tail
        super().__init__(
            f"CKB child process exited prematurely with code {returncode}.\n"
            f"node.log tail:\n{log_tail}"
        )


def find_free_port(host: str = "127.0.0.1") -> int:
    """Allocate an available TCP port bound on `host`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return int(sock.getsockname()[1])


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Return True if a TCP listener is already bound on `(host, port)`."""
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        if sock.connect_ex((connect_host, port)) == 0:
            return True
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((connect_host, port))
            return False
    except OSError:
        return True


def _parse_host_port(address: str) -> Tuple[str, int]:
    """Parse `host:port` into `(connect_host, port)`."""
    cleaned = address.strip()
    if cleaned.startswith("http://"):
        cleaned = cleaned[len("http://") :]
    elif cleaned.startswith("https://"):
        cleaned = cleaned[len("https://") :]
    cleaned = cleaned.rstrip("/")
    if ":" not in cleaned:
        raise ValueError(f"Invalid listen address (expected host:port): {address!r}")
    host_part, port_part = cleaned.rsplit(":", 1)
    port = int(port_part)
    if not 1 <= port <= 65535:
        raise ValueError(f"Port out of range in address: {address!r}")
    connect_host = "127.0.0.1" if host_part in ("0.0.0.0", "") else host_part
    return connect_host, port


def _normalize_overrides(
    raw_overrides: Optional[Dict[str, Any]],
    explicit_rpc_port: Optional[int],
) -> Tuple[Dict[str, Any], Optional[Tuple[str, int]]]:
    """Normalize `ckb_config_overrides` and resolve any RPC listen override.

    Accepts `ckb_rpc_listen_address` as well as common aliases
    (`rpc_listen_address`, `listen_address`), mapping them to the template key
    `ckb_rpc_listen_address`. Raises `ValueError` on conflicting values or
    conflicts with an explicitly supplied `options.rpc_port`.
    """
    overrides = dict(raw_overrides or {})
    found_values = {}
    for key in RPC_OVERRIDE_ALIASES:
        if key in overrides and overrides[key] is not None:
            found_values[key] = str(overrides[key]).strip()

    if not found_values:
        return overrides, None

    distinct = set(found_values.values())
    if len(distinct) > 1:
        raise ValueError(
            f"Conflicting RPC listen address overrides provided: {found_values!r}"
        )

    effective_addr = next(iter(distinct))
    host, port = _parse_host_port(effective_addr)
    if explicit_rpc_port is not None and explicit_rpc_port != port:
        raise ValueError(
            f"Conflicting RPC port: options.rpc_port={explicit_rpc_port} "
            f"vs override {effective_addr!r}"
        )

    for alias in ("rpc_listen_address", "listen_address"):
        overrides.pop(alias, None)
    overrides["ckb_rpc_listen_address"] = effective_addr
    return overrides, (host, port)


def _read_log_tail(log_path: Path, max_chars: int = 2000) -> str:
    if not log_path.is_file():
        return "<node.log not created>"
    text = log_path.read_text(encoding="utf-8", errors="ignore")
    return text[-max_chars:] if len(text) > max_chars else text


def _is_addr_in_use_log(log_text: str) -> bool:
    lowered = log_text.lower()
    return "addrinuse" in lowered or "address already in use" in lowered


def _is_bind_race_error(exc: BaseException) -> bool:
    if isinstance(exc, PortInUseError):
        return True
    if isinstance(exc, ChildProcessExitedError):
        return _is_addr_in_use_log(exc.log_tail)
    return False


def _is_pid_listening_on_port(pid: int, rpc_port: int) -> Optional[bool]:
    """Check via `lsof` whether `pid` holds a TCP LISTEN socket on `rpc_port`.

    Returns `None` when `lsof` is unavailable in the runtime environment.
    """
    if not shutil.which("lsof"):
        return None
    try:
        proc = subprocess.run(
            [
                "lsof",
                "-nP",
                "-a",
                "-p",
                str(pid),
                f"-iTCP:{rpc_port}",
                "-sTCP:LISTEN",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode == 0 and f":{rpc_port}" in proc.stdout


def resolve_config_path(
    config_path: Optional[CkbNodeConfigPath] = None,
) -> CkbNodeConfigPath:
    """Resolve `CkbNodeConfigPath`, honoring `CKB_BIN_PATH` when set."""
    base = config_path or CkbNodeConfigPath.CURRENT_TEST
    env_bin = os.getenv(CKB_BIN_ENV_VAR)
    if not env_bin:
        return base

    resolved = os.path.abspath(os.path.expanduser(env_bin))
    if not os.path.exists(resolved):
        raise FileNotFoundError(
            f"{CKB_BIN_ENV_VAR} points to non-existent path: {resolved}"
        )
    return CkbNodeConfigPath(
        base.ckb_config_path,
        base.ckb_miner_config_path,
        base.ckb_spec_path,
        resolved,
    )


def _check_p2p_port_match(node: CkbNode, expected_p2p_port: Optional[int]) -> bool:
    modules = node.ckb_config.get("ckb_rpc_modules", [])
    if expected_p2p_port is None or "Net" not in modules:
        return True
    info_resp = node.getClient().call_full("local_node_info", [], timeout=1.0)
    info = info_resp.get("result")
    if not isinstance(info, dict):
        return False
    addresses = info.get("addresses", [])
    expected_suffix = f"/tcp/{expected_p2p_port}"
    if not any(
        expected_suffix in str(entry.get("address", ""))
        for entry in addresses
        if isinstance(entry, dict)
    ):
        raise RuntimeError(
            f"RPC at {node.rpcUrl} responded with unexpected P2P addresses "
            f"{addresses!r} (expected {expected_suffix}); refusing to connect "
            f"to a foreign CKB node."
        )
    return True


def _verify_node_ownership(
    node: CkbNode,
    process: subprocess.Popen,
    expected_p2p_port: Optional[int],
) -> bool:
    """Confirm the answering RPC endpoint belongs to our own `ckb` process.

    Works independently of `ckb_logger_filter` (e.g. `"warn"` / `"error"`) by
    preferring OS-level PID socket verification via `lsof`, falling back to
    `data/network/secret_key` + `node.log` when `lsof` is unavailable.
    """
    _, rpc_port = _parse_host_port(node.rpcUrl)
    pid_owns_port = _is_pid_listening_on_port(process.pid, rpc_port)
    if pid_owns_port is False:
        return False
    if pid_owns_port is None:
        secret_key = Path(node.ckb_dir) / "data" / "network" / "secret_key"
        log_path = Path(node.ckb_dir) / "node.log"
        log_has_marker = log_path.is_file() and (
            RPC_LISTEN_MARKER in log_path.read_text(encoding="utf-8", errors="ignore")
        )
        if not (secret_key.is_file() or log_has_marker):
            return False
    return _check_p2p_port_match(node, expected_p2p_port)


def wait_rpc_ready(
    node: CkbNode,
    timeout: float = 20.0,
    process: Optional[subprocess.Popen] = None,
    expected_p2p_port: Optional[int] = None,
) -> int:
    """Poll `get_tip_block_number` while verifying child liveness and ownership."""
    deadline = time.monotonic() + timeout
    last_error: Optional[Exception] = None
    log_path = Path(node.ckb_dir) / "node.log"

    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise ChildProcessExitedError(process.returncode, _read_log_tail(log_path))

        try:
            if process is not None and not _verify_node_ownership(
                node, process, expected_p2p_port
            ):
                time.sleep(0.1)
                continue
            resp = node.getClient().call_full("get_tip_block_number", [], timeout=1.0)
            if "result" in resp:
                return int(resp["result"], 16)
        except (requests.RequestException, ValueError, KeyError) as exc:
            last_error = exc
        time.sleep(0.1)

    if process is not None and process.poll() is not None:
        raise ChildProcessExitedError(process.returncode, _read_log_tail(log_path))

    raise TimeoutError(
        f"CKB node RPC {node.rpcUrl} did not become ready within {timeout}s "
        f"(last error: {last_error})\nnode.log tail:\n{_read_log_tail(log_path)}"
    )


def backup_node_logs(node: CkbNode, label: str) -> Path:
    """Copy `node.log` and rendered configs into `report/light_dev_failures/`."""
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_dir = (
        Path(get_project_root())
        / "report"
        / "light_dev_failures"
        / f"{label}_{timestamp}"
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    src_root = Path(node.ckb_dir)
    for filename in ("node.log", "ckb.toml", "ckb-miner.toml", "dev.toml"):
        src_file = src_root / filename
        if src_file.is_file():
            shutil.copy2(src_file, dest_dir / filename)
    return dest_dir


def assert_jsonrpc_error(
    resp: Dict[str, Any],
    expected_code: int,
    msg_contains: Optional[str] = None,
) -> Dict[str, Any]:
    """Assert a full JSON-RPC response dict contains the expected error."""
    assert isinstance(resp, dict), f"Expected JSON-RPC dict, got {type(resp)}: {resp!r}"
    assert "error" in resp, f"Expected JSON-RPC error, got response: {resp!r}"
    assert "result" not in resp, f"Unexpected 'result' alongside 'error': {resp!r}"
    error = resp["error"]
    assert isinstance(error, dict), f"Expected error object, got: {error!r}"
    assert error.get("code") == expected_code, (
        f"Expected JSON-RPC error code {expected_code}, "
        f"got {error.get('code')} in response: {resp!r}"
    )
    if msg_contains is not None:
        message = str(error.get("message", ""))
        data_text = str(error.get("data", ""))
        combined = f"{message} {data_text}"
        assert msg_contains.lower() in combined.lower(), (
            f"Expected {msg_contains!r} in error message/data, " f"got error: {error!r}"
        )
    return error


def assert_jsonrpc_result(resp: Dict[str, Any]) -> Any:
    """Assert a full JSON-RPC response dict succeeded and return `result`."""
    assert isinstance(resp, dict), f"Expected JSON-RPC dict, got {type(resp)}: {resp!r}"
    assert "error" not in resp, f"Unexpected JSON-RPC error: {resp!r}"
    assert "result" in resp, f"Missing 'result' key in response: {resp!r}"
    return resp["result"]


def _request_has_failed(request: Any, initial_tests_failed: int) -> bool:
    """Detect whether pytest recorded a failure during a fixture's lifetime."""
    if request is None:
        return False
    session = getattr(request, "session", None)
    if (
        session is not None
        and getattr(session, "testsfailed", 0) > initial_tests_failed
    ):
        return True
    node = getattr(request, "node", None)
    for phase in ("rep_setup", "rep_call", "rep_teardown"):
        rep = getattr(node, phase, None)
        if rep is not None and getattr(rep, "failed", False):
            return True
    return False


@dataclass
class LightNodeOptions:  # pylint: disable=too-many-instance-attributes
    """Configuration bundle for `LightDevNode` (keeps constructors <= 5 args)."""

    name: str = "light_dev"
    premine_blocks: int = DEFAULT_PREMINE_BLOCKS
    ckb_config_overrides: Optional[Dict[str, Any]] = None
    rpc_port: Optional[int] = None
    p2p_port: Optional[int] = None
    wait_indexer: bool = True
    ready_timeout: float = 20.0
    config_path: Optional[CkbNodeConfigPath] = None
    max_bind_retries: int = 3


class LightDevNode:  # pylint: disable=too-many-instance-attributes
    """Managed single dev node with isolated dir, ownership check, and safe teardown."""

    def __init__(self, options: Optional[LightNodeOptions] = None):
        self.options = options or LightNodeOptions()
        self._overrides, self._rpc_override = _normalize_overrides(
            self.options.ckb_config_overrides,
            self.options.rpc_port,
        )
        self._dynamic_ports = (
            self.options.rpc_port is None
            and self.options.p2p_port is None
            and self._rpc_override is None
        )
        self.config_path = resolve_config_path(self.options.config_path)
        self.rpc_host = "127.0.0.1"
        self.rpc_port = 0
        self.p2p_port = 0
        self.node: Optional[CkbNode] = None
        self._owns_node_dir = False
        self._process: Optional[subprocess.Popen] = None
        self._log_file = None
        self._init_node_instance()

    def _init_node_instance(self) -> None:
        self._owns_node_dir = False
        if self._rpc_override is not None:
            self.rpc_host, self.rpc_port = self._rpc_override
        else:
            self.rpc_host = "127.0.0.1"
            self.rpc_port = self.options.rpc_port or find_free_port(self.rpc_host)

        self.p2p_port = self.options.p2p_port or find_free_port("127.0.0.1")
        while self.p2p_port == self.rpc_port:
            if self.options.p2p_port is not None:
                raise ValueError(
                    f"RPC port and P2P port cannot be identical ({self.rpc_port})"
                )
            self.p2p_port = find_free_port("127.0.0.1")

        unique_suffix = uuid.uuid4().hex[:8]
        dec_dir = f"light_dev/{self.options.name}_{self.rpc_port}_{unique_suffix}"
        node = CkbNode.init_dev_by_port(
            self.config_path,
            dec_dir,
            self.rpc_port,
            self.p2p_port,
        )
        if self._rpc_override is not None:
            node.rpcUrl = f"http://{self.rpc_host}:{self.rpc_port}"
            node.client = RPCClient(node.rpcUrl)
        self.node = node

    @property
    def client(self) -> RPCClient:
        assert self.node is not None
        return self.node.getClient()

    @property
    def rpc_url(self) -> str:
        assert self.node is not None
        return self.node.rpcUrl

    def _assert_ports_available(self) -> None:
        if is_port_in_use(self.rpc_port, self.rpc_host):
            raise PortInUseError(
                f"Target RPC port {self.rpc_host}:{self.rpc_port} is already in use"
            )
        if is_port_in_use(self.p2p_port, "127.0.0.1"):
            raise PortInUseError(
                f"Target P2P port 127.0.0.1:{self.p2p_port} is already in use"
            )

    def _start_once(self) -> CkbNode:
        assert self.node is not None
        self._assert_ports_available()
        os.makedirs(self.node.ckb_dir, exist_ok=False)
        self._owns_node_dir = True
        self.node.prepare(other_ckb_config=dict(self._overrides))

        log_path = Path(self.node.ckb_dir) / "node.log"
        # pylint: disable=consider-using-with
        self._log_file = open(log_path, "wb")
        self._process = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=self.node.ckb_dir,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )
        self.node.ckb_pid = self._process.pid

        wait_rpc_ready(
            self.node,
            timeout=self.options.ready_timeout,
            process=self._process,
            expected_p2p_port=self.p2p_port,
        )
        if self.options.premine_blocks > 0:
            make_tip_height_number(self.node, self.options.premine_blocks)
        if self.options.wait_indexer:
            wait_for_indexer(
                self.node,
                self.options.premine_blocks,
                timeout=self.options.ready_timeout,
            )
        return self.node

    def start(self, keep_logs_on_error: bool = False) -> CkbNode:
        """Prepare config, launch CKB, verify ownership, and premine safely.

        On any error or interrupt (`BaseException`, including
        `KeyboardInterrupt` / `SystemExit`), stops the spawned child process,
        closes log file handles, and deletes only this instance's self-created
        directory before re-raising. Retries with fresh ports up to
        `options.max_bind_retries` times only for dynamic-port bind races.
        """
        attempts = max(1, self.options.max_bind_retries) if self._dynamic_ports else 1
        for attempt in range(1, attempts + 1):
            try:
                return self._start_once()
            except BaseException as exc:
                can_retry = (
                    isinstance(exc, Exception)
                    and self._dynamic_ports
                    and _is_bind_race_error(exc)
                    and attempt < attempts
                )
                self.stop(
                    save_logs=keep_logs_on_error and not can_retry,
                    clean=True,
                )
                if can_retry:
                    self._init_node_instance()
                    continue
                raise
        raise RuntimeError("Failed to start LightDevNode after bind retries")

    def _terminate_process(self) -> None:
        if self._process is None:
            return
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=5)
        self._process = None

    def _close_log_file(self) -> None:
        if self._log_file is None:
            return
        try:
            self._log_file.close()
        finally:
            self._log_file = None

    def stop(self, save_logs: bool = False, clean: bool = True) -> Optional[Path]:
        """Stop only this node's process, archive logs safely, and clean owned dir."""
        if self.node is not None:
            self.node.stop_miner()
        self._terminate_process()
        if self.node is not None:
            self.node.ckb_pid = -1
        self._close_log_file()

        backup_dir: Optional[Path] = None
        owns_existing_dir = (
            self._owns_node_dir
            and self.node is not None
            and os.path.isdir(self.node.ckb_dir)
        )
        try:
            if save_logs and owns_existing_dir and self.node is not None:
                try:
                    backup_dir = backup_node_logs(self.node, self.options.name)
                except OSError as exc:
                    try:
                        LOGGER.warning(
                            "Failed to archive light dev node logs for %s: %s",
                            self.options.name,
                            exc,
                        )
                    except BaseException:  # pylint: disable=broad-exception-caught
                        pass
        finally:
            if clean and self._owns_node_dir and self.node is not None:
                if os.path.exists(self.node.ckb_dir):
                    shutil.rmtree(self.node.ckb_dir, ignore_errors=True)
                self._owns_node_dir = False

        return backup_dir


@contextmanager
def light_dev_node(
    options: Optional[LightNodeOptions] = None,
    keep_logs_on_error: bool = True,
    request: Any = None,
) -> Iterator[CkbNode]:
    """Context manager that yields a pre-mined `CkbNode` and guarantees cleanup.

    Pass pytest's `request` fixture when used inside a `yield` fixture so real
    test assertion failures also trigger automatic log archiving into
    `report/light_dev_failures/`.
    """
    managed = LightDevNode(options=options)
    initial_failed = (
        getattr(getattr(request, "session", None), "testsfailed", 0)
        if request is not None
        else 0
    )
    failed = False
    try:
        yield managed.start(keep_logs_on_error=keep_logs_on_error)
    except BaseException:
        failed = True
        raise
    finally:
        should_save = keep_logs_on_error and (
            failed or _request_has_failed(request, initial_failed)
        )
        managed.stop(save_logs=should_save, clean=True)
