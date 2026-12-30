# pylint: disable=too-many-lines
"""Domain 5 (FG-SUB-01) Subscription protocol framing, HTTP asymmetry, input BVA & session suite.

Covers the exact 32 L0 Smoke atomic test points assigned to `FG-SUB-01` in
`docs/test-design/domains/subscription.md` and `docs/test-design/rpc/subscription_ws_tcp.md`:
- `SUB-IN-01` .. `SUB-IN-24` (24): WS/TCP/HTTP framing, HTTP asymmetry, `subscribe`/`unsubscribe`
  7-class input boundaries, and cross-layer validation precedence sentinels.
- `SUB-OUT-01` .. `SUB-OUT-03` (3): 34-char random `sub_id`, double-JSON notification envelope,
  and `unsubscribe` return-value / side-effect lifecycle.
- `SUB-ST-01` .. `SUB-ST-04`, `SUB-ST-06` (5): single-connection 6-topic routing, duplicate topic
  subscriptions, cross-session isolation, normal/RST disconnect cleanup, and `biased;` /
  `pipeline_size=4` frame interleaving.

All 32 points share the module-scoped lightweight `sub_golden_node` fixture (15 pre-mined blocks,
HTTP + WS + TCP + Debug + IntegrationTest enabled) with zero blind sleep calls.
"""

from contextlib import ExitStack
import json
import socket
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pytest
import requests
from websocket import WebSocketBadStatusException, create_connection

from framework.boundary_cases import INVALID_ENUM_CASES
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
)
from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.rpc import RPCClient, UNSET
from framework.subscription_asserter import (
    ALL_TOPICS,
    SubscriptionAsserter,
    assert_block_view_schema,
    assert_header_view_schema,
    assert_log_entry_schema,
    assert_no_cross_subscription_leak,
    assert_pool_transaction_entry_schema,
    assert_rejected_transaction_schema,
    assert_subscription_id,
    decode_push_frame,
)
from framework.subscription_client import BaseSubscriptionClient
from test_cases.subscription_v2.conftest import SubNodeHandle

pytestmark = [pytest.mark.domain_subscription, pytest.mark.l0_smoke]

TRANSPORTS: Tuple[str, ...] = ("ws", "tcp")
HTTP_ENDPOINTS: Tuple[str, ...] = ("http_port", "ws_port_http")


def _open_client(node: SubNodeHandle, transport: str) -> BaseSubscriptionClient:
    if transport == "ws":
        return node.open_ws(timeout=10.0)
    if transport == "tcp":
        return node.open_tcp(timeout=10.0)
    raise ValueError(f"Unsupported transport: {transport!r}")


def _http_client_for(node: SubNodeHandle, endpoint: str) -> RPCClient:
    if endpoint == "http_port":
        return node.client
    if endpoint == "ws_port_http":
        assert node.ws_port is not None
        return RPCClient(f"http://{node.rpc_host}:{node.ws_port}")
    raise ValueError(f"Unsupported HTTP endpoint: {endpoint!r}")


def _call_any_response(
    client: BaseSubscriptionClient, payload: Any, timeout: float = 5.0
) -> Any:
    """Send raw payload and return the first response regardless of echoed `id`."""
    client.send_raw(payload)
    return client.wait_response(timeout=timeout)


def _wait_decoded_push(
    client: BaseSubscriptionClient,
    sub_id: str,
    match_fn: Callable[[Any], bool],
) -> Any:
    """Wait for a push on `sub_id` whose decoded payload satisfies `match_fn`."""
    frame = client.wait_push(
        sub_id=sub_id,
        predicate=lambda raw: match_fn(decode_push_frame(raw, sub_id).payload),
        timeout=10.0,
    )
    return decode_push_frame(frame, sub_id).payload


def _mine_and_wait_header(
    node: SubNodeHandle,
    client: BaseSubscriptionClient,
    sub_id: str,
) -> Tuple[str, Dict[str, Any]]:
    block_hash = node.client.generate_block()
    header = _wait_decoded_push(
        client, sub_id, lambda payload: payload["hash"] == block_hash
    )
    return block_hash, header


def _subscribe_with_hex_letter(
    client: BaseSubscriptionClient, topic: str = "new_tip_header"
) -> str:
    """Return an active `sub_id` containing at least one `[a-f]` letter for case checks."""
    extras: List[str] = []
    chosen: Optional[str] = None
    try:
        for _ in range(16):
            candidate = client.subscribe(topic)
            if any(ch in "abcdef" for ch in candidate[2:]):
                chosen = candidate
                break
            extras.append(candidate)
    finally:
        for extra_id in extras:
            client.unsubscribe(extra_id)
    assert chosen is not None, "Failed to draw a sub_id containing hex letters a-f"
    return chosen


def _assert_active_sub_receives_block(
    node: SubNodeHandle, client: BaseSubscriptionClient, sub_id: str
) -> None:
    block_hash, header = _mine_and_wait_header(node, client, sub_id)
    assert header["hash"] == block_hash


def _read_first_raw_ws_frame(
    node: SubNodeHandle, payload: Dict[str, Any]
) -> Dict[str, Any]:
    assert node.ws_port is not None
    ws_conn = create_connection(f"ws://{node.rpc_host}:{node.ws_port}/", timeout=5.0)
    try:
        ws_conn.send(json.dumps(payload))
        first_raw = ws_conn.recv()
        assert isinstance(
            first_raw, str
        ), f"Expected WS text frame, got {type(first_raw)}"
        return json.loads(first_raw)
    finally:
        ws_conn.close()


def _read_first_raw_tcp_frame(
    node: SubNodeHandle, payload: Dict[str, Any]
) -> Dict[str, Any]:
    assert node.tcp_port is not None
    with socket.create_connection((node.rpc_host, node.tcp_port), timeout=5.0) as sock:
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        reader = sock.makefile("rb")
        try:
            first_line = reader.readline()
            assert first_line, "TCP closed before first frame arrived"
            return json.loads(first_line.decode("utf-8"))
        finally:
            reader.close()


def _subscribe_all_topics(client: BaseSubscriptionClient) -> Dict[str, str]:
    mapping = {topic: client.subscribe(topic) for topic in ALL_TOPICS}
    assert len(set(mapping.values())) == len(ALL_TOPICS)
    return mapping


