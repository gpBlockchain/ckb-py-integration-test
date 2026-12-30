# pylint: disable=too-many-lines
"""Domain 5 (FG-SUB-04) Subscription config switches, ports, Notify/Logger & WS Keepalive suite.

Covers the exact 14 atomic test points assigned to `FG-SUB-04` in
`docs/test-design/domains/subscription.md` and `docs/test-design/rpc/subscription_ws_tcp.md`:
- L1 Core (11 points): `SUB-CFG-01` .. `SUB-CFG-10`, `SUB-ST-12`.
- L2 Full (3 points): `SUB-CFG-11`, `SUB-CFG-12`, `SUB-ST-11`.

Locks `FIND-SUB-01` (disabled module `-32601` vs `-4`), `FIND-SUB-04` (WS/TCP port conflict
silent degradation), `FIND-SUB-07` (WS/TCP `rpc_batch_limit` bypass & WS 19s Ping / 60s Idle
Close vs TCP long idle), and `FIND-SUB-08` (non-mining mode silences `proposed_transaction`).
Zero blind sleep calls and zero legacy telnet dependencies.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
import socket
import stat
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
import requests

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
    TxBuildParams,
    build_rbf_replacement_tx,
    build_transfer_tx,
    calc_tx_hash,
    discover_dev_context,
    mine_tx_to_state,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import (
    ChildProcessExitedError,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
)
from framework.rpc import RPCClient
from framework.subscription_asserter import (
    ALL_TOPICS,
    SubscriptionAsserter,
    assert_subscription_id,
    decode_push_frame,
)
from framework.subscription_client import (
    BaseSubscriptionClient,
    WsClientOptions,
    WsSubscriptionClient,
)
from test_cases.subscription_v2.conftest import (
    DEFAULT_SUB_MODULES,
    SubNodeHandle,
    SubNodeSpec,
    connect_and_sync_sub_pair,
    generate_distinct_blocks,
    managed_sub_node,
)

pytestmark = [pytest.mark.domain_subscription]

WS_LISTEN_MARKER = "Listen WebSocket RPCServer on address:"
TCP_LISTEN_MARKER = "Listen TCP RPCServer on address:"
HTTP_LISTEN_MARKER = "Listen HTTP RPCServer on address:"
DUMMY_SUB_ID = "0x" + "0" * 32


@dataclass(frozen=True)
class _PortModesEnv:
    """Shared L1 nodes covering none, WS-only, TCP-only, and dual-enabled ports."""

    none_node: SubNodeHandle
    ws_only: SubNodeHandle
    tcp_only: SubNodeHandle
    dual_node: SubNodeHandle


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""


def _has_active_toml_key(toml_path: Path, key: str) -> bool:
    for line in _read_text(toml_path).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(f"{key} =") or stripped.startswith(f"{key}="):
            return True
    return False


def _is_tcp_connectable(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.3)
        return probe.connect_ex((host, port)) == 0


@contextmanager
def _occupied_tcp_listener(
    host: str = "127.0.0.1",
) -> Iterator[Tuple[socket.socket, int]]:
    """Bind and listen on an ephemeral TCP port to simulate an external port conflict."""
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind((host, 0))
        blocker.listen(1)
        yield blocker, int(blocker.getsockname()[1])
    finally:
        try:
            blocker.close()
        except OSError:
            pass


def _wait_decoded_push(
    client: BaseSubscriptionClient,
    sub_id: str,
    match_fn: Callable[[Any], bool],
    timeout: float = 10.0,
) -> Any:
    frame = client.wait_push(
        sub_id=sub_id,
        predicate=lambda raw: match_fn(decode_push_frame(raw, sub_id).payload),
        timeout=timeout,
    )
    return decode_push_frame(frame, sub_id).payload


def _wait_block_log(
    client: BaseSubscriptionClient,
    sub_id: str,
    block_hash: str,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    return _wait_decoded_push(
        client,
        sub_id,
        lambda payload: (
            isinstance(payload, dict)
            and payload.get("target") == "ckb_chain::verify"
            and block_hash in str(payload.get("message", ""))
        ),
        timeout=timeout,
    )


def _assert_all_six_topics_live(
    node: SubNodeHandle, client: BaseSubscriptionClient
) -> None:
    """Subscribe all 6 topics, trigger 1 block, reconcile pushes, and unsubscribe cleanly."""
    asserter = SubscriptionAsserter(node.client)
    sub_ids = {
        topic: assert_subscription_id(client.subscribe(topic)) for topic in ALL_TOPICS
    }
    assert len(set(sub_ids.values())) == len(ALL_TOPICS)

    block_hash = node.client.generate_block()
    header = _wait_decoded_push(
        client, sub_ids["new_tip_header"], lambda item: item["hash"] == block_hash
    )
    block = _wait_decoded_push(
        client,
        sub_ids["new_tip_block"],
        lambda item: item["header"]["hash"] == block_hash,
    )
    log_entry = _wait_block_log(client, sub_ids["log"], block_hash)

    asserter.reconcile_header(header)
    asserter.reconcile_block(block)
    asserter.assert_log_entry(log_entry)
    assert header == block["header"]

    for sub_id in sub_ids.values():
        assert client.unsubscribe(sub_id) is True


def _assert_subscribe_unsubscribe_basic(
    node: SubNodeHandle, client: BaseSubscriptionClient
) -> None:
    """Verify basic subscribe -> push reconcile -> unsubscribe(True) -> repeat(False)."""
    asserter = SubscriptionAsserter(node.client)
    sub_id = client.subscribe("new_tip_header")
    block_hash = node.client.generate_block()
    header = _wait_decoded_push(client, sub_id, lambda item: item["hash"] == block_hash)
    asserter.reconcile_header(header)
    assert client.unsubscribe(sub_id) is True
    assert client.unsubscribe(sub_id) is False


def _make_secp_tx(
    dev_ctx: DevGenesisContext,
    utxo: InputCell,
    privkey: str,
    fee: int = 10_000,
) -> Tuple[Dict[str, Any], TxBuildParams, str]:
    params = TxBuildParams(
        inputs=[utxo],
        fee=fee,
        cell_deps=[dev_ctx.secp256k1_dep_group],
        private_key=privkey,
        sign=True,
    )
    tx_dict = build_transfer_tx(params)
    return tx_dict, params, calc_tx_hash(tx_dict)


def _write_executable_script(script_path: Path, body: str) -> Path:
    script_path.write_text(body, encoding="utf-8")
    mode = script_path.stat().st_mode
    script_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def _assert_notify_startup_rejected(notify_cfg: Dict[str, Any], name: str) -> None:
    spec = SubNodeSpec(
        name=name,
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        notify=notify_cfg,
        wait_indexer=False,
        ready_timeout=10.0,
    )
    with pytest.raises(ChildProcessExitedError) as exc_info:
        with managed_sub_node(spec=spec, keep_logs_on_error=False):
            pass
    exc = exc_info.value
    assert exc.returncode != 0
    assert (
        "at least 100" in exc.log_tail.lower()
    ), f"Expected 'at least 100' validation error, got:\n{exc.log_tail}"


def _assert_batch_subscribe_bypass(
    node: SubNodeHandle, client: BaseSubscriptionClient
) -> None:
    """Send 3-item batch on WS/TCP and verify all 3 succeed despite `rpc_batch_limit=2`."""
    asserter = SubscriptionAsserter(node.client)
    batch_req = [
        {
            "id": 101,
            "jsonrpc": "2.0",
            "method": "subscribe",
            "params": ["new_tip_header"],
        },
        {"id": 102, "jsonrpc": "2.0", "method": "ping", "params": []},
        {"id": 103, "jsonrpc": "2.0", "method": "get_tip_block_number", "params": []},
    ]
    batch_resp = client.call_raw(batch_req, timeout=10.0)
    assert isinstance(batch_resp, list) and len(batch_resp) == 3, repr(batch_resp)
    by_id = {item["id"]: item for item in batch_resp}
    assert set(by_id.keys()) == {101, 102, 103}

    sub_id = assert_subscription_id(assert_jsonrpc_result(by_id[101]))
    assert assert_jsonrpc_result(by_id[102]) == "pong"
    tip_hex = assert_jsonrpc_result(by_id[103])
    assert isinstance(tip_hex, str) and tip_hex.startswith("0x")

    block_hash = node.client.generate_block()
    header = _wait_decoded_push(client, sub_id, lambda item: item["hash"] == block_hash)
    asserter.reconcile_header(header)
    assert client.unsubscribe(sub_id) is True


def _wait_tx_push_both(
    clients: Tuple[Tuple[BaseSubscriptionClient, Dict[str, str]], ...],
    topic: str,
    tx_hash: str,
    asserter: SubscriptionAsserter,
) -> None:
    for cli, subs in clients:
        if topic == "rejected_transaction":
            event = _wait_decoded_push(
                cli,
                subs[topic],
                lambda item, h=tx_hash: item[0]["transaction"]["hash"] == h,
            )
            asserter.reconcile_rejected_tx(event, expected_type="RBFRejected")
        else:
            event = _wait_decoded_push(
                cli,
                subs[topic],
                lambda item, h=tx_hash: item["transaction"]["hash"] == h,
            )
            asserter.reconcile_pool_tx(event, topic=topic)


def _assert_tx_lifecycle_pushes(
    node: SubNodeHandle,
    ws_client: BaseSubscriptionClient,
    tcp_client: BaseSubscriptionClient,
) -> None:
    """Verify new_transaction, proposed_transaction, and rejected_transaction on WS & TCP."""
    tx_topics = ("new_transaction", "proposed_transaction", "rejected_transaction")
    clients = (
        (ws_client, {topic: ws_client.subscribe(topic) for topic in tx_topics}),
        (tcp_client, {topic: tcp_client.subscribe(topic) for topic in tx_topics}),
    )
    asserter = SubscriptionAsserter(node.client)

    dev_ctx = discover_dev_context(node.client)
    tx_a, params_a, hash_a = _make_secp_tx(
        dev_ctx, dev_ctx.account1_cell, ACCOUNT_PRIVATE_1, fee=10_000
    )
    assert node.client.send_transaction(tx_a, "passthrough") == hash_a
    _wait_tx_push_both(clients, "new_transaction", hash_a, asserter)

    mine_tx_to_state(node.client, hash_a, "proposed")
    _wait_tx_push_both(clients, "proposed_transaction", hash_a, asserter)

    tx_rbf = build_rbf_replacement_tx(params_a, new_fee=30_000)
    assert node.client.send_transaction(tx_rbf, "passthrough") == calc_tx_hash(tx_rbf)
    _wait_tx_push_both(clients, "rejected_transaction", hash_a, asserter)


def _reconcile_one_block_both(
    clients: Tuple[BaseSubscriptionClient, BaseSubscriptionClient],
    subs: Dict[str, Tuple[str, str]],
    blk_hash: str,
    asserter: SubscriptionAsserter,
) -> float:
    """Wait for `blk_hash` header+block on WS & TCP, reconcile both, and return push timestamp."""
    ws_client, tcp_client = clients
    ws_hdr = _wait_decoded_push(
        ws_client, subs["hdr"][0], lambda item, h=blk_hash: item["hash"] == h
    )
    tcp_hdr = _wait_decoded_push(
        tcp_client, subs["hdr"][1], lambda item, h=blk_hash: item["hash"] == h
    )
    ws_blk = _wait_decoded_push(
        ws_client, subs["blk"][0], lambda item, h=blk_hash: item["header"]["hash"] == h
    )
    tcp_blk = _wait_decoded_push(
        tcp_client, subs["blk"][1], lambda item, h=blk_hash: item["header"]["hash"] == h
    )
    received_at = time.monotonic()
    asserter.reconcile_header(ws_hdr)
    asserter.reconcile_header(tcp_hdr)
    asserter.reconcile_block(ws_blk)
    asserter.reconcile_block(tcp_blk)
    assert ws_hdr == tcp_hdr == ws_blk["header"]
    assert ws_blk == tcp_blk
    return received_at


def _mine_and_reconcile_blocks_both(
    node: SubNodeHandle,
    count: int,
    max_push_latency: Optional[float] = None,
) -> Tuple[str, ...]:
    """Subscribe `new_tip_header`/`new_tip_block` on WS & TCP, mine, and reconcile both."""
    asserter = SubscriptionAsserter(node.client)
    mined: List[str] = []
    with node.open_ws() as ws_client, node.open_tcp() as tcp_client:
        subs = {
            "hdr": (
                ws_client.subscribe("new_tip_header"),
                tcp_client.subscribe("new_tip_header"),
            ),
            "blk": (
                ws_client.subscribe("new_tip_block"),
                tcp_client.subscribe("new_tip_block"),
            ),
        }
        for _ in range(count):
            start_ts = time.monotonic()
            blk_hash = generate_distinct_blocks(node.client, 1)[0]
            received_at = _reconcile_one_block_both(
                (ws_client, tcp_client), subs, blk_hash, asserter
            )
            if max_push_latency is not None:
                elapsed = received_at - start_ts
                assert elapsed < max_push_latency, (
                    f"Subscription push delayed by slow notify script: "
                    f"{elapsed:.3f}s >= {max_push_latency:.3f}s"
                )
            mined.append(blk_hash)
    return tuple(mined)


def _verify_block_log_both(node: SubNodeHandle) -> Tuple[BaseSubscriptionClient, ...]:
    """Subscribe `log` on WS & TCP, mine 1 block, verify `info` log on both, return pushes."""
    asserter = SubscriptionAsserter(node.client)
    with node.open_ws() as ws_client, node.open_tcp() as tcp_client:
        ws_log, tcp_log = ws_client.subscribe("log"), tcp_client.subscribe("log")
        blk_hash = node.client.generate_block()
        ws_entry = _wait_block_log(ws_client, ws_log, blk_hash)
        tcp_entry = _wait_block_log(tcp_client, tcp_log, blk_hash)
        asserter.assert_log_entry(ws_entry)
        asserter.assert_log_entry(tcp_entry)
        assert ws_entry["level"] == "info" and tcp_entry["level"] == "info"
        return (ws_client, tcp_client)


def _assert_ws_no_pong_closes_near_60s(
    ws_no_pong: WsSubscriptionClient, start_mono: float
) -> None:
    """Wait for ~19s server Ping and ~60s idle disconnect when Pong is withheld."""
    first_ping = ws_no_pong.wait_control_frame(kind="ping", timeout=30.0)
    first_elapsed = first_ping.received_at - start_mono
    assert first_ping.kind == "ping"
    assert first_ping.payload == b"ping", f"Unexpected ping payload: {first_ping!r}"
    assert (
        10.0 <= first_elapsed <= 28.0
    ), f"Expected first WS Ping near 19s, got {first_elapsed:.2f}s"

    closed = ws_no_pong.wait_closed(timeout=55.0)
    close_elapsed = time.monotonic() - start_mono
    assert closed is True and ws_no_pong.closed_by_peer is True, (
        f"Expected server-initiated idle close on ws_no_pong "
        f"(reason={ws_no_pong.close_reason!r}, elapsed={close_elapsed:.2f}s)"
    )
    assert (
        50.0 <= close_elapsed <= 72.0
    ), f"Expected WS idle close near 60s, got {close_elapsed:.2f}s"
    pings = [frame for frame in ws_no_pong.control_frames if frame.kind == "ping"]
    assert len(pings) >= 2, f"Expected >=2 pings before idle close, got {pings!r}"


def _assert_log_silent_for_block(
    node: SubNodeHandle, extra_check: Callable[[str], None]
) -> None:
    """Mine 1 block, wait for header sentinel on WS & TCP, and assert zero `log` pushes."""
    with node.open_ws() as ws_client, node.open_tcp() as tcp_client:
        ws_log, ws_hdr = ws_client.subscribe("log"), ws_client.subscribe(
            "new_tip_header"
        )
        tcp_log, tcp_hdr = tcp_client.subscribe("log"), tcp_client.subscribe(
            "new_tip_header"
        )
        blk_hash = node.client.generate_block()
        _wait_decoded_push(ws_client, ws_hdr, lambda item: item["hash"] == blk_hash)
        _wait_decoded_push(tcp_client, tcp_hdr, lambda item: item["hash"] == blk_hash)
        extra_check(blk_hash)
        ws_client.expect_no_push(timeout=0.5, sub_id=ws_log)
        tcp_client.expect_no_push(timeout=0.5, sub_id=tcp_log)


def _sync_tip_to_source(source: SubNodeHandle, target: SubNodeHandle) -> str:
    """Wait until `target` matches `source` tip block and synced tx_pool; return tip hash."""
    tip_num = source.client.get_tip_block_number()
    tip_hash = source.client.get_tip_header()["hash"]
    wait_until(
        lambda: (
            target.client.get_tip_block_number() == tip_num
            and target.client.get_tip_header()["hash"] == tip_hash
            and wait_tx_pool_synced(target.client, timeout=5.0) == tip_num
        ),
        timeout=15.0,
        interval=0.05,
        desc="target node synced to source tip",
    )
    return tip_hash


def _assert_non_mining_rbf_and_topics(
    node_b: SubNodeHandle,
    ws_b: BaseSubscriptionClient,
    b_ws_subs: Dict[str, str],
    dev_ctx: DevGenesisContext,
) -> None:
    """Verify RBF `rejected_transaction` still works on a `mine_mode=false` node."""
    asserter_b = SubscriptionAsserter(node_b.client)
    tx_2, params_2, hash_2 = _make_secp_tx(
        dev_ctx, dev_ctx.account2_cell, ACCOUNT_PRIVATE_2, fee=10_000
    )
    assert node_b.client.send_transaction(tx_2, "passthrough") == hash_2
    _wait_decoded_push(
        ws_b,
        b_ws_subs["new_transaction"],
        lambda item: item["transaction"]["hash"] == hash_2,
    )
    tx_2_rbf = build_rbf_replacement_tx(params_2, new_fee=30_000)
    assert node_b.client.send_transaction(tx_2_rbf, "passthrough") == calc_tx_hash(
        tx_2_rbf
    )
    rej_ev = _wait_decoded_push(
        ws_b,
        b_ws_subs["rejected_transaction"],
        lambda item: item[0]["transaction"]["hash"] == hash_2,
    )
    asserter_b.reconcile_rejected_tx(rej_ev, expected_type="RBFRejected")


@pytest.fixture(scope="module", name="port_modes_env")
def fixture_port_modes_env(request: pytest.FixtureRequest) -> Iterator[_PortModesEnv]:
    """Module-scoped 0-block nodes for none / WS-only / TCP-only / dual port tests."""
    specs = (
        SubNodeSpec(
            name="sub_cfg_ports_none",
            premine_blocks=0,
            enable_ws=False,
            enable_tcp=False,
            wait_indexer=False,
        ),
        SubNodeSpec(
            name="sub_cfg_ports_ws_only",
            premine_blocks=0,
            enable_ws=True,
            enable_tcp=False,
            wait_indexer=False,
        ),
        SubNodeSpec(
            name="sub_cfg_ports_tcp_only",
            premine_blocks=0,
            enable_ws=False,
            enable_tcp=True,
            wait_indexer=False,
        ),
        SubNodeSpec(
            name="sub_cfg_ports_dual",
            premine_blocks=0,
            enable_ws=True,
            enable_tcp=True,
            wait_indexer=False,
        ),
    )
    with ExitStack() as stack:
        handles = tuple(
            stack.enter_context(
                managed_sub_node(spec=spec, keep_logs_on_error=True, request=request)
            )
            for spec in specs
        )
        yield _PortModesEnv(*handles)


# ---------------------------------------------------------------------------
# 1. Module toggle, port configuration & conflict degradation (SUB-CFG-01..05)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-CFG-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-01")
@pytest.mark.known_ckb_bug("FIND-SUB-01")
def test_sub_cfg_01_disabled_subscription_module_returns_32601(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-01 (FIND-SUB-01): Disabled `Subscription` returns `-32601`, not `-4`.

    Source truth (`rpc/src/service_builder.rs:253-263`): `ServiceBuilder::enable_subscription`
    lacks an `else { self.update_disabled_methods("Subscription", meta_io); }` branch.
    When upstream aligns `Subscription` with the other 9 modules, flip `-32601` to `-4`.
    """
    modules_without_sub = [
        mod for mod in DEFAULT_SUB_MODULES if mod not in ("Subscription", "Debug")
    ]
    node = sub_custom_node_factory(
        name="sub_cfg_01_no_sub",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        modules=modules_without_sub,
        wait_indexer=False,
    )
    assert node.ws_port is not None
    ws_http = RPCClient(f"http://{node.rpc_host}:{node.ws_port}")

    # Contrast sentinel: another disabled module (`Debug`) returns -4 RPCModuleIsDisabled.
    assert_jsonrpc_error(
        node.client.call_full("update_main_logger", [{"filter": "info"}]), -4, "Debug"
    )

    with node.open_ws() as ws_client, node.open_tcp() as tcp_client:
        for channel in (node.client, ws_http, ws_client, tcp_client):
            sub_resp = channel.call_full("subscribe", ["new_tip_header"])
            assert sub_resp["error"]["code"] != -4, f"FIND-SUB-01 changed: {sub_resp!r}"
            assert_jsonrpc_error(sub_resp, -32601)

            unsub_resp = channel.call_full("unsubscribe", [DUMMY_SUB_ID])
            assert (
                unsub_resp["error"]["code"] != -4
            ), f"FIND-SUB-01 changed: {unsub_resp!r}"
            assert_jsonrpc_error(unsub_resp, -32601)

        for stream_client in (ws_client, tcp_client):
            assert assert_jsonrpc_result(stream_client.call_full("ping", [])) == "pong"
            assert (
                assert_jsonrpc_result(
                    stream_client.call_full("get_tip_block_number", [])
                )
                == "0x0"
            )


