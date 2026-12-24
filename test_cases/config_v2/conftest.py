# pylint: disable=too-many-lines
"""Lightweight isolated fixtures & CLI runners for Phase Final F.1 (`config_v2`).

Guarantees:
- Zero hardcoded local binary paths (resolves `CKB_BIN_PATH` or repo default only).
- Zero bare `time.sleep()` calls (strict monotonic deadline polling via `threading.Event`).
- Strict `try/finally` + `BaseException` child process & temp directory cleanup:
  - Every `Popen` is registered before use and cleared ONLY after `wait()` reaps it.
  - Every subprocess runs with an isolated per-node / per-call `TMPDIR` cleaned on exit.
  - All P2P listeners bind `127.0.0.1` with bounded `AddrInUse` retry on dynamic starts.
  - All JSON-RPC probes enforce explicit per-request HTTP timeouts.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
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

import pytest
import requests

from framework.config import (
    ACCOUNT_PRIVATE_1,
    CKB_DEFAULT_CONFIG,
    CKB_MINER_CONFIG,
)
from framework.helper.tx_pool_builder import (
    InputCell,
    OutputSpec,
    TxBuildParams,
    build_transfer_tx,
    calc_tx_hash,
    discover_dev_context,
    mine_empty_blocks,
    mine_tx_to_state,
    wait_tx_pool_synced,
)
from framework.light_fixture import (
    CKB_BIN_ENV_VAR,
    find_free_port,
    resolve_config_path,
)
from framework.rpc import UNSET, RPCClient
from framework.util import create_config_file, get_project_root

T = TypeVar("T")

DEFAULT_BA_ARGS = "0xc8328aabcd9b9e8e64fbc566c4385c3bdeb219d7"
TOKIO_WAIT_MARKER = "Waiting for all tokio tasks to exit..."
_SHANNON_PER_CKB = 10**8
_MAX_PROBE_HTTP_TIMEOUT = 0.5
_DEFAULT_RPC_TIMEOUT = 5.0
_ADDR_IN_USE_PATTERNS = ("addrinuse", "address already in use")
_P2P_ANY_RE = re.compile(r"/ip4/0\.0\.0\.0/tcp/(\d+)")


@dataclass(frozen=True)
class CliResult:
    """Captured result from executing a one-shot `ckb` CLI subcommand."""

    returncode: int
    stdout: str
    stderr: str

    @property
    def combined(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


@dataclass(frozen=True)
class BoundedCliResult:
    """Result from a bounded-timeout CLI run that safely reaps hung processes."""

    returncode: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool

    @property
    def combined(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


@dataclass(frozen=True)
class StartupProbeResult:
    """Result from probing a `ckb run` invocation expected to reject startup."""

    returncode: Optional[int]
    output: str
    hung_on_tokio_exit: bool
    rpc_reachable: bool


@dataclass(frozen=True)
class InitNodeOptions:
    """Options for initializing a `ManagedConfigNode` via `ckb init`."""

    chain: str = "dev"
    ba_arg: Optional[str] = DEFAULT_BA_ARGS
    enable_integration_test: bool = True
    extra_modules: Tuple[str, ...] = ()
    genesis_message: Optional[str] = None
    import_spec: Optional[Path] = None


def resolve_ckb_binary() -> Path:
    """Resolve the `ckb` executable path via `CKB_BIN_PATH` or repo config fallback."""
    env_bin = os.getenv(CKB_BIN_ENV_VAR)
    if env_bin:
        resolved = Path(env_bin).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                f"{CKB_BIN_ENV_VAR} does not point to an executable file: {resolved}"
            )
        return resolved

    cfg_path = resolve_config_path()
    candidate = Path(cfg_path.ckb_bin_path)
    if not candidate.is_absolute():
        candidate = Path(get_project_root()) / candidate
    if candidate.is_dir():
        candidate = candidate / "ckb"
    if not candidate.is_file():
        raise FileNotFoundError(
            f"CKB binary not found at {candidate}; set {CKB_BIN_ENV_VAR}"
        )
    return candidate


def wait_until(
    predicate: Callable[[], T],
    timeout: float = 15.0,
    interval: float = 0.05,
    desc: str = "condition",
) -> T:
    """Poll `predicate` until truthy or monotonic deadline expires without `time.sleep`."""
    assert timeout >= 0, f"timeout must be non-negative, got {timeout!r}"
    deadline = time.monotonic() + timeout
    waiter = threading.Event()
    last_value: Any = None
    while True:
        last_value = predicate()
        now = time.monotonic()
        if last_value:
            return last_value
        remaining = deadline - now
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out ({timeout:.2f}s) waiting for {desc}: {last_value!r}"
            )
        waiter.wait(min(interval, remaining))


class BoundedRPCClient(RPCClient):
    """`RPCClient` subclass enforcing an explicit bounded HTTP timeout on every call."""

    def __init__(
        self,
        url: str,
        *,
        default_timeout: float = _DEFAULT_RPC_TIMEOUT,
    ) -> None:
        super().__init__(url)
        self._default_timeout = default_timeout
        self._deadline_local = threading.local()

    def _effective_timeout(self, timeout: Optional[float]) -> float:
        base = self._default_timeout if timeout is None else float(timeout)
        deadline: Optional[float] = getattr(self._deadline_local, "deadline", None)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RPC deadline budget exhausted before request")
            return max(0.001, min(base, remaining))
        return max(0.001, base)

    @property
    def active_deadline(self) -> Optional[float]:
        """Return the active monotonic deadline budget for this thread, if any."""
        return getattr(self._deadline_local, "deadline", None)

    @contextmanager
    def deadline_budget(self, deadline: float) -> Iterator[None]:
        """Clamp all nested HTTP RPC timeouts within `deadline` (monotonic seconds)."""
        prev = getattr(self._deadline_local, "deadline", None)
        self._deadline_local.deadline = (
            deadline if prev is None else min(prev, deadline)
        )
        try:
            yield
        finally:
            self._deadline_local.deadline = prev

    def call(
        self,
        method: str,
        params: Any,
        try_count: int = 15,
        *,
        timeout: Optional[float] = None,
        verbose: bool = True,
    ) -> Any:
        bounded = self._effective_timeout(timeout)
        has_budget = getattr(self._deadline_local, "deadline", None) is not None
        eff_tries = 1 if has_budget else try_count
        return super().call(
            method, params, try_count=eff_tries, timeout=bounded, verbose=verbose
        )

    def call_raw(
        self,
        payload: Any,
        timeout: Optional[float] = None,
        method: str = "POST",
    ) -> requests.Response:
        return super().call_raw(
            payload, timeout=self._effective_timeout(timeout), method=method
        )

    def call_full(
        self,
        method: str,
        params: Any = UNSET,
        req_id: int = 42,
        timeout: Optional[float] = None,
    ) -> dict:
        return super().call_full(
            method,
            params=params,
            req_id=req_id,
            timeout=self._effective_timeout(timeout),
        )


def rpc_call(
    client: RPCClient,
    method: str,
    params: Sequence[Any] = (),
    *,
    timeout: float = _DEFAULT_RPC_TIMEOUT,
) -> Any:
    """Execute a JSON-RPC call with an explicit HTTP timeout and single-shot semantics."""
    return client.call(
        method,
        list(params),
        try_count=1,
        timeout=timeout,
        verbose=False,
    )


def wait_node_tx_pool_synced(
    client: BoundedRPCClient,
    timeout: float = 15.0,
) -> int:
    """Wait for tx-pool sync under a strict monotonic `deadline_budget`."""
    deadline = time.monotonic() + timeout
    if isinstance(client, BoundedRPCClient) and client.active_deadline is not None:
        deadline = min(deadline, client.active_deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("tx_pool sync deadline budget already exhausted")
    with client.deadline_budget(deadline):
        tip = wait_tx_pool_synced(client, timeout=remaining)
    if time.monotonic() > deadline:
        raise TimeoutError(
            f"tx_pool sync completed after deadline ({timeout:.2f}s) expired"
        )
    return tip


def allocate_port_pair() -> Tuple[int, int]:
    """Allocate two distinct free loopback TCP ports `(rpc_port, p2p_port)`."""
    first = find_free_port("127.0.0.1")
    second = find_free_port("127.0.0.1")
    while second == first:
        second = find_free_port("127.0.0.1")
    return first, second


def is_tcp_listening(host: str, port: int) -> bool:
    """Return True if a local TCP socket accepts connections on `(host, port)`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        return probe.connect_ex((host, port)) == 0