def _build_and_submit_rbf_pair(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    utxo: InputCell,
    privkey: str,
) -> Tuple[str, str]:
    params_a = TxBuildParams(
        inputs=[utxo],
        fee=5_000,
        cell_deps=[dev_ctx.secp256k1_dep_group],
        private_key=privkey,
    )
    tx_a = build_transfer_tx(params_a)
    tx_a_hash = calc_tx_hash(tx_a)
    assert client.send_transaction(tx_a, "passthrough") == tx_a_hash

    tx_b = build_rbf_replacement_tx(params_a, new_fee=20_000)
    tx_b_hash = calc_tx_hash(tx_b)
    assert client.send_transaction(tx_b, "passthrough") == tx_b_hash
    return tx_a_hash, tx_b_hash


@pytest.fixture(scope="module", name="sub_dev_ctx")
def fixture_sub_dev_ctx(sub_golden_node: SubNodeHandle) -> DevGenesisContext:
    """Discovered dev genesis context on `sub_golden_node` for tx-driven routing checks."""
    return discover_dev_context(sub_golden_node.client)


# ---------------------------------------------------------------------------
# 1. Protocol framing, HTTP asymmetry & transport entry (SUB-IN-01 .. SUB-IN-06)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-IN-01
@pytest.mark.atomic_ids("SUB-IN-01")
def test_sub_in_01_malformed_json_non_utf8_and_ws_non_text_frames(
    sub_golden_node: SubNodeHandle,
) -> None:
    """SUB-IN-01: WS/TCP malformed JSON, non-UTF-8 disconnect, and WS Binary/Ping handling."""
    # (1) WS: malformed/truncated JSON -> -32700 & alive; Binary silently ignored; Ping -> Pong.
    with sub_golden_node.open_ws(timeout=10.0) as ws_client:
        for bad_text in (
            "{bad",
            '{"jsonrpc":"2.0","id":1,"method":"subscribe"',
        ):
            resp = ws_client.call_raw(bad_text)
            assert_jsonrpc_error(resp, -32700)
        assert assert_jsonrpc_result(ws_client.call_full("ping", [])) == "pong"

        ws_client.send_binary(b'{"jsonrpc":"2.0","id":999,"method":"ping","params":[]}')
        ws_client.send_ping(b"sub-in-01")
        pong = ws_client.wait_control_frame("pong", timeout=5.0)
        assert pong.payload == b"sub-in-01"

        assert assert_jsonrpc_result(ws_client.call_full("ping", [])) == "pong"
        with pytest.raises(TimeoutError):
            ws_client.wait_response(timeout=0.15)

    # (2) TCP: malformed JSON & empty line -> -32700 & alive; non-UTF-8 closes only that conn.
    with (
        sub_golden_node.open_tcp(timeout=10.0) as tcp_ok,
        sub_golden_node.open_tcp(timeout=10.0) as tcp_bad,
    ):
        assert_jsonrpc_error(tcp_ok.call_raw("{bad\n"), -32700)
        assert_jsonrpc_error(tcp_ok.call_raw("\n"), -32700)
        assert assert_jsonrpc_result(tcp_ok.call_full("ping", [])) == "pong"

        tcp_bad.send_raw_bytes(b"\xff\xfe\n")
        assert tcp_bad.wait_closed(timeout=5.0), "TCP peer did not close on non-UTF-8"
        assert tcp_bad.closed_by_peer

        assert not tcp_ok.is_closed
        assert assert_jsonrpc_result(tcp_ok.call_full("ping", [])) == "pong"