# TEST-MAP: SUB-CFG-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-02")
def test_sub_cfg_02_ws_listen_address_default_none_vs_enabled(
    port_modes_env: _PortModesEnv,
) -> None:
    """SUB-CFG-02: `rpc.ws_listen_address` defaults to disabled and binds WS + HTTP + /ping."""
    none_node = port_modes_env.none_node
    ws_only = port_modes_env.ws_only

    assert not _has_active_toml_key(Path(none_node.ckb_toml_path), "ws_listen_address")
    none_log = _read_text(none_node.log_path)
    assert HTTP_LISTEN_MARKER in none_log and WS_LISTEN_MARKER not in none_log
    assert assert_jsonrpc_result(none_node.client.call_full("ping", [])) == "pong"

    assert ws_only.ws_port is not None
    assert _has_active_toml_key(Path(ws_only.ckb_toml_path), "ws_listen_address")
    ws_log = _read_text(ws_only.log_path)
    assert f"{WS_LISTEN_MARKER} {ws_only.rpc_host}:{ws_only.ws_port}" in ws_log
    assert TCP_LISTEN_MARKER not in ws_log

    ping_resp = requests.get(
        f"http://{ws_only.rpc_host}:{ws_only.ws_port}/ping", timeout=5.0
    )
    assert ping_resp.status_code == 200 and ping_resp.text.strip() == "pong"
    ws_http = RPCClient(f"http://{ws_only.rpc_host}:{ws_only.ws_port}")
    assert assert_jsonrpc_result(ws_http.call_full("ping", [])) == "pong"

    with ws_only.open_ws() as ws_client:
        _assert_subscribe_unsubscribe_basic(ws_only, ws_client)