def _reap_process_strict(
    proc: subprocess.Popen,
    *,
    graceful: bool = False,
    timeout: float = 10.0,
) -> Optional[int]:
    """Stop and reap `proc`; escalate to `SIGKILL` on timeout or `BaseException`."""
    if proc.poll() is not None:
        return proc.returncode
    try:
        if graceful:
            proc.terminate()
            try:
                return proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            proc.kill()
        return proc.wait(timeout=max(timeout, 10.0))
    except BaseException:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        raise


def _make_subprocess_env(
    tmpdir: Path,
    extra_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    tmpdir.mkdir(parents=True, exist_ok=True)
    effective = os.environ.copy()
    if extra_env:
        effective.update(extra_env)
    effective["TMPDIR"] = str(tmpdir)
    return effective


def run_ckb_cli(
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    stdin_text: Optional[str] = None,
    timeout: float = 30.0,
) -> CliResult:
    """Run a one-shot `ckb` subcommand with isolated `TMPDIR` and guaranteed cleanup."""
    cmd = [str(resolve_ckb_binary()), *args]
    isolated_tmp = Path(tempfile.mkdtemp(prefix="cfg_cli_tmp_"))
    try:
        effective_env = _make_subprocess_env(isolated_tmp, env)
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=effective_env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CliResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )
    finally:
        shutil.rmtree(isolated_tmp, ignore_errors=True)


