"""Lightweight single-node dev fixture and JSON-RPC assertion helpers.

Wraps `CkbNode.init_dev_by_port` to launch an isolated single dev node on
dynamically allocated free ports, pre-mine a small number of blocks (default
15, sufficient for `cellbase_maturity`), preserve diagnostic logs on failure,
and tear down only its own child process without touching unrelated nodes.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any, Dict, Iterator, Optional

import requests

from framework.helper.miner import make_tip_height_number, wait_for_indexer
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.util import get_project_root

DEFAULT_PREMINE_BLOCKS = 15
CKB_BIN_ENV_VAR = "CKB_BIN_PATH"


def find_free_port(host: str = "127.0.0.1") -> int:
    """Allocate an available TCP port bound on `host`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return int(sock.getsockname()[1])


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


def wait_rpc_ready(node: CkbNode, timeout: float = 20.0) -> int:
    """Poll `get_tip_block_number` until the node responds or timeout elapses."""
    deadline = time.monotonic() + timeout
    last_error: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            resp = node.getClient().call_full("get_tip_block_number", [], timeout=1.0)
            if "result" in resp:
                return int(resp["result"], 16)
        except (requests.RequestException, ValueError, KeyError) as exc:
            last_error = exc
        time.sleep(0.1)
    raise TimeoutError(
        f"CKB node RPC {node.rpcUrl} did not become ready within {timeout}s "
        f"(last error: {last_error})"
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


class LightDevNode:
    """Managed single dev node with isolated ports, fast boot, and safe teardown."""

    def __init__(self, options: Optional[LightNodeOptions] = None):
        self.options = options or LightNodeOptions()
        self.rpc_port = self.options.rpc_port or find_free_port()
        self.p2p_port = self.options.p2p_port or find_free_port()
        while self.p2p_port == self.rpc_port:
            self.p2p_port = find_free_port()

        self.config_path = resolve_config_path(self.options.config_path)
        dec_dir = f"light_dev/{self.options.name}_{self.rpc_port}"
        self.node = CkbNode.init_dev_by_port(
            self.config_path,
            dec_dir,
            self.rpc_port,
            self.p2p_port,
        )
        self._process: Optional[subprocess.Popen] = None
        self._log_file = None

    @property
    def client(self):
        return self.node.getClient()

    @property
    def rpc_url(self) -> str:
        return self.node.rpcUrl

    def start(self) -> CkbNode:
        """Prepare config, start `./ckb run --indexer`, wait ready, and premine."""
        overrides = dict(self.options.ckb_config_overrides or {})
        self.node.prepare(other_ckb_config=overrides)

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

        wait_rpc_ready(self.node, timeout=self.options.ready_timeout)
        if self.options.premine_blocks > 0:
            make_tip_height_number(self.node, self.options.premine_blocks)
        if self.options.wait_indexer:
            wait_for_indexer(
                self.node,
                self.options.premine_blocks,
                timeout=self.options.ready_timeout,
            )
        return self.node

    def stop(self, save_logs: bool = False, clean: bool = True) -> Optional[Path]:
        """Stop only this node's process, optionally archive logs, and clean tmp."""
        self.node.stop_miner()
        if self._process is not None:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=5)
            self._process = None
        self.node.ckb_pid = -1

        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

        backup_dir: Optional[Path] = None
        if save_logs:
            backup_dir = backup_node_logs(self.node, self.options.name)

        if clean and os.path.exists(self.node.ckb_dir):
            shutil.rmtree(self.node.ckb_dir, ignore_errors=True)
        return backup_dir


@contextmanager
def light_dev_node(
    options: Optional[LightNodeOptions] = None,
    keep_logs_on_error: bool = True,
) -> Iterator[CkbNode]:
    """Context manager that yields a pre-mined `CkbNode` and guarantees cleanup."""
    managed = LightDevNode(options=options)
    failed = False
    try:
        yield managed.start()
    except Exception:
        failed = True
        raise
    finally:
        managed.stop(save_logs=failed and keep_logs_on_error, clean=True)