# TEST-MAP: SUB-CFG-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-03")
def test_sub_cfg_03_tcp_listen_address_default_none_vs_enabled(
    port_modes_env: _PortModesEnv,
) -> None:
    """SUB-CFG-03: `rpc.tcp_listen_address` defaults to disabled and binds line-delimited TCP."""
    none_node = port_modes_env.none_node
    tcp_only = port_modes_env.tcp_only

    assert not _has_active_toml_key(Path(none_node.ckb_toml_path), "tcp_listen_address")
    assert TCP_LISTEN_MARKER not in _read_text(none_node.log_path)

    assert tcp_only.tcp_port is not None
    assert _has_active_toml_key(Path(tcp_only.ckb_toml_path), "tcp_listen_address")
    tcp_log = _read_text(tcp_only.log_path)
    assert f"{TCP_LISTEN_MARKER} {tcp_only.rpc_host}:{tcp_only.tcp_port}" in tcp_log
    assert WS_LISTEN_MARKER not in tcp_log

    with tcp_only.open_tcp() as tcp_client:
        _assert_subscribe_unsubscribe_basic(tcp_only, tcp_client)


# TEST-MAP: SUB-CFG-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-04")
def test_sub_cfg_04_single_channel_and_dual_channel_all_six_topics(
    port_modes_env: _PortModesEnv,
) -> None:
    """SUB-CFG-04: WS-only, TCP-only, and dual-enabled nodes independently serve all 6 topics."""
    ws_only, tcp_only, dual = (
        port_modes_env.ws_only,
        port_modes_env.tcp_only,
        port_modes_env.dual_node,
    )
    assert ws_only.ws_port is not None and ws_only.tcp_port is None
    with ws_only.open_ws() as ws_client:
        _assert_all_six_topics_live(ws_only, ws_client)

    assert tcp_only.tcp_port is not None and tcp_only.ws_port is None
    with tcp_only.open_tcp() as tcp_client:
        _assert_all_six_topics_live(tcp_only, tcp_client)

    assert dual.ws_port is not None and dual.tcp_port is not None
    with dual.open_ws() as ws_client, dual.open_tcp() as tcp_client:
        _assert_all_six_topics_live(dual, ws_client)
        _assert_all_six_topics_live(dual, tcp_client)