def run_ckb_cli_bounded(
    args: Sequence[str],
    *,
    timeout: float = 6.0,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    tmpdir: Optional[Path] = None,
) -> BoundedCliResult:
    """Run a `ckb` CLI command that may hang; kill with `-9`, reap, and clean `TMPDIR`."""
    owns_tmp = tmpdir is None
    isolated_tmp = tmpdir or Path(tempfile.mkdtemp(prefix="cfg_bounded_tmp_"))
    stdout_path = isolated_tmp / "_bounded_stdout.log"
    stderr_path = isolated_tmp / "_bounded_stderr.log"
    timed_out = False
    returncode: Optional[int] = None
    try:
        with (
            open(stdout_path, "wb") as out_f,
            open(stderr_path, "wb") as err_f,
        ):
            # Do NOT use `with subprocess.Popen(...)`: Python 3.12's `Popen.__exit__`
            # calls unbounded `wait(None)` on `SystemExit` and hangs on stuck children.
            # pylint: disable=consider-using-with
            proc = subprocess.Popen(
                [str(resolve_ckb_binary()), *args],
                cwd=str(cwd) if cwd is not None else None,
                env=_make_subprocess_env(isolated_tmp, env),
                stdout=out_f,
                stderr=err_f,
            )
            try:
                try:
                    returncode = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    returncode = _reap_process_strict(
                        proc, graceful=False, timeout=10.0
                    )
            finally:
                if proc.poll() is None:
                    _reap_process_strict(proc, graceful=False, timeout=10.0)
        return BoundedCliResult(
            returncode=returncode,
            stdout=stdout_path.read_text(encoding="utf-8", errors="ignore"),
            stderr=stderr_path.read_text(encoding="utf-8", errors="ignore"),
            timed_out=timed_out,
        )
    finally:
        if owns_tmp:
            shutil.rmtree(isolated_tmp, ignore_errors=True)