# TEST-MAP: SUB-IN-02
@pytest.mark.atomic_ids("SUB-IN-02")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_02_jsonrpc2_protocol_field_boundaries(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-02: JSON-RPC 2.0 `jsonrpc`/`method`/`id` boundaries and notification silence."""
    with _open_client(sub_golden_node, transport) as client:
        # Missing `method` and wrong `jsonrpc` version -> -32600 Invalid Request.
        missing_method = _call_any_response(
            client, {"jsonrpc": "2.0", "id": 101, "params": ["new_tip_header"]}
        )
        assert_jsonrpc_error(missing_method, -32600)

        wrong_version = _call_any_response(
            client,
            {
                "jsonrpc": "1.0",
                "id": 102,
                "method": "subscribe",
                "params": ["new_tip_header"],
            },
        )
        assert_jsonrpc_error(wrong_version, -32600)

        # Unknown method -> -32601 Method not found.
        unknown_resp = client.call_full("sub_invalid", [])
        assert_jsonrpc_error(unknown_resp, -32601)

        # Notification without `id` -> no response frame returned.
        client.send_raw(
            {
                "jsonrpc": "2.0",
                "method": "subscribe",
                "params": ["new_tip_header"],
            }
        )
        sentinel = client.call_full("ping", [], req_id="after-notif")
        assert sentinel["id"] == "after-notif"
        assert assert_jsonrpc_result(sentinel) == "pong"
        with pytest.raises(TimeoutError):
            client.wait_response(timeout=0.15)

        # Valid `id` types echoed verbatim: int 0, int 42, str "req-1", null None.
        sub_ids: List[str] = []
        for req_id in (0, 42, "req-1", None):
            resp = client.call_full("subscribe", ["new_tip_header"], req_id=req_id)
            assert "id" in resp and resp["id"] == req_id
            assert type(resp["id"]) is type(req_id)
            sub_id = assert_subscription_id(assert_jsonrpc_result(resp))
            sub_ids.append(sub_id)
        for sub_id in sub_ids:
            assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-03
@pytest.mark.atomic_ids("SUB-IN-03")
def test_sub_in_03_three_port_wrong_protocol_and_ping_route(
    sub_golden_node: SubNodeHandle,
) -> None:
    """SUB-IN-03: Wrong-protocol access across HTTP/WS/TCP ports and WS `/ping` route."""
    assert sub_golden_node.ws_port is not None
    assert sub_golden_node.tcp_port is not None

    # (1) HTTP listen_address: GET / and WS Upgrade both return 405 Method Not Allowed.
    http_get = requests.get(sub_golden_node.rpc_url, timeout=5.0)
    assert http_get.status_code == 405
    assert "POST or OPTIONS is required" in http_get.text

    with pytest.raises(WebSocketBadStatusException) as ws_on_http_exc:
        create_connection(
            f"ws://{sub_golden_node.rpc_host}:{sub_golden_node.rpc_port}/",
            timeout=5.0,
        )
    assert ws_on_http_exc.value.status_code == 405

    # (2) WS listen_address: plain GET / rejected (400/426), GET /ping -> 200 "pong".
    ws_http_base = f"http://{sub_golden_node.rpc_host}:{sub_golden_node.ws_port}"
    ws_plain_get = requests.get(f"{ws_http_base}/", timeout=5.0)
    assert ws_plain_get.status_code in (400, 426)

    ws_ping_get = requests.get(f"{ws_http_base}/ping", timeout=5.0)
    assert ws_ping_get.status_code == 200
    assert ws_ping_get.text.strip() == "pong"

    # (3) TCP listen_address: HTTP POST and WS Upgrade request lines -> -32700 Parse error.
    for raw_http_bytes in (
        b"POST / HTTP/1.1\r\nHost: localhost\r\n\r\n",
        (
            b"GET / HTTP/1.1\r\nHost: localhost\r\n"
            b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
        ),
    ):
        with sub_golden_node.open_tcp(timeout=5.0) as tcp_probe:
            resp = _call_any_response(tcp_probe, raw_http_bytes)
            assert_jsonrpc_error(resp, -32700)


# TEST-MAP: SUB-IN-04
@pytest.mark.atomic_ids("SUB-IN-04")
@pytest.mark.known_ckb_bug("FIND-SUB-02")
@pytest.mark.parametrize("endpoint", HTTP_ENDPOINTS)
@pytest.mark.parametrize(
    ("case_id", "params"),
    [
        ("valid_header_topic", ["new_tip_header"]),
        ("valid_log_topic", ["log"]),
        ("invalid_topic_name", ["invalid_topic"]),
        ("empty_params", []),
        ("non_string_param", [123]),
    ],
    ids=[
        "valid_header_topic",
        "valid_log_topic",
        "invalid_topic_name",
        "empty_params",
        "non_string_param",
    ],
)
def test_sub_in_04_http_post_subscribe_short_circuits_method_not_found(
    sub_golden_node: SubNodeHandle,
    endpoint: str,
    case_id: str,
    params: List[Any],
) -> None:
    """SUB-IN-04 (FIND-SUB-02): HTTP POST `subscribe` checks `session=None` before `params.parse`.

    Source truth (`jsonrpc-utils 0.6.0/src/pub_sub.rs:156`): `session.ok_or_else(method_not_found)?`
    executes ahead of `params.parse()`, so all 5 inputs short-circuit to `-32601` on both
    `listen_address` and `ws_listen_address` POST.
    """
    http_rpc = _http_client_for(sub_golden_node, endpoint)
    resp = http_rpc.call_full("subscribe", params)
    assert_jsonrpc_error(resp, -32601, msg_contains="method not found")
    assert case_id  # Keeps parametrized case identifier visible in failure context.


# TEST-MAP: SUB-IN-05
@pytest.mark.atomic_ids("SUB-IN-05")
@pytest.mark.known_ckb_bug("FIND-SUB-02")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_05_http_post_unsubscribe_asymmetric_truth(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-05 (FIND-SUB-02): HTTP POST `unsubscribe` parses params first, then returns `false`.

    Source truth (`jsonrpc-utils 0.6.0/src/pub_sub.rs:201-206`): `params.parse::<(String,)>()?`
    runs before checking `session`, so valid strings (even a live WS/TCP `sub_id`) return HTTP 200
    `{"result": false}` without cancelling the active subscription, while invalid args return
    `-32602`.
    """
    with _open_client(sub_golden_node, transport) as live_client:
        sub_id_live = live_client.subscribe("new_tip_header")
        for endpoint in HTTP_ENDPOINTS:
            http_rpc = _http_client_for(sub_golden_node, endpoint)

            # (1) & (2): valid single string -> result False (strict bool), no error.
            for candidate in (sub_id_live, "0x0"):
                resp = http_rpc.call_full("unsubscribe", [candidate])
                assert assert_jsonrpc_result(resp) is False

            # (3) & (4): missing/non-string params -> -32602 Invalid params.
            assert_jsonrpc_error(http_rpc.call_full("unsubscribe", []), -32602)
            assert_jsonrpc_error(http_rpc.call_full("unsubscribe", [123]), -32602)

        # Live WS/TCP subscription remains unaffected and continues receiving pushes.
        _assert_active_sub_receives_block(sub_golden_node, live_client, sub_id_live)
        assert live_client.unsubscribe(sub_id_live) is True


# TEST-MAP: SUB-IN-06
@pytest.mark.atomic_ids("SUB-IN-06")
def test_sub_in_06_ws_tcp_regular_rpc_multiplexing_and_batch(
    sub_golden_node: SubNodeHandle,
) -> None:
    """SUB-IN-06: WS-port HTTP POST parity, WS/TCP regular RPC interleaving, and 2-item Batch."""
    # (1) WS port HTTP POST matches HTTP port for regular RPCs.
    ws_http = _http_client_for(sub_golden_node, "ws_port_http")
    tip_http = assert_jsonrpc_result(
        sub_golden_node.client.call_full("get_tip_block_number", [])
    )
    tip_ws_http = assert_jsonrpc_result(ws_http.call_full("get_tip_block_number", []))
    assert tip_ws_http == tip_http
    assert assert_jsonrpc_result(ws_http.call_full("ping", [])) == "pong"

    # (2) & (3) On both WS and TCP: interleave regular RPCs with subscribe/unsubscribe & Batch.
    for transport in TRANSPORTS:
        with _open_client(sub_golden_node, transport) as client:
            assert assert_jsonrpc_result(client.call_full("ping", [])) == "pong"
            sub_id = client.subscribe("new_tip_header")
            assert (
                assert_jsonrpc_result(client.call_full("get_tip_block_number", []))
                == tip_http
            )
            assert client.unsubscribe(sub_id) is True

            batch_req = [
                {
                    "jsonrpc": "2.0",
                    "id": "batch-sub",
                    "method": "subscribe",
                    "params": ["new_tip_header"],
                },
                {
                    "jsonrpc": "2.0",
                    "id": "batch-ping",
                    "method": "ping",
                    "params": [],
                },
            ]
            batch_resp = client.call_raw(batch_req)
            assert isinstance(batch_resp, list) and len(batch_resp) == 2
            by_id = {item["id"]: item for item in batch_resp}
            assert set(by_id.keys()) == {"batch-sub", "batch-ping"}
            batch_sub_id = assert_subscription_id(
                assert_jsonrpc_result(by_id["batch-sub"])
            )
            assert assert_jsonrpc_result(by_id["batch-ping"]) == "pong"
            assert client.unsubscribe(batch_sub_id) is True


# ---------------------------------------------------------------------------
# 2. subscribe(topic) input boundaries (SUB-IN-07 .. SUB-IN-16)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-IN-07
@pytest.mark.atomic_ids("SUB-IN-07")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_07_subscribe_all_six_valid_topics(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-07: Exhaustively subscribe all 6 valid `Topic` enum variants on WS and TCP."""
    with _open_client(sub_golden_node, transport) as client:
        sub_ids = _subscribe_all_topics(client)
        for sub_id in sub_ids.values():
            assert_subscription_id(sub_id)
        for sub_id in sub_ids.values():
            assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-08
@pytest.mark.atomic_ids("SUB-IN-08")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_08_subscribe_missing_and_empty_params(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-08: `subscribe` rejects omitted `params` (`Params::None`) and empty `[]` (-32602)."""
    with _open_client(sub_golden_node, transport) as client:
        assert_jsonrpc_error(client.call_full("subscribe", UNSET), -32602)
        assert_jsonrpc_error(client.call_full("subscribe", []), -32602)


# TEST-MAP: SUB-IN-09
@pytest.mark.atomic_ids("SUB-IN-09")
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    "params",
    [
        ["new_tip_header", "new_tip_block"],
        ["new_tip_header", None],
        ["log", 1],
    ],
)
def test_sub_in_09_subscribe_extra_positional_params(
    sub_golden_node: SubNodeHandle, transport: str, params: List[Any]
) -> None:
    """SUB-IN-09: `subscribe` enforces fixed 1-tuple `(Topic,)` and rejects extra args (-32602)."""
    with _open_client(sub_golden_node, transport) as client:
        assert_jsonrpc_error(client.call_full("subscribe", params), -32602)


# TEST-MAP: SUB-IN-10
@pytest.mark.atomic_ids("SUB-IN-10")
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    "params",
    [
        {"topic": "new_tip_header"},
        {"topic": "log"},
        {},
    ],
)
def test_sub_in_10_subscribe_params_map_rejected(
    sub_golden_node: SubNodeHandle, transport: str, params: Dict[str, Any]
) -> None:
    """SUB-IN-10: `subscribe` rejects `Params::Map` named object parameters (-32602)."""
    with _open_client(sub_golden_node, transport) as client:
        assert_jsonrpc_error(client.call_full("subscribe", params), -32602)