# TEST-MAP: SUB-CFG-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-05")
@pytest.mark.known_ckb_bug("FIND-SUB-04")
def test_sub_cfg_05_ws_tcp_port_conflict_silent_degradation(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-05 (FIND-SUB-04): Occupied WS or TCP port degrades silently while node stays up.

    Source truth (`rpc/src/server.rs:70-88,133-150`): `ws_listen_address` and `tcp_listen_address`
    absorb bind failures via `.ok()` instead of aborting startup like `listen_address`.
    When upstream makes WS/TCP bind errors fatal, expect `ChildProcessExitedError` instead.
    """
    with _occupied_tcp_listener() as (ws_blocker, occupied_ws_port):
        node_ws = sub_custom_node_factory(
            name="sub_cfg_05_ws_conflict",
            premine_blocks=0,
            enable_ws=True,
            enable_tcp=True,
            ws_port=occupied_ws_port,
            wait_ws=False,
            wait_tcp=True,
            wait_indexer=False,
        )
        assert assert_jsonrpc_result(node_ws.client.call_full("ping", [])) == "pong"
        with node_ws.open_tcp() as tcp_client:
            _assert_subscribe_unsubscribe_basic(node_ws, tcp_client)
        ws_blocker.close()
        wait_until(
            lambda: not _is_tcp_connectable(node_ws.rpc_host, occupied_ws_port),
            timeout=5.0,
            interval=0.05,
            desc="conflicted WS port closed after blocker release",
        )
        assert (
            f"{WS_LISTEN_MARKER} {node_ws.rpc_host}:{occupied_ws_port}"
            not in _read_text(node_ws.log_path)
        )

    with _occupied_tcp_listener() as (tcp_blocker, occupied_tcp_port):
        node_tcp = sub_custom_node_factory(
            name="sub_cfg_05_tcp_conflict",
            premine_blocks=0,
            enable_ws=True,
            enable_tcp=True,
            tcp_port=occupied_tcp_port,
            wait_ws=True,
            wait_tcp=False,
            wait_indexer=False,
        )
        assert assert_jsonrpc_result(node_tcp.client.call_full("ping", [])) == "pong"
        with node_tcp.open_ws() as ws_client:
            _assert_subscribe_unsubscribe_basic(node_tcp, ws_client)
        tcp_blocker.close()
        wait_until(
            lambda: not _is_tcp_connectable(node_tcp.rpc_host, occupied_tcp_port),
            timeout=5.0,
            interval=0.05,
            desc="conflicted TCP port closed after blocker release",
        )
        assert (
            f"{TCP_LISTEN_MARKER} {node_tcp.rpc_host}:{occupied_tcp_port}"
            not in _read_text(node_tcp.log_path)
        )


# ---------------------------------------------------------------------------
# 2. Deprecated RPC switch, rpc_batch_limit & WS/TCP bypass (SUB-CFG-06, 07, ST-12)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-CFG-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-06")
def test_sub_cfg_06_enable_deprecated_rpc_does_not_affect_subscription(
    port_modes_env: _PortModesEnv,
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-06: `rpc.enable_deprecated_rpc` (`false` vs `true`) leaves pub/sub unaffected."""
    default_node = port_modes_env.dual_node
    assert "enable_deprecated_rpc = false" in _read_text(
        Path(default_node.ckb_toml_path)
    )
    with default_node.open_ws() as ws_client, default_node.open_tcp() as tcp_client:
        _assert_subscribe_unsubscribe_basic(default_node, ws_client)
        _assert_subscribe_unsubscribe_basic(default_node, tcp_client)

    dep_node = sub_custom_node_factory(
        name="sub_cfg_06_deprecated_true",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        ckb_config_overrides={"ckb_rpc_enable_deprecated_rpc": "true"},
        wait_indexer=False,
    )
    assert "enable_deprecated_rpc = true" in _read_text(Path(dep_node.ckb_toml_path))
    with dep_node.open_ws() as ws_client, dep_node.open_tcp() as tcp_client:
        _assert_subscribe_unsubscribe_basic(dep_node, ws_client)
        _assert_subscribe_unsubscribe_basic(dep_node, tcp_client)


# TEST-MAP: SUB-CFG-07
# TEST-MAP: SUB-ST-12
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-07", "SUB-ST-12")
@pytest.mark.known_ckb_bug("FIND-SUB-07")
def test_sub_cfg_07_and_st_12_rpc_batch_limit_vs_ws_tcp_bypass(
    port_modes_env: _PortModesEnv,
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-07 & SUB-ST-12 (FIND-SUB-07): `rpc_batch_limit` enforced on HTTP, bypassed on WS/TCP.

    Source truth (`rpc/src/server.rs:275-282` vs `jsonrpc-utils 0.6.0/src/stream.rs:151-154`):
    `rpc_batch_limit` is checked only in the HTTP `handle_jsonrpc` handler (including HTTP POST
    on `ws_listen_address`), whereas WS frames and TCP lines call `rpc.handle_request` directly.
    Also verifies `max_request_body_size` config acceptance alongside `rpc_batch_limit`.
    """
    three_http_batch = [
        {"id": 1, "jsonrpc": "2.0", "method": "ping", "params": []},
        {"id": 2, "jsonrpc": "2.0", "method": "get_tip_block_number", "params": []},
        {"id": 3, "jsonrpc": "2.0", "method": "tx_pool_ready", "params": []},
    ]

    # Default node (rpc_batch_limit unset): 3-item HTTP batch succeeds.
    base_resp = port_modes_env.dual_node.client.call_raw(three_http_batch, timeout=10.0)
    base_resp.raise_for_status()
    assert isinstance(base_resp.json(), list) and len(base_resp.json()) == 3

    limited_node = sub_custom_node_factory(
        name="sub_cfg_07_batch_limit_2",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        ckb_config_overrides={
            "ckb_rpc_batch_limit": 2,
            "ckb_rpc_max_request_body_size": 1_048_576,
        },
        wait_indexer=False,
    )
    rendered_toml = _read_text(Path(limited_node.ckb_toml_path))
    assert "rpc_batch_limit = 2" in rendered_toml
    assert "max_request_body_size = 1048576" in rendered_toml

    assert limited_node.ws_port is not None
    ws_http = RPCClient(f"http://{limited_node.rpc_host}:{limited_node.ws_port}")

    for http_ep in (limited_node.client, ws_http):
        ok_resp = http_ep.call_raw(three_http_batch[:2], timeout=10.0)
        ok_resp.raise_for_status()
        assert isinstance(ok_resp.json(), list) and len(ok_resp.json()) == 2

        err_resp = http_ep.call_raw(three_http_batch, timeout=10.0)
        err_resp.raise_for_status()
        assert_jsonrpc_error(err_resp.json(), -32602, "batch")

    with limited_node.open_ws() as ws_client, limited_node.open_tcp() as tcp_client:
        _assert_batch_subscribe_bypass(limited_node, ws_client)
        _assert_batch_subscribe_bypass(limited_node, tcp_client)


# ---------------------------------------------------------------------------
# 3. `[notify]` timeout bounds & new_block_notify_script (SUB-CFG-08, 09)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-CFG-08
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-08")
def test_sub_cfg_08_notify_tx_timeout_bounds_and_tx_topics(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-08: `[notify].notify_tx_timeout` rejects <100 and serves all tx topics at >=100."""
    _assert_notify_startup_rejected({"notify_tx_timeout": 99}, "sub_cfg_08_tx_99")
    _assert_notify_startup_rejected({"notify_tx_timeout": 0}, "sub_cfg_08_tx_0")

    node_100 = sub_custom_node_factory(
        name="sub_cfg_08_tx_100",
        premine_blocks=5,
        enable_ws=True,
        enable_tcp=True,
        notify={"notify_tx_timeout": 100},
        wait_indexer=False,
    )
    with node_100.open_ws() as ws_client, node_100.open_tcp() as tcp_client:
        _assert_tx_lifecycle_pushes(node_100, ws_client, tcp_client)

    node_5000 = sub_custom_node_factory(
        name="sub_cfg_08_tx_5000",
        premine_blocks=5,
        enable_ws=True,
        enable_tcp=True,
        notify={"notify_tx_timeout": 5000},
        wait_indexer=False,
    )
    assert "notify_tx_timeout = 5000" in _read_text(Path(node_5000.ckb_toml_path))
    with node_5000.open_ws() as ws_client, node_5000.open_tcp() as tcp_client:
        _assert_tx_lifecycle_pushes(node_5000, ws_client, tcp_client)


# TEST-MAP: SUB-CFG-09
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-09")
def test_sub_cfg_09_notify_block_script_and_script_timeout(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
    tmp_path: Path,
) -> None:
    """SUB-CFG-09: `[notify].script_timeout` (<100 rejected) & `new_block_notify_script` parity."""
    _assert_notify_startup_rejected({"script_timeout": 99}, "sub_cfg_09_script_99")

    # (1) Fast callback script receives exact block hashes matching WS/TCP new_tip_block.
    fast_out = tmp_path / "fast_block_hashes.txt"
    fast_script = _write_executable_script(
        tmp_path / "notify_fast.sh",
        f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{fast_out}"\n',
    )
    node_fast = sub_custom_node_factory(
        name="sub_cfg_09_script_fast",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        notify={"script_timeout": 100, "new_block_notify_script": str(fast_script)},
        wait_indexer=False,
    )
    mined_hashes = _mine_and_reconcile_blocks_both(node_fast, count=2)
    recorded = wait_until(
        lambda: (
            lines
            if len(
                lines := [
                    ln.strip() for ln in _read_text(fast_out).splitlines() if ln.strip()
                ]
            )
            >= len(mined_hashes)
            else None
        ),
        timeout=10.0,
        interval=0.05,
        desc="fast new_block_notify_script recorded both hashes",
    )
    assert len(recorded) == len(mined_hashes) and set(recorded) == set(mined_hashes)

    # (2) Slow script (>1500ms timeout, sleeps 3s) logs `timed out` without blocking WS/TCP pushes.
    slow_out = tmp_path / "slow_block_hashes.txt"
    slow_script = _write_executable_script(
        tmp_path / "notify_slow.sh",
        f'#!/bin/sh\nprintf "%s\\n" "$1" >> "{slow_out}"\nsleep 3\n',
    )
    node_slow = sub_custom_node_factory(
        name="sub_cfg_09_script_slow",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        notify={"script_timeout": 1500, "new_block_notify_script": str(slow_script)},
        wait_indexer=False,
    )
    slow_hashes = _mine_and_reconcile_blocks_both(
        node_slow, count=2, max_push_latency=0.8
    )
    wait_until(
        lambda: slow_hashes[0] in _read_text(slow_out),
        timeout=10.0,
        interval=0.05,
        desc="slow notify script started",
    )
    wait_until(
        lambda: "timed out" in _read_text(node_slow.log_path).lower()
        and "notify_slow.sh" in _read_text(node_slow.log_path),
        timeout=10.0,
        interval=0.05,
        desc="CKB logged script_timeout warning",
    )


# TEST-MAP: TPQ-CFG-01
@pytest.mark.atomic_ids("TPQ-CFG-01")
@pytest.mark.l1_core
def test_sub_rpc_client_generate_block_without_pool_module(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """1. 禁用交易池模块，保留出块所需模块。
    2. 对合法和错误参数均验证模块禁用优先，确认仍可正常出块。
    """
    # 1. 禁用交易池模块，保留出块所需模块。
    no_pool_modules = tuple(mod for mod in DEFAULT_SUB_MODULES if mod != "Pool")
    node = sub_custom_node_factory(
        name="sub_no_pool_gen_block",
        premine_blocks=0,
        modules=no_pool_modules,
        enable_ws=True,
        enable_tcp=False,
        wait_indexer=False,
    )

    # 2. 对合法和错误参数均验证模块禁用优先，确认仍可正常出块。
    for params in ([], [1]):
        err = assert_jsonrpc_error(
            node.client.call_full("tx_pool_info", params), -4, "module `Pool`"
        )
        assert "rpc.modules" in err["message"]
    blk_hash = node.client.generate_block()
    assert node.client.get_tip_header()["hash"] == blk_hash


# ---------------------------------------------------------------------------
# 4. `[logger]` filter, CKB_LOG precedence & extra_logger isolation (SUB-CFG-10, 11)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-CFG-10
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-CFG-10")
def test_sub_cfg_10_logger_filter_and_ckb_log_env_precedence(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-10: `[logger].filter` (`off`, selective) and `CKB_LOG` env override precedence."""
    # (1) filter = "off" with no CKB_LOG -> zero `log` pushes despite mined blocks.
    node_off = sub_custom_node_factory(
        name="sub_cfg_10_log_off",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        logger={"filter": "off"},
        wait_indexer=False,
    )
    _assert_log_silent_for_block(node_off, lambda _blk: None)

    # (2) filter = "off" overridden by CKB_LOG="info" -> block info logs arrive.
    node_env = sub_custom_node_factory(
        name="sub_cfg_10_ckb_log_env",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        logger={"filter": "off"},
        env_overrides={"CKB_LOG": "info"},
        wait_indexer=False,
    )
    assert 'filter = "off"' in _read_text(Path(node_env.ckb_toml_path))
    _verify_block_log_both(node_env)

    # (3) Selective filter "error,ckb_chain=info" -> only ckb_chain(<=info) and error logs pass.
    node_sel = sub_custom_node_factory(
        name="sub_cfg_10_selective",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        logger={"filter": "error,ckb_chain=info"},
        wait_indexer=False,
    )
    asserter_sel = SubscriptionAsserter(node_sel.client)
    for cli in _verify_block_log_both(node_sel):
        for raw_push in cli.all_pushes:
            entry = asserter_sel.assert_log_entry(raw_push)
            allowed = entry["level"] == "error" or (
                entry["target"].startswith("ckb_chain")
                and entry["level"] in ("error", "warn", "info")
            )
            assert allowed, f"Log leaked past 'error,ckb_chain=info': {entry!r}"


# TEST-MAP: SUB-CFG-11
@pytest.mark.l2_full
@pytest.mark.atomic_ids("SUB-CFG-11")
def test_sub_cfg_11_logger_output_switches_and_static_extra_logger_isolation(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
    tmp_path: Path,
) -> None:
    """SUB-CFG-11: `log` topic ignores `extra_logger` and works with stdout=false, file=false."""
    # Pre-create `<data_dir>/logs` because CKB skips mkdir when main `log_to_file = false`
    # while static `[logger.extra.probe]` writes to `<data_dir>/logs/probe.log`.
    data_dir = tmp_path / "ckb_data"
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    node = sub_custom_node_factory(
        name="sub_cfg_11_logger_isolation",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        ckb_config_overrides={"ckb_data_dir": str(data_dir)},
        logger={
            "filter": "error",
            "log_to_stdout": False,
            "log_to_file": False,
            "color": True,
            "extra": {"probe": {"filter": "info"}},
        },
        wait_indexer=False,
    )
    rendered_toml = _read_text(Path(node.ckb_toml_path))
    assert "log_to_stdout = false" in rendered_toml
    assert "log_to_file = false" in rendered_toml
    assert "color = true" in rendered_toml and "[logger.extra.probe]" in rendered_toml

    probe_log, run_log = logs_dir / "probe.log", logs_dir / "run.log"

    # Phase 1: extra.probe captures blk_1, while `log` topic remains strictly silent.
    _assert_log_silent_for_block(
        node,
        lambda blk_1: wait_until(
            lambda: blk_1 in _read_text(probe_log),
            timeout=10.0,
            interval=0.05,
            desc="probe.log recorded blk_1 via [logger.extra.probe]",
        ),
    )

    # Phase 2: hot-update main filter -> `log` delivers plain text (no ANSI) despite
    # log_to_stdout=false, log_to_file=false, color=true.
    upd = node.client.call_full("update_main_logger", [{"filter": "info"}])
    assert "error" not in upd, f"update_main_logger failed: {upd!r}"
    _verify_block_log_both(node)
    tip_hash = node.client.get_tip_header()["hash"]
    assert not run_log.exists() and tip_hash not in _read_text(node.log_path)


# ---------------------------------------------------------------------------
# 5. Non-mining node mode & WS 60s keepalive vs TCP idle (SUB-CFG-12, SUB-ST-11)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-CFG-12
@pytest.mark.l2_full
@pytest.mark.atomic_ids("SUB-CFG-12")
@pytest.mark.known_ckb_bug("FIND-SUB-08")
def test_sub_cfg_12_no_block_assembler_silences_proposed_transaction(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-CFG-12 (FIND-SUB-08): Node without `[block_assembler]` (`mine_mode=false`).

    Source truth (`tx-pool/src/process.rs:1069`): `_update_tx_pool_for_reorg` skips proposal
    promotion when `mine_mode == false`, so `proposed_transaction` stays silent on Node B while
    `new_tip_header`, `new_tip_block`, `new_transaction`, `rejected_transaction`, and `log` all
    deliver normally.
    """
    node_a = sub_custom_node_factory(
        name="sub_cfg_12_mining_a",
        premine_blocks=5,
        enable_ws=True,
        enable_tcp=True,
        wait_indexer=False,
    )
    node_b = sub_custom_node_factory(
        name="sub_cfg_12_non_mining_b",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        remove_block_assembler=True,
        wait_indexer=False,
    )
    connect_and_sync_sub_pair(node_a, node_b, wait_indexer=False)
    assert_jsonrpc_error(
        node_b.client.call_full("get_block_template", []), -4, "block_assembler"
    )

    dev_ctx = discover_dev_context(node_a.client)
    asserter_b = SubscriptionAsserter(node_b.client)

    with node_a.open_ws() as ws_a, node_b.open_ws() as ws_b, node_b.open_tcp() as tcp_b:
        a_prop_sub = ws_a.subscribe("proposed_transaction")
        b_ws_subs = {topic: ws_b.subscribe(topic) for topic in ALL_TOPICS}
        b_tcp_subs = {
            "new_transaction": tcp_b.subscribe("new_transaction"),
            "proposed_transaction": tcp_b.subscribe("proposed_transaction"),
        }

        # (1) Submit tx_1 to Node B -> emits new_transaction on WS & TCP and relays to A.
        tx_1, _, hash_1 = _make_secp_tx(
            dev_ctx, dev_ctx.account1_cell, ACCOUNT_PRIVATE_1, fee=10_000
        )
        assert node_b.client.send_transaction(tx_1, "passthrough") == hash_1
        _wait_tx_push_both(
            ((ws_b, b_ws_subs), (tcp_b, b_tcp_subs)),
            "new_transaction",
            hash_1,
            asserter_b,
        )
        wait_until(
            lambda: node_a.client.get_transaction(hash_1, "0x2", False)["tx_status"][
                "status"
            ]
            == "pending",
            timeout=15.0,
            interval=0.05,
            desc="tx_1 relayed to mining node A",
        )

        # (2) Propose tx_1 on Node A past proposal_window.closest; sync Node B.
        mine_tx_to_state(node_a.client, hash_1, "proposed")
        tip_hash = _sync_tip_to_source(node_a, node_b)

        # Positive control: mining Node A emits proposed_transaction for tx_1.
        _wait_decoded_push(
            ws_a, a_prop_sub, lambda item: item["transaction"]["hash"] == hash_1
        )

        # Node B delivers header, block, and log pushes, but stays silent on proposed_transaction.
        asserter_b.reconcile_header(
            _wait_decoded_push(
                ws_b, b_ws_subs["new_tip_header"], lambda item: item["hash"] == tip_hash
            )
        )
        asserter_b.reconcile_block(
            _wait_decoded_push(
                ws_b,
                b_ws_subs["new_tip_block"],
                lambda item: item["header"]["hash"] == tip_hash,
            )
        )
        asserter_b.assert_log_entry(_wait_block_log(ws_b, b_ws_subs["log"], tip_hash))

        ws_b.expect_no_push(timeout=1.0, sub_id=b_ws_subs["proposed_transaction"])
        tcp_b.expect_no_push(timeout=1.0, sub_id=b_tcp_subs["proposed_transaction"])
        raw_pool_b = node_b.client.get_raw_tx_pool(False)
        assert raw_pool_b["proposed"] == [] and hash_1 in raw_pool_b["pending"]

        # (3) RBF replacement on Node B still delivers rejected_transaction normally.
        _assert_non_mining_rbf_and_topics(node_b, ws_b, b_ws_subs, dev_ctx)


# TEST-MAP: SUB-ST-11
@pytest.mark.l2_full
@pytest.mark.atomic_ids("SUB-ST-11")
@pytest.mark.known_ckb_bug("FIND-SUB-07")
def test_sub_st_11_ws_keepalive_ping_idle_close_vs_tcp_long_idle(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """SUB-ST-11 (FIND-SUB-07): WS 19s Ping / 60s Idle Close vs WS auto-Pong & TCP long idle.

    Source truth (`rpc/src/server.rs:103-108,166-171`; `jsonrpc-utils 0.6.0/src/stream.rs:31-36`):
    WS enables `keep_alive=true` (Ping every 19s with payload `b"ping"`, idle timeout 60s without
    inbound Text/Pong), whereas TCP sets `keep_alive=false`. All 3 connections share one >=65s
    deadline-driven observation window with zero blind sleep calls.
    """
    node = sub_custom_node_factory(
        name="sub_st_11_keepalive",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        wait_indexer=False,
    )
    asserter = SubscriptionAsserter(node.client)

    with (
        node.open_ws(
            timeout=75.0, options=WsClientOptions(auto_pong=False)
        ) as ws_no_pong,
        node.open_ws(
            timeout=75.0, options=WsClientOptions(auto_pong=True)
        ) as ws_keepalive,
        node.open_tcp(timeout=75.0) as tcp_idle,
    ):
        ws_no_pong.subscribe("new_tip_header")
        ws_alive_sub = ws_keepalive.subscribe("new_tip_header")
        tcp_idle_sub = tcp_idle.subscribe("new_tip_header")
        start_mono = time.monotonic()

        _assert_ws_no_pong_closes_near_60s(ws_no_pong, start_mono)

        remaining_idle = 65.5 - (time.monotonic() - start_mono)
        if remaining_idle > 0:
            ws_keepalive.expect_no_push(timeout=remaining_idle, sub_id=ws_alive_sub)
        assert (
            time.monotonic() - start_mono >= 65.0
        ), "Expected >=65s continuous idle window before liveness block"

        alive_pings = [f for f in ws_keepalive.control_frames if f.kind == "ping"]
        assert (
            len(alive_pings) >= 2
        ), f"Expected >=2 pings on ws_keepalive: {alive_pings!r}"
        assert not ws_keepalive.is_closed, "Auto-Pong WS closed unexpectedly"
        assert not tcp_idle.is_closed, "TCP idle connection closed unexpectedly"

        blk_hash = node.client.generate_block()
        ws_hdr = _wait_decoded_push(
            ws_keepalive, ws_alive_sub, lambda item: item["hash"] == blk_hash
        )
        tcp_hdr = _wait_decoded_push(
            tcp_idle, tcp_idle_sub, lambda item: item["hash"] == blk_hash
        )
        asserter.reconcile_header(ws_hdr)
        asserter.reconcile_header(tcp_hdr)
        assert ws_hdr == tcp_hdr
        assert ws_keepalive.unsubscribe(ws_alive_sub) is True
        assert tcp_idle.unsubscribe(tcp_idle_sub) is True