def _inject_modules(ckb_toml_path: Path, modules_to_add: Sequence[str]) -> None:
    """Insert missing RPC modules into `modules = [...]` in `ckb.toml`."""
    if not modules_to_add:
        return
    text = ckb_toml_path.read_text(encoding="utf-8")
    for mod in modules_to_add:
        quoted = f'"{mod}"'
        if quoted not in text:
            text = text.replace("modules = [", f"modules = [{quoted}, ", 1)
    ckb_toml_path.write_text(text, encoding="utf-8")


def _set_isolated_network_defaults(ckb_toml_path: Path) -> None:
    """Bind P2P strictly to `127.0.0.1` and disable ambient outbound auto-dial."""
    text = ckb_toml_path.read_text(encoding="utf-8")
    text = _P2P_ANY_RE.sub(r"/ip4/127.0.0.1/tcp/\1", text)
    text = text.replace(
        "connect_outbound_interval_secs = 15",
        "connect_outbound_interval_secs = 0",
    )
    ckb_toml_path.write_text(text, encoding="utf-8")


def _is_addr_in_use_text(log_text: str) -> bool:
    lowered = log_text.lower()
    return any(token in lowered for token in _ADDR_IN_USE_PATTERNS)


class ManagedConfigNode:  # pylint: disable=too-many-instance-attributes
    """Managed single `ckb` instance with leak-proof reaping, isolated `TMPDIR` & retries."""

    def __init__(
        self,
        root_dir: Path,
        rpc_port: int,
        p2p_port: int,
        *,
        dynamic_ports: bool = True,
    ) -> None:
        self.root_dir = root_dir
        self.rpc_port = rpc_port
        self.p2p_port = p2p_port
        self._dynamic_ports = dynamic_ports
        self.rpc_url = f"http://127.0.0.1:{rpc_port}"
        self.client = BoundedRPCClient(self.rpc_url)
        self.log_path = root_dir / "node_stdout.log"
        self.stderr_path = root_dir / "node_stderr.log"
        self.proc_tmpdir = root_dir / "_proc_tmp"
        self._process: Optional[subprocess.Popen] = None
        self._tracked_processes: List[subprocess.Popen] = []
        self._log_handle = None
        self._stderr_handle = None
        self._run_log_offset = 0

    @property
    def rpc(self) -> BoundedRPCClient:
        """Bounded JSON-RPC client alias ensuring zero `timeout=None` requests."""
        return self.client

    @property
    def ckb_toml(self) -> Path:
        return self.root_dir / "ckb.toml"

    @property
    def dev_spec_toml(self) -> Path:
        return self.root_dir / "specs" / "dev.toml"

    def read_stdout(self) -> str:
        """Return captured stdout text of the node process."""
        if not self.log_path.is_file():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="ignore")

    def read_stderr(self) -> str:
        """Return captured stderr text of the node process."""
        if not self.stderr_path.is_file():
            return ""
        return self.stderr_path.read_text(encoding="utf-8", errors="ignore")

    def read_log(self) -> str:
        """Return combined captured stdout + stderr text of the node."""
        return self.read_stdout() + self.read_stderr()

    def read_toml_text(self) -> str:
        """Return raw `ckb.toml` text."""
        return self.ckb_toml.read_text(encoding="utf-8")

    def write_toml_text(self, content: str) -> None:
        """Overwrite `ckb.toml` with raw TOML text."""
        self.ckb_toml.write_text(content, encoding="utf-8")

    def _register_proc(self, proc: subprocess.Popen) -> None:
        self._tracked_processes.append(proc)

    def _unregister_proc(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None and proc in self._tracked_processes:
            self._tracked_processes.remove(proc)

    def _close_log_handle(self) -> None:
        try:
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                finally:
                    self._log_handle = None
        finally:
            if self._stderr_handle is not None:
                try:
                    self._stderr_handle.close()
                finally:
                    self._stderr_handle = None

    def _reallocate_dynamic_ports(self) -> None:
        """Replace current RPC & P2P ports in `ckb.toml` after a dynamic bind race."""
        old_rpc = self.rpc_port
        old_p2p = self.p2p_port
        new_rpc, new_p2p = allocate_port_pair()
        text = self.read_toml_text()
        text = text.replace(f"127.0.0.1:{old_rpc}", f"127.0.0.1:{new_rpc}")
        text = text.replace(f"/tcp/{old_p2p}", f"/tcp/{new_p2p}")
        self.write_toml_text(text)
        self.rpc_port = new_rpc
        self.p2p_port = new_p2p
        self.rpc_url = f"http://127.0.0.1:{new_rpc}"
        self.client = BoundedRPCClient(self.rpc_url)

    def _probe_tip(self, timeout: float = _MAX_PROBE_HTTP_TIMEOUT) -> Optional[int]:
        try:
            resp = self.client.call_full(
                "get_tip_block_number",
                [],
                timeout=max(0.05, min(_MAX_PROBE_HTTP_TIMEOUT, timeout)),
            )
            if isinstance(resp, dict) and "result" in resp:
                return int(resp["result"], 16)
        except (requests.RequestException, ValueError, KeyError):
            return None
        return None

    def _start_single_attempt(
        self,
        *,
        extra_args: Sequence[str],
        env: Optional[Dict[str, str]],
        timeout: float,
        cwd: Optional[Path],
    ) -> int:
        assert self._process is None, "ManagedConfigNode process is already running"
        cmd = [str(resolve_ckb_binary()), "run", "-C", str(self.root_dir), *extra_args]
        effective_env = _make_subprocess_env(self.proc_tmpdir, env)
        run_log = self.root_dir / "data" / "logs" / "run.log"
        self._run_log_offset = run_log.stat().st_size if run_log.is_file() else 0

        # pylint: disable=consider-using-with
        self._log_handle = open(self.log_path, "wb")
        try:
            self._stderr_handle = open(self.stderr_path, "wb")
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd is not None else str(self.root_dir),
                env=effective_env,
                stdout=self._log_handle,
                stderr=self._stderr_handle,
            )
        except BaseException:
            self._close_log_handle()
            raise
        self._register_proc(proc)
        self._process = proc
        try:
            return self.wait_ready(timeout=timeout)
        except BaseException:
            self.stop_graceful()
            raise

    def start(
        self,
        *,
        extra_args: Sequence[str] = (),
        env: Optional[Dict[str, str]] = None,
        timeout: float = 20.0,
        cwd: Optional[Path] = None,
    ) -> int:
        """Launch `ckb run` and wait until ready; retries dynamic-port `AddrInUse` races."""
        max_attempts = 3 if self._dynamic_ports else 1
        for attempt in range(1, max_attempts + 1):
            try:
                return self._start_single_attempt(
                    extra_args=extra_args,
                    env=env,
                    timeout=timeout,
                    cwd=cwd,
                )
            except RuntimeError as exc:
                if (
                    self._dynamic_ports
                    and attempt < max_attempts
                    and _is_addr_in_use_text(str(exc))
                ):
                    self._reallocate_dynamic_ports()
                    continue
                raise
        raise RuntimeError("Failed to start ManagedConfigNode after bind retries")

    def _is_ctrlc_ready(self) -> bool:
        """Return True once CKB has installed its `ctrlc` handler (`Waiting exit signal...`)."""
        stdout_text = self.read_log()
        if "Waiting exit signal..." in stdout_text:
            return True
        run_log = self.root_dir / "data" / "logs" / "run.log"
        if run_log.is_file():
            with open(run_log, "rb") as handle:
                handle.seek(min(self._run_log_offset, run_log.stat().st_size))
                new_run_text = handle.read().decode("utf-8", errors="ignore")
            if "Waiting exit signal..." in new_run_text:
                return True
        toml_text = self.read_toml_text()
        if 'filter = "off"' in toml_text or 'filter = "error"' in toml_text:
            try:
                resp = self.client.call_full(
                    "tx_pool_ready",
                    [],
                    timeout=_MAX_PROBE_HTTP_TIMEOUT,
                )
                return isinstance(resp, dict) and resp.get("result") is True
            except requests.RequestException:
                return False
        return False

    def wait_ready(self, timeout: float = 20.0) -> int:
        """Poll until JSON-RPC and graceful shutdown handler are ready."""
        assert self._process is not None
        deadline = time.monotonic() + timeout

        def _ready() -> Optional[Tuple[bool, int]]:
            assert self._process is not None
            if self._process.poll() is not None:
                raise RuntimeError(
                    f"CKB exited early with code {self._process.returncode}.\n"
                    f"Log:\n{self.read_log()[-2000:]}"
                )
            remaining = max(0.05, deadline - time.monotonic())
            tip = self._probe_tip(timeout=remaining)
            if tip is not None and self._is_ctrlc_ready():
                return (True, tip)
            return None

        matched = wait_until(_ready, timeout=timeout, desc=f"RPC {self.rpc_url} ready")
        assert matched is not None
        return matched[1]

    def stop_graceful(self, timeout: float = 15.0) -> Optional[int]:
        """Send `SIGTERM` and wait for clean shutdown; clears handle only after reaping."""
        proc = self._process
        exit_code: Optional[int] = None
        try:
            if proc is not None:
                exit_code = _reap_process_strict(proc, graceful=True, timeout=timeout)
                if proc.poll() is not None:
                    self._unregister_proc(proc)
                    self._process = None
        finally:
            self._close_log_handle()
        return exit_code

    def kill_hard(self) -> Optional[int]:
        """Send `SIGKILL` immediately; clears handle only after process is reaped."""
        proc = self._process
        exit_code: Optional[int] = None
        try:
            if proc is not None:
                exit_code = _reap_process_strict(proc, graceful=False, timeout=10.0)
                if proc.poll() is not None:
                    self._unregister_proc(proc)
                    self._process = None
        finally:
            self._close_log_handle()
        return exit_code

    def _poll_failure_process(
        self,
        proc: subprocess.Popen,
        probe_log: Path,
        expected_markers: Sequence[str],
        timeout: float,
    ) -> Tuple[Optional[int], bool, bool]:
        """Observe failure process across a complete window after Tokio hang log."""
        deadline = time.monotonic() + timeout
        waiter = threading.Event()
        tokio_observed_at: Optional[float] = None
        hang_observe_window = 1.5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return proc.returncode, False, False
            remaining = max(0.05, deadline - time.monotonic())
            if self._probe_tip(timeout=remaining) is not None:
                return None, False, True
            text = probe_log.read_text(encoding="utf-8", errors="ignore")
            has_markers = bool(expected_markers) and all(
                marker in text for marker in expected_markers
            )
            if has_markers and TOKIO_WAIT_MARKER in text:
                if tokio_observed_at is None:
                    tokio_observed_at = time.monotonic()
                elif time.monotonic() - tokio_observed_at >= hang_observe_window:
                    # Confirmed alive & RPC unreachable across the full observation window.
                    if proc.poll() is not None:
                        return proc.returncode, False, False
                    if self._probe_tip(timeout=0.3) is not None:
                        return None, False, True
                    return None, True, False
            waiter.wait(min(0.05, max(0.0, deadline - time.monotonic())))
        # Deadline expired before a full observation window completed: never infer hung=True.
        return proc.poll(), False, False

    def probe_startup_failure(
        self,
        *,
        extra_args: Sequence[str] = (),
        expected_markers: Sequence[str] = (),
        env: Optional[Dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> StartupProbeResult:
        """Launch `ckb run` expected to reject startup; registers & reaps process safely."""
        assert self._process is None, "Stop existing process before probing failure"
        cmd = [str(resolve_ckb_binary()), "run", "-C", str(self.root_dir), *extra_args]
        effective_env = _make_subprocess_env(self.proc_tmpdir, env)

        probe_log = self.root_dir / "probe_failure.log"
        # pylint: disable=consider-using-with
        handle = open(probe_log, "wb")
        proc: Optional[subprocess.Popen] = None
        try:
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.root_dir),
                    env=effective_env,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                )
                self._register_proc(proc)
                returncode, hung_on_tokio, rpc_reachable = self._poll_failure_process(
                    proc, probe_log, expected_markers, timeout
                )
                if proc.poll() is None:
                    _reap_process_strict(
                        proc,
                        graceful=rpc_reachable,
                        timeout=10.0,
                    )
                    if not hung_on_tokio and not rpc_reachable:
                        returncode = proc.returncode
                self._unregister_proc(proc)
            finally:
                if proc is not None and proc.poll() is None:
                    try:
                        _reap_process_strict(proc, graceful=False, timeout=10.0)
                    finally:
                        self._unregister_proc(proc)
        finally:
            handle.close()

        output = probe_log.read_text(encoding="utf-8", errors="ignore")
        return StartupProbeResult(
            returncode=returncode,
            output=output,
            hung_on_tokio_exit=hung_on_tokio,
            rpc_reachable=rpc_reachable,
        )

    def mine_blocks(self, count: int, timeout: float = 15.0) -> List[str]:
        """Mine `count` empty blocks via `generate_block` and wait for tx-pool sync."""
        with self.client.deadline_budget(time.monotonic() + max(timeout, count * 3.0)):
            hashes = mine_empty_blocks(self.client, count, timeout=timeout)
            wait_node_tx_pool_synced(self.client, timeout=timeout)
        return hashes

    def cleanup(self) -> None:
        """Reap main and all tracked helper processes, close logs, and remove `proc_tmpdir`."""
        try:
            self.stop_graceful()
        finally:
            for proc in list(self._tracked_processes):
                try:
                    _reap_process_strict(proc, graceful=False, timeout=10.0)
                finally:
                    self._unregister_proc(proc)
            self._close_log_handle()
            shutil.rmtree(self.proc_tmpdir, ignore_errors=True)