# TEST-MAP: SUB-IN-11
@pytest.mark.atomic_ids("SUB-IN-11")
@pytest.mark.known_ckb_bug("FIND-SUB-06")
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    "bad_topic",
    [
        "logs",
        "NewTipHeader",
        "NEW_TIP_HEADER",
        "Log",
        "LOG",
        "New_Tip_Header",
    ],
)
def test_sub_in_11_subscribe_doc_typo_logs_and_case_variants(
    sub_golden_node: SubNodeHandle, transport: str, bad_topic: str
) -> None:
    """SUB-IN-11 (FIND-SUB-06): Lock `"logs"` doc typo and case variants -> `-32602`.

    `rpc/src/module/subscription.rs:63` and `rpc/README.md:5207` misspell the 6th topic as
    `logs`, whereas `util/jsonrpc-types/src/subscription.rs:4-19` defines `Topic::Log` under
    `#[serde(rename_all = "snake_case")]` (`"log"` only).
    """
    with _open_client(sub_golden_node, transport) as client:
        err = assert_jsonrpc_error(client.call_full("subscribe", [bad_topic]), -32602)
        combined = f"{err.get('message', '')} {err.get('data', '')}"
        assert "new_tip_header" in combined and "log" in combined


# TEST-MAP: SUB-IN-12
@pytest.mark.atomic_ids("SUB-IN-12")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_12_subscribe_unknown_empty_hyphen_and_whitespace(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-12: Unknown enum names, empty string, hyphens, and surrounding whitespace (-32602)."""
    extra_enum_strs = [
        val
        for _, val in INVALID_ENUM_CASES(ALL_TOPICS)
        if isinstance(val, str) and (val.startswith(" ") or val.endswith(" "))
    ]
    candidates = list(
        dict.fromkeys(
            [
                "",
                "unknown",
                "new-tip-header",
                " new_tip_header",
                "new_tip_header ",
                "log\n",
                "new_tip_header\t",
                *extra_enum_strs,
            ]
        )
    )
    with _open_client(sub_golden_node, transport) as client:
        for bad_topic in candidates:
            assert_jsonrpc_error(client.call_full("subscribe", [bad_topic]), -32602)


# TEST-MAP: SUB-IN-13
@pytest.mark.atomic_ids("SUB-IN-13")
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("bad_value", [None, 0, 1, True, False, [], {}])
def test_sub_in_13_subscribe_non_string_json_types(
    sub_golden_node: SubNodeHandle, transport: str, bad_value: Any
) -> None:
    """SUB-IN-13: `subscribe` rejects all non-string JSON scalar/container types (-32602)."""
    expected_msg = (
        "expected map with a single key" if bad_value == {} else "invalid type"
    )
    with _open_client(sub_golden_node, transport) as client:
        assert_jsonrpc_error(
            client.call_full("subscribe", [bad_value]),
            -32602,
            msg_contains=expected_msg,
        )


# TEST-MAP: SUB-IN-14
@pytest.mark.atomic_ids("SUB-IN-14")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_14_subscribe_oversized_topic_dos_resilience(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-14: Oversized topic strings (10 KiB / 100 KiB) quickly return -32602 & stay alive."""
    with _open_client(sub_golden_node, transport) as client:
        for huge_topic in ("a" * 10_240, "log" + "x" * 102_400):
            assert_jsonrpc_error(client.call_full("subscribe", [huge_topic]), -32602)
        sub_id = client.subscribe("new_tip_header")
        assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-15
@pytest.mark.atomic_ids("SUB-IN-15")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_15_subscribe_control_nul_and_unicode_chars(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-15: Control characters, NUL bytes, and non-ASCII Unicode topics return -32602."""
    with _open_client(sub_golden_node, transport) as client:
        for bad_topic in ("log\u0000", "new_tip_header\r", "日志", "🚀"):
            assert_jsonrpc_error(client.call_full("subscribe", [bad_topic]), -32602)
        assert assert_jsonrpc_result(client.call_full("ping", [])) == "pong"


# TEST-MAP: SUB-IN-16
@pytest.mark.atomic_ids("SUB-IN-16")
@pytest.mark.known_ckb_bug("FIND-SUB-02")
def test_sub_in_16_subscribe_cross_layer_precedence_sentinel(
    sub_golden_node: SubNodeHandle,
) -> None:
    """SUB-IN-16 (FIND-SUB-02): Lock `subscribe` validation precedence across layers.

    Precedence: module disabled (-32601, isolated in config suite) > HTTP missing Session (-32601)
    > JSON parse (-32700) > Params shape/arity (-32602) > Topic enum deserialization (-32602).
    """
    # (1) HTTP POST + invalid param [123] -> -32601 beats -32602.
    for endpoint in HTTP_ENDPOINTS:
        http_rpc = _http_client_for(sub_golden_node, endpoint)
        assert_jsonrpc_error(http_rpc.call_full("subscribe", [123]), -32601)

    for transport in TRANSPORTS:
        with _open_client(sub_golden_node, transport) as client:
            # (2) Malformed JSON + unknown method -> -32700 beats -32601.
            assert_jsonrpc_error(
                client.call_raw('{"jsonrpc":"2.0","id":1,"method":"bad_method"'),
                -32700,
            )
            # (3) Valid JSON + Params::Map with bad topic -> -32602.
            assert_jsonrpc_error(
                client.call_full("subscribe", {"topic": "bad_topic"}), -32602
            )
            # (4) Valid JSON + extra positional arg with bad topic -> -32602.
            assert_jsonrpc_error(
                client.call_full("subscribe", ["bad_topic", "extra"]), -32602
            )


# ---------------------------------------------------------------------------
# 3. unsubscribe(id) input boundaries (SUB-IN-17 .. SUB-IN-24)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-IN-17
@pytest.mark.atomic_ids("SUB-IN-17")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_17_unsubscribe_valid_string_shape_boundaries(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-17: `unsubscribe` accepts any JSON `String` without hex check -> `true` or `false`."""
    with _open_client(sub_golden_node, transport) as client:
        active_id = client.subscribe("new_tip_header")
        assert client.unsubscribe(active_id) is True

        for missing_id in (
            "",
            "0x0",
            "0x" + "0" * 32,
            "0x" + "f" * 32,
            "not-a-hex-id",
            "0x" + "a" * 64,
        ):
            assert client.unsubscribe(missing_id) is False


# TEST-MAP: SUB-IN-18
@pytest.mark.atomic_ids("SUB-IN-18")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_18_unsubscribe_missing_and_empty_params(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-18: `unsubscribe` rejects omitted `params` and empty `[]` (-32602)."""
    with _open_client(sub_golden_node, transport) as client:
        assert_jsonrpc_error(client.call_full("unsubscribe", UNSET), -32602)
        assert_jsonrpc_error(client.call_full("unsubscribe", []), -32602)


# TEST-MAP: SUB-IN-19
@pytest.mark.atomic_ids("SUB-IN-19")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_19_unsubscribe_extra_positional_params(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-19: `unsubscribe` rejects extra positional args (-32602) without cancelling active."""
    with _open_client(sub_golden_node, transport) as client:
        sub_id = client.subscribe("new_tip_header")
        for bad_params in ([sub_id, "extra"], [sub_id, None], ["0x0", "0x1"]):
            assert_jsonrpc_error(client.call_full("unsubscribe", bad_params), -32602)
        _assert_active_sub_receives_block(sub_golden_node, client, sub_id)
        assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-20
@pytest.mark.atomic_ids("SUB-IN-20")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_20_unsubscribe_params_map_rejected(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-20: `unsubscribe` rejects `Params::Map` (-32602) without cancelling active sub."""
    with _open_client(sub_golden_node, transport) as client:
        sub_id = client.subscribe("new_tip_header")
        for bad_map in ({"id": sub_id}, {"subscription": sub_id}, {}):
            assert_jsonrpc_error(client.call_full("unsubscribe", bad_map), -32602)
        assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-21
@pytest.mark.atomic_ids("SUB-IN-21")
@pytest.mark.known_ckb_bug("FIND-SUB-06")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_21_unsubscribe_non_string_types_and_numeric_zero_regression(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-21 (FIND-SUB-06): Non-string `id` (including doc's numeric `0`) -> `-32602`.

    Locks regression against `rpc/README.md:5180` showing integer `0` as subscription id; real
    `jsonrpc-utils` requires `String` (`invalid type: ..., expected a string`).
    """
    with _open_client(sub_golden_node, transport) as client:
        sub_id = client.subscribe("new_tip_header")
        for bad_id in (None, 0, 42, True, False, [], {}):
            assert_jsonrpc_error(
                client.call_full("unsubscribe", [bad_id]),
                -32602,
                msg_contains="expected a string",
            )
        assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-22
@pytest.mark.atomic_ids("SUB-IN-22")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_22_unsubscribe_oversized_id_dos_resilience(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-22: Oversized `id` strings (10 KiB / 100 KiB) return `false` cleanly & stay alive."""
    with _open_client(sub_golden_node, transport) as client:
        sub_id = client.subscribe("new_tip_header")
        for huge_id in ("0x" + "a" * 10_240, "0x" + "b" * 102_400):
            assert client.unsubscribe(huge_id) is False
        assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-23
@pytest.mark.atomic_ids("SUB-IN-23")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_in_23_unsubscribe_active_id_case_and_whitespace_variants(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-IN-23: Exact byte-key lookup rejects uppercase/whitespace/prefix-stripped active IDs."""
    with _open_client(sub_golden_node, transport) as client:
        sub_id = _subscribe_with_hex_letter(client, "new_tip_header")
        variants = (
            sub_id.upper(),
            "0x" + sub_id[2:].upper(),
            " " + sub_id,
            sub_id + " ",
            sub_id[2:],
        )
        for variant in variants:
            assert variant != sub_id
            assert client.unsubscribe(variant) is False
        _assert_active_sub_receives_block(sub_golden_node, client, sub_id)
        assert client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-IN-24
@pytest.mark.atomic_ids("SUB-IN-24")
@pytest.mark.known_ckb_bug("FIND-SUB-02")
def test_sub_in_24_unsubscribe_cross_layer_precedence_sentinel(
    sub_golden_node: SubNodeHandle,
) -> None:
    """SUB-IN-24 (FIND-SUB-02): Lock `unsubscribe` precedence (reversed vs `subscribe`).

    Precedence: module disabled (-32601, isolated in config suite) > JSON parse (-32700)
    > `params.parse::<(String,)>()` (-32602) > HTTP missing Session (`false`)
    > `(session_id, id)` exact lookup (`true`/`false`).
    """
    # (1) & (2) HTTP POST: invalid params -> -32602 BEFORE session=None; valid string -> False.
    for endpoint in HTTP_ENDPOINTS:
        http_rpc = _http_client_for(sub_golden_node, endpoint)
        assert_jsonrpc_error(http_rpc.call_full("unsubscribe", [0]), -32602)
        assert_jsonrpc_error(http_rpc.call_full("unsubscribe", []), -32602)
        assert (
            assert_jsonrpc_result(http_rpc.call_full("unsubscribe", ["nope"])) is False
        )

    # (3) & (4) WS/TCP: malformed JSON -> -32700; multi-param -> -32602 (active sub kept intact).
    for transport in TRANSPORTS:
        with _open_client(sub_golden_node, transport) as client:
            sub_id = client.subscribe("new_tip_header")
            assert_jsonrpc_error(
                client.call_raw(
                    '{"jsonrpc":"2.0","id":1,"method":"unsubscribe","params":[0]'
                ),
                -32700,
            )
            assert_jsonrpc_error(client.call_full("unsubscribe", [sub_id, 123]), -32602)
            assert client.unsubscribe(sub_id) is True
            assert client.unsubscribe(sub_id) is False


# ---------------------------------------------------------------------------
# 4. Wire output schema & unsubscribe lifecycle (SUB-OUT-01 .. SUB-OUT-03)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-OUT-01
@pytest.mark.atomic_ids("SUB-OUT-01")
@pytest.mark.known_ckb_bug("FIND-SUB-06")
def test_sub_out_01_subscription_id_format_length_and_uniqueness(
    sub_golden_node: SubNodeHandle,
) -> None:
    """SUB-OUT-01 (FIND-SUB-06): 10 consecutive `sub_id`s across WS+TCP are unique 34B hex."""
    collected: List[str] = []
    with (
        sub_golden_node.open_ws(timeout=10.0) as ws_client,
        sub_golden_node.open_tcp(timeout=10.0) as tcp_client,
    ):
        ws_ids = [ws_client.subscribe("new_tip_header") for _ in range(5)]
        tcp_ids = [tcp_client.subscribe("new_tip_header") for _ in range(5)]
        collected.extend(ws_ids)
        collected.extend(tcp_ids)

        for sub_id in collected:
            assert_subscription_id(sub_id)
            assert sub_id != "0x0"
        assert len(set(collected)) == 10

        for sub_id in ws_ids:
            assert ws_client.unsubscribe(sub_id) is True
        for sub_id in tcp_ids:
            assert tcp_client.unsubscribe(sub_id) is True


# TEST-MAP: SUB-OUT-02
@pytest.mark.atomic_ids("SUB-OUT-02")
@pytest.mark.known_ckb_bug("FIND-SUB-06")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_out_02_push_envelope_schema_and_double_json_contract(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-OUT-02 (FIND-SUB-06): Lock 3-key push envelope (no `id`) & double-encoded JSON str."""
    with _open_client(sub_golden_node, transport) as client:
        hdr_sub = client.subscribe("new_tip_header")
        blk_sub = client.subscribe("new_tip_block")
        log_sub = client.subscribe("log")

        block_hash = sub_golden_node.client.generate_block()

        hdr_frame = client.wait_push(
            sub_id=hdr_sub,
            predicate=lambda f: decode_push_frame(f, hdr_sub).payload["hash"]
            == block_hash,
            timeout=10.0,
        )
        blk_frame = client.wait_push(
            sub_id=blk_sub,
            predicate=lambda f: decode_push_frame(f, blk_sub).payload["header"]["hash"]
            == block_hash,
            timeout=10.0,
        )
        log_frame = client.wait_push(
            sub_id=log_sub,
            predicate=lambda f: block_hash
            in decode_push_frame(f, log_sub).payload["message"],
            timeout=10.0,
        )

        for raw_frame, expected_sub in (
            (hdr_frame, hdr_sub),
            (blk_frame, blk_sub),
            (log_frame, log_sub),
        ):
            assert "id" not in raw_frame
            assert set(raw_frame.keys()) == {"jsonrpc", "method", "params"}
            assert raw_frame["jsonrpc"] == "2.0"
            assert raw_frame["method"] == "subscribe"
            assert set(raw_frame["params"].keys()) == {"subscription", "result"}
            assert raw_frame["params"]["subscription"] == expected_sub
            assert isinstance(raw_frame["params"]["result"], str)
            event = decode_push_frame(raw_frame, expected_sub_id=expected_sub)
            assert isinstance(event.payload, dict)

        assert_header_view_schema(decode_push_frame(hdr_frame, hdr_sub).payload)
        assert_block_view_schema(decode_push_frame(blk_frame, blk_sub).payload)
        assert_log_entry_schema(decode_push_frame(log_frame, log_sub).payload)


# TEST-MAP: SUB-OUT-03
@pytest.mark.atomic_ids("SUB-OUT-03")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_out_03_unsubscribe_return_value_and_side_effect_loop(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-OUT-03: subscribe -> push -> unsubscribe(True) -> silent -> repeat(False) -> resub."""
    with (
        _open_client(sub_golden_node, transport) as client,
        _open_client(sub_golden_node, transport) as sentinel,
    ):
        sentinel_id = sentinel.subscribe("new_tip_header")
        sub_id_1 = client.subscribe("new_tip_header")

        # (1) First block reaches sub_id_1.
        _assert_active_sub_receives_block(sub_golden_node, client, sub_id_1)

        # (2) First unsubscribe returns True.
        assert client.unsubscribe(sub_id_1) is True
        client.drain_pushes(sub_id=sub_id_1)

        # (3) Second block reaches sentinel, while sub_id_1 remains silent.
        _assert_active_sub_receives_block(sub_golden_node, sentinel, sentinel_id)
        client.expect_no_push(timeout=0.2, sub_id=sub_id_1)

        # (4) Duplicate unsubscribe returns False (no error).
        assert client.unsubscribe(sub_id_1) is False

        # (5) Re-subscribe yields a new distinct sub_id and resumes delivery.
        sub_id_2 = client.subscribe("new_tip_header")
        assert sub_id_2 != sub_id_1
        _assert_active_sub_receives_block(sub_golden_node, client, sub_id_2)
        client.expect_no_push(timeout=0.1, sub_id=sub_id_1)

        assert client.unsubscribe(sub_id_2) is True
        assert sentinel.unsubscribe(sentinel_id) is True


# ---------------------------------------------------------------------------
# 5. Session state transitions & pipelining (SUB-ST-01 .. SUB-ST-04, SUB-ST-06)
# ---------------------------------------------------------------------------


def _assert_pushes_match_topic_schemas(
    pushes: Sequence[Dict[str, Any]],
    sub_ids: Dict[str, str],
) -> Dict[str, int]:
    """Validate every push frame in `pushes` against its registered `sub_id -> topic` schema."""
    id_to_topic = {sid: topic for topic, sid in sub_ids.items()}
    counts: Dict[str, int] = {topic: 0 for topic in sub_ids}
    validators: Dict[str, Callable[[Any], None]] = {
        "new_tip_header": assert_header_view_schema,
        "new_tip_block": assert_block_view_schema,
        "new_transaction": assert_pool_transaction_entry_schema,
        "proposed_transaction": assert_pool_transaction_entry_schema,
        "rejected_transaction": assert_rejected_transaction_schema,
        "log": assert_log_entry_schema,
    }
    for frame in pushes:
        event = decode_push_frame(frame)
        assert event.sub_id in id_to_topic, f"Unknown subscription id: {event.sub_id!r}"
        topic = id_to_topic[event.sub_id]
        validators[topic](event.payload)
        counts[topic] += 1
    return counts


# TEST-MAP: SUB-ST-01
@pytest.mark.atomic_ids("SUB-ST-01")
@pytest.mark.parametrize(
    ("transport", "account_slot"),
    [("ws", 1), ("tcp", 2)],
)
def test_sub_st_01_single_connection_six_topics_routing(
    sub_golden_node: SubNodeHandle,
    sub_dev_ctx: DevGenesisContext,
    transport: str,
    account_slot: int,
) -> None:
    """SUB-ST-01: Single connection subscribes all 6 topics, routes accurately, unsubscribes 1."""
    utxo, privkey = (
        (sub_dev_ctx.account1_cell, ACCOUNT_PRIVATE_1)
        if account_slot == 1
        else (sub_dev_ctx.account2_cell, ACCOUNT_PRIVATE_2)
    )
    with _open_client(sub_golden_node, transport) as client:
        sub_ids = _subscribe_all_topics(client)

        # Trigger new_transaction (tx_a), rejected_transaction (tx_a RBF), new_transaction (tx_b).
        tx_a_hash, tx_b_hash = _build_and_submit_rbf_pair(
            sub_golden_node.client, sub_dev_ctx, utxo, privkey
        )
        assert_pool_transaction_entry_schema(
            _wait_decoded_push(
                client,
                sub_ids["new_transaction"],
                lambda p: p["transaction"]["hash"] == tx_a_hash,
            )
        )
        assert_rejected_transaction_schema(
            _wait_decoded_push(
                client,
                sub_ids["rejected_transaction"],
                lambda p: p[0]["transaction"]["hash"] == tx_a_hash,
            ),
            expected_type="RBFRejected",
        )
        assert_pool_transaction_entry_schema(
            _wait_decoded_push(
                client,
                sub_ids["new_transaction"],
                lambda p: p["transaction"]["hash"] == tx_b_hash,
            )
        )

        # Advance tx_b into `proposed` -> triggers header, block, log, and proposed_transaction.
        mine_tx_to_state(sub_golden_node.client, tx_b_hash, "proposed")
        tip_hash = sub_golden_node.client.get_tip_header()["hash"]

        assert_pool_transaction_entry_schema(
            _wait_decoded_push(
                client,
                sub_ids["proposed_transaction"],
                lambda p: p["transaction"]["hash"] == tx_b_hash,
            )
        )
        assert_header_view_schema(
            _wait_decoded_push(
                client,
                sub_ids["new_tip_header"],
                lambda p: p["hash"] == tip_hash,
            )
        )
        assert_block_view_schema(
            _wait_decoded_push(
                client,
                sub_ids["new_tip_block"],
                lambda p: p["header"]["hash"] == tip_hash,
            )
        )
        assert_log_entry_schema(
            _wait_decoded_push(
                client,
                sub_ids["log"],
                lambda p: tip_hash in p["message"],
            )
        )

        assert_no_cross_subscription_leak(
            client.all_pushes, allowed_sub_ids=set(sub_ids.values())
        )
        window_counts = _assert_pushes_match_topic_schemas(client.all_pushes, sub_ids)
        assert window_counts["new_transaction"] == 2
        assert window_counts["rejected_transaction"] == 1
        assert window_counts["proposed_transaction"] == 1
        assert window_counts["new_tip_header"] == window_counts["new_tip_block"] >= 1
        assert window_counts["log"] >= 1

        # Unsubscribe only `new_tip_header`; verify header stops while block + log continue.
        assert client.unsubscribe(sub_ids["new_tip_header"]) is True
        client.drain_pushes()
        post_unsub_start = len(client.all_pushes)

        next_hash = sub_golden_node.client.generate_block()
        _wait_decoded_push(
            client,
            sub_ids["new_tip_block"],
            lambda p: p["header"]["hash"] == next_hash,
        )
        _wait_decoded_push(
            client,
            sub_ids["log"],
            lambda p: next_hash in p["message"],
        )
        client.expect_no_push(timeout=0.2, sub_id=sub_ids["new_tip_header"])
        post_counts = _assert_pushes_match_topic_schemas(
            client.all_pushes[post_unsub_start:], sub_ids
        )
        assert post_counts["new_tip_header"] == 0
        assert post_counts["new_tip_block"] == 1
        assert post_counts["log"] >= 1


# TEST-MAP: SUB-ST-02
@pytest.mark.atomic_ids("SUB-ST-02")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_st_02_same_connection_duplicate_topic_independent_unsubscribe(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-ST-02: Two `new_tip_header` subs on one conn receive independent pushes & unsubs."""
    with (
        _open_client(sub_golden_node, transport) as client,
        _open_client(sub_golden_node, transport) as sentinel,
    ):
        sentinel_id = sentinel.subscribe("new_tip_header")
        sub_id_1 = client.subscribe("new_tip_header")
        sub_id_2 = client.subscribe("new_tip_header")
        assert sub_id_1 != sub_id_2

        # Block #1 -> both sub_id_1 and sub_id_2 receive identical HeaderView.
        block_1 = sub_golden_node.client.generate_block()
        hdr_1 = decode_push_frame(
            client.wait_push(
                sub_id=sub_id_1,
                predicate=lambda f: decode_push_frame(f, sub_id_1).payload["hash"]
                == block_1,
                timeout=10.0,
            ),
            sub_id_1,
        ).payload
        hdr_2 = decode_push_frame(
            client.wait_push(
                sub_id=sub_id_2,
                predicate=lambda f: decode_push_frame(f, sub_id_2).payload["hash"]
                == block_1,
                timeout=10.0,
            ),
            sub_id_2,
        ).payload
        assert hdr_1 == hdr_2

        # Unsubscribe sub_id_1 -> Block #2 goes only to sub_id_2.
        assert client.unsubscribe(sub_id_1) is True
        client.drain_pushes(sub_id=sub_id_1)

        block_2, hdr_2_b2 = _mine_and_wait_header(sub_golden_node, client, sub_id_2)
        assert hdr_2_b2["hash"] == block_2
        client.expect_no_push(timeout=0.15, sub_id=sub_id_1)

        # Unsubscribe sub_id_2 -> Block #3 goes to neither (confirmed via sentinel).
        assert client.unsubscribe(sub_id_2) is True
        client.drain_pushes()
        _assert_active_sub_receives_block(sub_golden_node, sentinel, sentinel_id)
        client.expect_no_push(timeout=0.15, sub_id=sub_id_1)
        client.expect_no_push(timeout=0.15, sub_id=sub_id_2)


# TEST-MAP: SUB-ST-03
@pytest.mark.atomic_ids("SUB-ST-03")
@pytest.mark.parametrize(
    ("owner_transport", "other_transport"),
    [("ws", "ws"), ("tcp", "tcp"), ("ws", "tcp"), ("tcp", "ws")],
)
def test_sub_st_03_cross_connection_session_isolation(
    sub_golden_node: SubNodeHandle,
    owner_transport: str,
    other_transport: str,
) -> None:
    """SUB-ST-03: `(session_id, sub_id)` isolation across same- and cross-protocol sessions."""
    with (
        _open_client(sub_golden_node, owner_transport) as owner,
        _open_client(sub_golden_node, other_transport) as other,
    ):
        sub_id_a = owner.subscribe("new_tip_header")
        assert other.unsubscribe(sub_id_a) is False
        _assert_active_sub_receives_block(sub_golden_node, owner, sub_id_a)
        assert owner.unsubscribe(sub_id_a) is True


# TEST-MAP: SUB-ST-04
@pytest.mark.atomic_ids("SUB-ST-04")
@pytest.mark.parametrize(
    ("transport", "close_mode"),
    [("ws", "normal"), ("tcp", "normal"), ("tcp", "rst")],
)
def test_sub_st_04_normal_and_abrupt_disconnect_auto_cleanup(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    transport: str,
    close_mode: str,
) -> None:
    """SUB-ST-04: Normal WS Close / TCP FIN and abrupt TCP RST clean up server tasks safely."""
    log_offset = (
        sub_golden_node.log_path.stat().st_size
        if sub_golden_node.log_path.is_file()
        else 0
    )
    with ExitStack() as stack:
        observer = stack.enter_context(_open_client(sub_golden_node, transport))
        obs_sub_id = observer.subscribe("new_tip_header")

        victim = _open_client(sub_golden_node, transport)
        _subscribe_all_topics(victim)
        if close_mode == "rst":
            assert hasattr(victim, "close_abrupt")
            victim.close_abrupt()
        else:
            victim.close()

        for _ in range(3):
            block_hash = sub_golden_node.client.generate_block()
            push = observer.wait_push(
                sub_id=obs_sub_id,
                predicate=lambda f, target=block_hash: decode_push_frame(
                    f, obs_sub_id
                ).payload["hash"]
                == target,
                timeout=10.0,
            )
            sub_asserter.reconcile_header(push, expected_sub_id=obs_sub_id)

        assert observer.unsubscribe(obs_sub_id) is True

    # Fresh connection works cleanly and node log has zero panics after disconnect.
    with _open_client(sub_golden_node, transport) as fresh:
        assert assert_jsonrpc_result(fresh.call_full("ping", [])) == "pong"

    if sub_golden_node.log_path.is_file():
        with open(sub_golden_node.log_path, "rb") as handle:
            handle.seek(log_offset)
            new_log_text = handle.read().decode("utf-8", errors="ignore")
        assert "panicked at" not in new_log_text


# TEST-MAP: SUB-ST-06
@pytest.mark.atomic_ids("SUB-ST-06")
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_sub_st_06_biased_response_priority_and_pipeline_interleaving(
    sub_golden_node: SubNodeHandle, transport: str
) -> None:
    """SUB-ST-06: `biased;` delivers subscribe response before first push & pipelines 4 RPCs."""
    raw_reader: Callable[[SubNodeHandle, Dict[str, Any]], Dict[str, Any]] = (
        _read_first_raw_ws_frame if transport == "ws" else _read_first_raw_tcp_frame
    )
    sub_golden_node.client.call_full("update_main_logger", [{"filter": "debug"}])
    try:
        # (1) `biased;` ordering: on a fresh raw connection, subscribe("log") RPC response MUST
        #     arrive on the wire BEFORE any notification carrying that newly assigned sub_id.
        first_frame = raw_reader(
            sub_golden_node,
            {
                "jsonrpc": "2.0",
                "id": "bias-check",
                "method": "subscribe",
                "params": ["log"],
            },
        )
        assert first_frame.get("id") == "bias-check"
        assert_subscription_id(assert_jsonrpc_result(first_frame))

        # (2) `pipeline_size=4` interleaving under active high-frequency debug `log` pushes.
        with _open_client(sub_golden_node, transport) as client:
            log_sub_id = client.subscribe("log")
            seed_sub_id = client.subscribe("new_tip_header")

            # Trigger debug logs while firing 4 back-to-back pipelined requests.
            sub_golden_node.client.generate_block()
            pipelined: Sequence[Dict[str, Any]] = (
                {
                    "jsonrpc": "2.0",
                    "id": "pipe-sub",
                    "method": "subscribe",
                    "params": ["new_tip_block"],
                },
                {
                    "jsonrpc": "2.0",
                    "id": "pipe-tip",
                    "method": "get_tip_block_number",
                    "params": [],
                },
                {
                    "jsonrpc": "2.0",
                    "id": "pipe-unsub",
                    "method": "unsubscribe",
                    "params": [seed_sub_id],
                },
                {
                    "jsonrpc": "2.0",
                    "id": "pipe-ping",
                    "method": "ping",
                    "params": [],
                },
            )
            for req in pipelined:
                client.send_raw(req)

            responses = {
                req["id"]: client.wait_response(req_id=req["id"], timeout=10.0)
                for req in pipelined
            }
            new_blk_sub_id = assert_subscription_id(
                assert_jsonrpc_result(responses["pipe-sub"])
            )
            tip_hex = assert_jsonrpc_result(responses["pipe-tip"])
            assert isinstance(tip_hex, str) and tip_hex.startswith("0x")
            assert assert_jsonrpc_result(responses["pipe-unsub"]) is True
            assert assert_jsonrpc_result(responses["pipe-ping"]) == "pong"

            # Verify log stream continued cleanly with zero torn/malformed JSON frames.
            log_frame = client.wait_push(sub_id=log_sub_id, timeout=10.0)
            assert_log_entry_schema(decode_push_frame(log_frame, log_sub_id).payload)
            assert not client.malformed_frames

            assert client.unsubscribe(new_blk_sub_id) is True
            assert client.unsubscribe(log_sub_id) is True
    finally:
        sub_golden_node.client.call_full("update_main_logger", [{"filter": "info"}])