class ConfigNodeFactory:
    """Factory creating isolated `ManagedConfigNode` instances with guaranteed cleanup."""

    def __init__(self, stack: ExitStack, base_dir: Path) -> None:
        self._stack = stack
        self._base_dir = base_dir
        self._counter = 0

    def _next_dir(self, prefix: str) -> Path:
        self._counter += 1
        target = self._base_dir / f"{prefix}_{self._counter}"
        target.mkdir(parents=True, exist_ok=False)
        return target

    def register(self, node: ManagedConfigNode) -> ManagedConfigNode:
        """Register `node` on the teardown `ExitStack` so it is always reaped."""
        self._stack.callback(node.cleanup)
        return node

    def init_node(
        self,
        name: str = "node",
        options: Optional[InitNodeOptions] = None,
    ) -> ManagedConfigNode:
        """Run `ckb init` into an isolated temp directory with dynamic free ports."""
        opts = options or InitNodeOptions()
        root_dir = self._next_dir(name)
        rpc_port, p2p_port = allocate_port_pair()
        args: List[str] = [
            "init",
            "-C",
            str(root_dir),
            "--chain",
            opts.chain,
            "--rpc-port",
            str(rpc_port),
            "--p2p-port",
            str(p2p_port),
        ]
        if opts.ba_arg is not None:
            args.extend(["--ba-arg", opts.ba_arg])
        if opts.genesis_message is not None:
            args.extend(["--genesis-message", opts.genesis_message])
        if opts.import_spec is not None:
            args.extend(["--import-spec", str(opts.import_spec)])

        res = run_ckb_cli(args)
        assert (
            res.returncode == 0
        ), f"ckb init failed (code={res.returncode}):\n{res.combined}"

        modules = list(opts.extra_modules)
        if opts.enable_integration_test and "IntegrationTest" not in modules:
            modules.append("IntegrationTest")
        _inject_modules(root_dir / "ckb.toml", modules)
        _set_isolated_network_defaults(root_dir / "ckb.toml")

        node = ManagedConfigNode(
            root_dir=root_dir,
            rpc_port=rpc_port,
            p2p_port=p2p_port,
            dynamic_ports=True,
        )
        return self.register(node)

    def create_from_template(
        self,
        template_version: str,
        name: str = "tpl_node",
        spec_source: Optional[Path] = None,
        extra_config: Optional[Dict[str, Any]] = None,
    ) -> ManagedConfigNode:
        """Render `source/template/ckb/<version>/ckb.toml.j2` into an isolated dir."""
        root_dir = self._next_dir(name)
        rpc_port, p2p_port = allocate_port_pair()
        project_root = Path(get_project_root())

        ckb_cfg = dict(CKB_DEFAULT_CONFIG)
        ckb_cfg["ckb_rpc_listen_address"] = f"127.0.0.1:{rpc_port}"
        ckb_cfg["ckb_network_listen_addresses"] = [f"/ip4/127.0.0.1/tcp/{p2p_port}"]
        ckb_cfg["ckb_network_connect_outbound_interval_secs"] = 0
        ckb_cfg["ckb_network_discovery_local_address"] = "false"
        ckb_cfg["ckb_chain_spec"] = '{ file = "dev.toml" }'
        ckb_cfg["ckb_rpc_modules"] = [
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
        if extra_config:
            ckb_cfg.update(extra_config)

        create_config_file(
            ckb_cfg,
            f"source/template/ckb/{template_version}/ckb.toml.j2",
            str(root_dir / "ckb.toml"),
        )
        create_config_file(
            dict(CKB_MINER_CONFIG),
            f"source/template/ckb/{template_version}/ckb-miner.toml.j2",
            str(root_dir / "ckb-miner.toml"),
        )
        spec_src = (
            spec_source
            if spec_source is not None
            else project_root
            / "source"
            / "template"
            / "ckb"
            / "v210"
            / "specs"
            / "dev.toml"
        )
        shutil.copy2(spec_src, root_dir / "dev.toml")
        shutil.copy2(
            project_root / "source" / "template" / "ckb" / "default.db-options",
            root_dir / "default.db-options",
        )
        node = ManagedConfigNode(
            root_dir=root_dir,
            rpc_port=rpc_port,
            p2p_port=p2p_port,
            dynamic_ports=True,
        )
        return self.register(node)


def send_and_optionally_commit_transfer(
    node: ManagedConfigNode,
    input_cell: InputCell,
    *,
    amount_ckb: int = 100,
    commit: bool = True,
) -> Tuple[str, InputCell, InputCell]:
    """Send a real signed secp256k1 transfer splitting `input_cell` into two live outputs."""
    ctx = discover_dev_context(node.client)
    amount_shannon = amount_ckb * _SHANNON_PER_CKB
    fee = 5_000
    change_shannon = input_cell.capacity - amount_shannon - fee
    assert change_shannon >= 61 * _SHANNON_PER_CKB, "Insufficient change capacity"

    transfer_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[input_cell],
            fee=fee,
            outputs=[
                OutputSpec(capacity=amount_shannon, lock=ctx.account2_cell.lock),
                OutputSpec(capacity=change_shannon, lock=input_cell.lock),
            ],
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = calc_tx_hash(transfer_tx)
    sent_hash = rpc_call(node.client, "send_transaction", [transfer_tx, "passthrough"])
    assert sent_hash == tx_hash

    if commit:
        with node.client.deadline_budget(time.monotonic() + 20.0):
            mine_tx_to_state(node.client, tx_hash, "committed")
            wait_node_tx_pool_synced(node.client)

    recipient_cell = InputCell(
        tx_hash=tx_hash,
        index=0,
        capacity=amount_shannon,
        lock=ctx.account2_cell.lock,
    )
    change_cell = InputCell(
        tx_hash=tx_hash,
        index=1,
        capacity=change_shannon,
        lock=input_cell.lock,
    )
    return tx_hash, recipient_cell, change_cell


@contextmanager
def managed_temp_dir(prefix: str = "cfg_v2_") -> Iterator[Path]:
    """Create and always remove a temporary workspace directory."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def cfg_node_factory(tmp_path: Path) -> Iterator[ConfigNodeFactory]:
    """Per-test factory guaranteeing every spawned `ckb` process is reaped on exit."""
    with ExitStack() as stack:
        yield ConfigNodeFactory(stack=stack, base_dir=tmp_path)
