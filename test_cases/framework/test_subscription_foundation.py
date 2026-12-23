# pylint: disable=too-many-lines
"""Foundation unit tests and real CKB WS/TCP smoke tests for Domain 5 (5.B.0).

Covers:
1. Offline unit tests (no CKB binary required):
   - TCP & WebSocket duplex demultiplexing (interleaved pushes, pipelined
     out-of-order responses, split/coalesced lines, fragmented WS frames,
     Batch list responses, JSON-RPC id type isolation).
   - WS control frames (Ping/auto-Pong toggle, Binary frames, custom HTTP
     upgrade headers, server Close frame status tracking).
   - Disconnect / EOF / abrupt RST teardown without blocking pytest exit.
   - `subscription_asserter` positive & tampered-field negative controls across
     `INV-SUB-01` .. `INV-SUB-06` and all 6 topics.
2. Live CKB single-node smoke tests (HTTP + WS + TCP dynamic zero-conflict ports):
   - Real-time WS & TCP `new_tip_header`, `new_tip_block`, and `log` pushes
     reconciled against HTTP RPC, plus `unsubscribe` & `expect_no_push`.
   - Custom node spec (`modules` without `Subscription`, custom `[notify]` &
     `[logger]`) startup and zero-leak teardown.
"""

import base64
from contextlib import contextmanager
import gc
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Tuple

import pytest

from framework.light_fixture import assert_jsonrpc_error
from framework.subscription_asserter import (
    SubscriptionAsserter,
    assert_header_block_pair,
    assert_no_cross_subscription_leak,
    assert_subscription_id,
    assert_topic_matches_http,
    assert_ws_tcp_parity,
    parse_push_payload,
)
from framework.subscription_client import (
    SubscriptionClosedError,
    TcpSubscriptionClient,
    WsClientOptions,
    WsSubscriptionClient,
    _ResponseWaiter,
    _remove_by_identity,
)
from test_cases.subscription_v2.conftest import (
    DEFAULT_SUB_MODULES,
    SubNodeHandle,
    SubNodeSpec,
    managed_sub_node,
)

pytestmark = [pytest.mark.foundation, pytest.mark.domain_subscription]

_SUB_ID_A = "0x" + "a1" * 16
_SUB_ID_B = "0x" + "b2" * 16
_SUB_ID_C = "0x" + "c3" * 16
_H256_A = "0x" + "11" * 32
_H256_B = "0x" + "22" * 32
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ---------------------------------------------------------------------------
# Local mock TCP & minimal RFC 6455 WebSocket servers (stdlib only)
# ---------------------------------------------------------------------------


@contextmanager
def _mock_tcp_server(
    handler: Callable[[socket.socket], None],
) -> Iterator[Tuple[str, int]]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = int(srv.getsockname()[1])
    stop = threading.Event()
    errors: List[BaseException] = []

    def _serve() -> None:
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with conn:
                    handler(conn)
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield ("127.0.0.1", port)
    finally:
        stop.set()
        try:
            srv.close()
        except OSError:
            pass
        thread.join(timeout=2.0)
        assert not errors, f"Mock server thread raised: {errors!r}"


def _ws_pack_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
    first_byte = (0x80 if fin else 0x00) | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = bytes([first_byte, length])
    elif length < 65536:
        header = struct.pack("!BBH", first_byte, 126, length)
    else:
        header = struct.pack("!BBQ", first_byte, 127, length)
    return header + payload


def _ws_recv_exact(conn: socket.socket, count: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < count:
        part = conn.recv(count - len(chunks))
        if not part:
            raise EOFError("WS peer closed mid-frame")
        chunks.extend(part)
    return bytes(chunks)


def _ws_read_client_frame(conn: socket.socket) -> Tuple[int, bytes]:
    first_byte, second_byte = _ws_recv_exact(conn, 2)
    opcode = first_byte & 0x0F
    masked = bool(second_byte & 0x80)
    length = second_byte & 0x7F
    if length == 126:
        length = struct.unpack("!H", _ws_recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _ws_recv_exact(conn, 8))[0]
    mask = _ws_recv_exact(conn, 4) if masked else b""
    raw = _ws_recv_exact(conn, length)
    if masked:
        raw = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(raw))
    return opcode, raw


def _ws_handshake(conn: socket.socket) -> Dict[str, str]:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            raise EOFError("Closed during WS handshake")
        buf.extend(chunk)
    header_lines = buf.decode("utf-8").split("\r\n")
    headers: Dict[str, str] = {"_request_line": header_lines[0]}
    for line in header_lines[1:]:
        if ":" in line:
            key, val = line.split(":", 1)
            headers[key.strip().lower()] = val.strip()
    accept_src = (headers["sec-websocket-key"] + _WS_GUID).encode("ascii")
    accept_val = base64.b64encode(hashlib.sha1(accept_src).digest()).decode("ascii")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept_val}\r\n\r\n"
    )
    conn.sendall(resp.encode("ascii"))
    return headers


def _make_push_frame(sub_id: str, inner_payload: Any) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "params": {
            "subscription": sub_id,
            "result": json.dumps(inner_payload),
        },
    }


def _sample_header(number: str = "0x10", block_hash: str = _H256_A) -> Dict[str, Any]:
    return {
        "version": "0x0",
        "compact_target": "0x20010000",
        "timestamp": "0x18f00000000",
        "number": number,
        "epoch": "0x7080001000000",
        "parent_hash": _H256_B,
        "transactions_root": _H256_A,
        "proposals_hash": "0x" + "00" * 32,
        "extra_hash": "0x" + "00" * 32,
        "dao": "0x" + "33" * 32,
        "nonce": "0x123456789abcdef0123456789abcdef0",
        "hash": block_hash,
    }


def _sample_tx(tx_hash: str = _H256_A) -> Dict[str, Any]:
    return {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [],
        "outputs": [],
        "outputs_data": [],
        "witnesses": [],
        "hash": tx_hash,
    }


def _sample_block(with_extension: bool = False) -> Dict[str, Any]:
    block: Dict[str, Any] = {
        "header": _sample_header(),
        "uncles": [],
        "transactions": [_sample_tx()],
        "proposals": ["0x" + "ab" * 10],
    }
    if with_extension:
        block["extension"] = "0x" + "cd" * 32
    return block


def _sample_pool_entry(tx_hash: str = _H256_A) -> Dict[str, Any]:
    return {
        "transaction": _sample_tx(tx_hash),
        "cycles": "0x1234",
        "size": "0x1a0",
        "fee": "0x500",
        "timestamp": "0x18f00000123",
    }


def _sample_log_entry(message: str = "block: 16, hash: " + _H256_A) -> Dict[str, Any]:
    return {
        "message": message,
        "level": "info",
        "target": "ckb_chain::verify",
        "date": "2026-12-23 11:22:33.456 +00:00",
    }


class _FakeHttpRpc:  # pylint: disable=too-few-public-methods
    """Minimal HTTP RPC mock supporting `call_full` for offline asserter tests."""

    def __init__(self, responses: Dict[Tuple[str, str], Any]) -> None:
        self._responses = responses

    def call_full(self, method: str, params: List[Any]) -> Dict[str, Any]:
        key = (method, json.dumps(params, sort_keys=True))
        if key not in self._responses:
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "error": {"code": -32601, "message": f"Missing mock for {key!r}"},
            }
        return {"jsonrpc": "2.0", "id": 1, "result": self._responses[key]}


# ---------------------------------------------------------------------------
# 1. Offline TCP & WS demultiplexer, control frame, and disconnect unit tests
# ---------------------------------------------------------------------------


def _send_json_line(conn: socket.socket, obj: Any) -> None:
    conn.sendall((json.dumps(obj) + "\n").encode("utf-8"))


def _tcp_demux_mock_handler(conn: socket.socket) -> None:
    reader = conn.makefile("rb")
    # 1) Subscribe A: push arrives BEFORE response, plus split mid-line packet
    req1 = json.loads(reader.readline().decode("utf-8"))
    push_a = json.dumps(_make_push_frame(_SUB_ID_A, {"seq": 1})) + "\n"
    split_at = len(push_a) // 2
    conn.sendall(push_a[:split_at].encode("utf-8"))
    conn.sendall(push_a[split_at:].encode("utf-8"))
    _send_json_line(conn, {"jsonrpc": "2.0", "id": req1["id"], "result": _SUB_ID_A})

    # 2) Subscribe B + coalesced push for B
    req2 = json.loads(reader.readline().decode("utf-8"))
    resp2 = {"jsonrpc": "2.0", "id": req2["id"], "result": _SUB_ID_B}
    push_b = _make_push_frame(_SUB_ID_B, {"seq": 2})
    conn.sendall((json.dumps(resp2) + "\n" + json.dumps(push_b) + "\n").encode("utf-8"))

    # 3) Pipelined out-of-order responses with id=0 vs id=False & str id
    pipelined = [json.loads(reader.readline().decode("utf-8")) for _ in range(3)]
    for req in reversed(pipelined):
        _send_json_line(
            conn, {"jsonrpc": "2.0", "id": req["id"], "result": f"echo:{req['id']!r}"}
        )

    # 4) Batch list response
    batch = json.loads(reader.readline().decode("utf-8"))
    assert isinstance(batch, list) and len(batch) == 2
    _send_json_line(
        conn, [{"jsonrpc": "2.0", "id": item["id"], "result": "ok"} for item in batch]
    )

    # 5) Malformed raw JSON -> -32700 with id=null
    assert reader.readline() == b"{bad\n"
    _send_json_line(
        conn,
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error"},
        },
    )

    # 6) Unsubscribe A
    unsub = json.loads(reader.readline().decode("utf-8"))
    _send_json_line(conn, {"jsonrpc": "2.0", "id": unsub["id"], "result": True})


def test_tcp_demux_interleaved_pushes_pipeline_and_framing():
    with _mock_tcp_server(_tcp_demux_mock_handler) as (host, port):
        with TcpSubscriptionClient(host, port, timeout=5.0) as client:
            sub_a = client.subscribe("new_tip_header")
            sub_b = client.subscribe("log")
            assert sub_a == _SUB_ID_A and sub_b == _SUB_ID_B

            # Per-sub_id isolation: wait for B first while A stays queued
            ev_b = client.wait_push(sub_id=sub_b, timeout=2.0)
            assert parse_push_payload(ev_b, expected_sub_id=sub_b) == {"seq": 2}
            ev_a = client.wait_push(sub_id=sub_a, timeout=2.0)
            assert parse_push_payload(ev_a, expected_sub_id=sub_a) == {"seq": 1}
            assert len(client.all_pushes) == 2

            # Out-of-order pipelining & 0 vs False type distinction
            for req_id in (0, False, "req-s"):
                client.send_raw(
                    {"jsonrpc": "2.0", "id": req_id, "method": "ping", "params": []}
                )
            assert client.wait_response(req_id=0, timeout=2.0)["result"] == "echo:0"
            assert (
                client.wait_response(req_id=False, timeout=2.0)["result"]
                == "echo:False"
            )
            assert (
                client.wait_response(req_id="req-s", timeout=2.0)["result"]
                == "echo:'req-s'"
            )

            # Batch & malformed raw
            batch_resp = client.call_raw(
                [
                    {"jsonrpc": "2.0", "id": 10, "method": "ping", "params": []},
                    {"jsonrpc": "2.0", "id": 11, "method": "ping", "params": []},
                ]
            )
            assert isinstance(batch_resp, list) and len(batch_resp) == 2
            assert_jsonrpc_error(client.call_raw("{bad"), -32700)

            assert client.unsubscribe(sub_a) is True
            client.expect_no_push(timeout=0.15)


def test_tcp_disconnect_eof_and_abrupt_rst_clean_teardown():
    def _eof_handler(conn: socket.socket) -> None:
        reader = conn.makefile("rb")
        req = json.loads(reader.readline().decode("utf-8"))
        push = _make_push_frame(_SUB_ID_A, {"final": True})
        conn.sendall((json.dumps(push) + "\n").encode("utf-8"))
        # Close without answering req -> triggers EOF
        assert req["method"] == "will_eof"

    with _mock_tcp_server(_eof_handler) as (host, port):
        client = TcpSubscriptionClient(host, port, timeout=3.0)
        try:
            with pytest.raises(SubscriptionClosedError) as exc_info:
                client.call_full("will_eof", [])
            assert exc_info.value.close_reason == "eof"
            assert client.wait_closed(timeout=2.0) is True
            assert client.closed_by_peer is True
            assert client.close_reason == "eof"
            # Buffered push delivered before EOF must still be readable
            buffered = client.wait_push(sub_id=_SUB_ID_A, timeout=1.0)
            assert parse_push_payload(buffered, expected_sub_id=_SUB_ID_A) == {
                "final": True
            }
            with pytest.raises(SubscriptionClosedError):
                client.wait_push(sub_id=_SUB_ID_A, timeout=1.0)
        finally:
            client.close()

    # Idle close & abrupt RST must terminate background threads promptly
    release = threading.Event()

    def _idle_handler(conn: socket.socket) -> None:
        conn.settimeout(2.0)
        try:
            conn.recv(16)
        except OSError:
            pass
        release.wait(timeout=1.0)

    with _mock_tcp_server(_idle_handler) as (host, port):
        client = TcpSubscriptionClient(host, port, timeout=5.0)
        start_ts = time.monotonic()
        client.close_abrupt()
        elapsed = time.monotonic() - start_ts
        release.set()
        assert elapsed < 1.5
        assert client.is_closed is True


def test_ws_demux_control_frames_auto_pong_and_close_tracking():
    seen_headers: Dict[str, str] = {}
    seen_opcodes: List[Tuple[int, bytes]] = []

    def _ws_handler(conn: socket.socket) -> None:
        conn.settimeout(5.0)
        seen_headers.update(_ws_handshake(conn))
        opcode, raw = _ws_read_client_frame(conn)
        assert opcode == 1
        req = json.loads(raw.decode("utf-8"))

        conn.sendall(_ws_pack_frame(9, b"ping"))
        push_bytes = json.dumps(_make_push_frame(_SUB_ID_A, {"ws": True})).encode(
            "utf-8"
        )
        mid = len(push_bytes) // 2
        conn.sendall(_ws_pack_frame(1, push_bytes[:mid], fin=False))
        conn.sendall(_ws_pack_frame(0, push_bytes[mid:], fin=True))
        conn.sendall(_ws_pack_frame(2, b"\xde\xad\xbe\xef"))
        resp = {"jsonrpc": "2.0", "id": req["id"], "result": _SUB_ID_A}
        conn.sendall(_ws_pack_frame(1, json.dumps(resp).encode("utf-8")))

        for _ in range(2):
            frame_op, payload = _ws_read_client_frame(conn)
            seen_opcodes.append((frame_op, payload))
            if frame_op == 2:
                break
        conn.sendall(_ws_pack_frame(8, struct.pack("!H", 1000) + b"bye"))

    with _mock_tcp_server(_ws_handler) as (host, port):
        opts = WsClientOptions(
            path="/sub",
            headers={"X-Sub-Test": "foundation-5b0"},
            auto_pong=True,
        )
        with WsSubscriptionClient(host, port, timeout=5.0, options=opts) as ws_client:
            sub_id = ws_client.subscribe("new_tip_header")
            assert sub_id == _SUB_ID_A
            assert ws_client.wait_control_frame("ping", timeout=2.0).payload == b"ping"
            assert (
                ws_client.wait_control_frame("binary", timeout=2.0).payload
                == b"\xde\xad\xbe\xef"
            )
            push = ws_client.wait_push(sub_id=sub_id, timeout=2.0)
            assert parse_push_payload(push, expected_sub_id=sub_id) == {"ws": True}

            ws_client.send_binary(b"client-bin")
            assert ws_client.wait_closed(timeout=3.0) is True
            assert ws_client.closed_by_peer is True
            assert ws_client.close_reason == "ws_close_frame"
            assert ws_client.close_code == 1000

    assert seen_headers.get("x-sub-test") == "foundation-5b0"
    assert (10, b"ping") in seen_opcodes
    assert (2, b"client-bin") in seen_opcodes


def test_ws_auto_pong_disabled_observes_ping_without_replying():
    no_pong_received: List[int] = []

    def _no_pong_handler(conn: socket.socket) -> None:
        conn.settimeout(3.0)
        _ws_handshake(conn)
        conn.sendall(_ws_pack_frame(9, b"keepalive"))
        frame_op, _ = _ws_read_client_frame(conn)
        no_pong_received.append(frame_op)
        conn.sendall(_ws_pack_frame(8, struct.pack("!H", 1000)))

    with _mock_tcp_server(_no_pong_handler) as (host, port):
        opts = WsClientOptions(auto_pong=False)
        with WsSubscriptionClient(host, port, timeout=5.0, options=opts) as ws_client:
            assert (
                ws_client.wait_control_frame("ping", timeout=2.0).payload
                == b"keepalive"
            )
            ws_client.send_binary(b"no-pong-marker")
            assert ws_client.wait_closed(timeout=2.0) is True

    assert no_pong_received == [2]


# ---------------------------------------------------------------------------
# 2. Offline subscription_asserter positive & tampered-field negative controls
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_id",
    [
        None,
        0,
        123,
        True,
        [],
        {},
        "",
        "0x0",
        "0x" + "a" * 31,
        "0x" + "a" * 33,
        "0x" + "A" * 32,
        "0x" + "a" * 32 + "\n",
        "a" * 32,
        "0x" + "g" * 32,
    ],
)
def test_assert_subscription_id_rejects_malformed_with_assertion_error(bad_id):
    assert assert_subscription_id(_SUB_ID_A) == _SUB_ID_A
    with pytest.raises(AssertionError):
        assert_subscription_id(bad_id)


@pytest.mark.parametrize(
    "bad_frame",
    [
        None,
        "not-a-dict",
        [],
        {"jsonrpc": "2.0", "method": "subscribe", "id": 1, "params": {}},
        {
            "jsonrpc": "1.0",
            "method": "subscribe",
            "params": {"subscription": _SUB_ID_A, "result": "{}"},
        },
        {
            "jsonrpc": "2.0",
            "method": "notify",
            "params": {"subscription": _SUB_ID_A, "result": "{}"},
        },
        {"jsonrpc": "2.0", "method": "subscribe", "params": "bad"},
        {
            "jsonrpc": "2.0",
            "method": "subscribe",
            "params": {"subscription": _SUB_ID_A},
        },
        {
            "jsonrpc": "2.0",
            "method": "subscribe",
            "params": {"subscription": _SUB_ID_A, "result": {"not": "string"}},
        },
        {
            "jsonrpc": "2.0",
            "method": "subscribe",
            "params": {"subscription": _SUB_ID_A, "result": "{not-json"},
        },
        {
            "jsonrpc": "2.0",
            "method": "subscribe",
            "params": {"subscription": "0x0", "result": "{}"},
        },
    ],
)
def test_parse_push_payload_rejects_malformed_frames_as_assertion_error(bad_frame):
    with pytest.raises(AssertionError):
        parse_push_payload(bad_frame)


def test_parse_push_payload_enforces_expected_sub_id():
    valid = _make_push_frame(_SUB_ID_A, {"k": 1})
    assert parse_push_payload(valid, expected_sub_id=_SUB_ID_A) == {"k": 1}
    with pytest.raises(AssertionError):
        parse_push_payload(valid, expected_sub_id=_SUB_ID_B)


def test_assert_topic_matches_http_all_six_topics_and_tamper_controls():
    header = _sample_header()
    block_no_ext = _sample_block(with_extension=False)
    block_ext = _sample_block(with_extension=True)
    pool_entry = _sample_pool_entry(_H256_A)
    proposed_entry = _sample_pool_entry(_H256_B)
    reject_obj = {"type": "RBFRejected", "description": "replaced by tx"}
    log_entry = _sample_log_entry()

    mock_rpc = _FakeHttpRpc(
        {
            ("get_header", json.dumps([_H256_A], sort_keys=True)): header,
            ("get_header_by_number", json.dumps(["0x10"], sort_keys=True)): header,
            (
                "get_block",
                json.dumps([_H256_A, "0x2", False], sort_keys=True),
            ): block_no_ext,
            ("get_raw_tx_pool", json.dumps([True], sort_keys=True)): {
                "pending": {
                    _H256_A: {
                        "cycles": pool_entry["cycles"],
                        "size": pool_entry["size"],
                        "fee": pool_entry["fee"],
                        "timestamp": pool_entry["timestamp"],
                    }
                },
                "proposed": {
                    _H256_B: {
                        "cycles": proposed_entry["cycles"],
                        "size": proposed_entry["size"],
                        "fee": proposed_entry["fee"],
                        "timestamp": proposed_entry["timestamp"],
                    }
                },
                "conflicted": [],
            },
            ("get_transaction", json.dumps([_H256_A, "0x2", False], sort_keys=True)): {
                "transaction": pool_entry["transaction"],
                "cycles": pool_entry["cycles"],
                "fee": pool_entry["fee"],
                "time_added_to_pool": pool_entry["timestamp"],
                "tx_status": {"status": "pending", "reason": None},
            },
            ("get_transaction", json.dumps([_H256_B, "0x2", False], sort_keys=True)): {
                "transaction": proposed_entry["transaction"],
                "cycles": proposed_entry["cycles"],
                "fee": proposed_entry["fee"],
                "time_added_to_pool": proposed_entry["timestamp"],
                "tx_status": {"status": "proposed", "reason": None},
            },
            ("get_pool_tx_detail_info", json.dumps([_H256_A], sort_keys=True)): {
                "timestamp": pool_entry["timestamp"],
                "entry_status": "pending",
            },
            ("get_pool_tx_detail_info", json.dumps([_H256_B], sort_keys=True)): {
                "timestamp": proposed_entry["timestamp"],
                "entry_status": "proposed",
            },
        }
    )

    # 1. new_tip_header
    assert assert_topic_matches_http("new_tip_header", header, mock_rpc) == header
    tampered_header = dict(header, number="0x11")
    with pytest.raises(AssertionError):
        assert_topic_matches_http("new_tip_header", tampered_header, mock_rpc)

    # 2. new_tip_block (without extension, with extension, and tampered extension=None)
    assert (
        assert_topic_matches_http("new_tip_block", block_no_ext, mock_rpc)
        == block_no_ext
    )
    assert_header_block_pair(header, block_no_ext)
    bad_ext = dict(block_no_ext, extension=None)
    with pytest.raises(AssertionError):
        assert_topic_matches_http("new_tip_block", bad_ext, mock_rpc)
    mock_rpc_ext = _FakeHttpRpc(
        {("get_block", json.dumps([_H256_A, "0x2", False], sort_keys=True)): block_ext}
    )
    assert (
        assert_topic_matches_http("new_tip_block", block_ext, mock_rpc_ext) == block_ext
    )

    # 3. new_transaction & 4. proposed_transaction
    assert (
        assert_topic_matches_http("new_transaction", pool_entry, mock_rpc) == pool_entry
    )
    assert (
        assert_topic_matches_http("proposed_transaction", proposed_entry, mock_rpc)
        == proposed_entry
    )
    with pytest.raises(AssertionError):
        assert_topic_matches_http(
            "new_transaction", dict(pool_entry, fee="0x999"), mock_rpc
        )

    # 5. rejected_transaction
    mock_rpc_rej = _FakeHttpRpc(
        {
            ("get_transaction", json.dumps([_H256_A, "0x2", False], sort_keys=True)): {
                "transaction": None,
                "tx_status": {"status": "rejected", "reason": json.dumps(reject_obj)},
            }
        }
    )
    assert assert_topic_matches_http(
        "rejected_transaction", [pool_entry, reject_obj], mock_rpc_rej
    ) == (pool_entry, reject_obj)
    with pytest.raises(AssertionError):
        assert_topic_matches_http(
            "rejected_transaction",
            [pool_entry, {"type": "Expiry", "description": "wrong"}],
            mock_rpc_rej,
        )

    # 6. log (valid + ANSI tamper + trailing newline date tamper + unknown topic)
    assert assert_topic_matches_http("log", log_entry, mock_rpc) == log_entry
    with pytest.raises(AssertionError):
        assert_topic_matches_http(
            "log", dict(log_entry, message="\x1b[32mcolored\x1b[0m"), mock_rpc
        )
    with pytest.raises(AssertionError):
        assert_topic_matches_http(
            "log", dict(log_entry, date=log_entry["date"] + "\n"), mock_rpc
        )
    with pytest.raises(AssertionError):
        assert_topic_matches_http("logs", log_entry, mock_rpc)


def test_cross_subscription_leak_and_ws_tcp_parity_helpers():
    push_a = _make_push_frame(_SUB_ID_A, _sample_header())
    push_b = _make_push_frame(_SUB_ID_B, _sample_header())
    push_c = _make_push_frame(_SUB_ID_C, _sample_header(number="0x11"))

    assert_no_cross_subscription_leak(
        [push_a], allowed_sub_ids=[_SUB_ID_A], forbidden_sub_ids=[_SUB_ID_B]
    )
    with pytest.raises(AssertionError):
        assert_no_cross_subscription_leak([push_a, push_b], allowed_sub_ids=[_SUB_ID_A])
    with pytest.raises(AssertionError):
        assert_no_cross_subscription_leak(
            [push_a],
            allowed_sub_ids=[_SUB_ID_A, _SUB_ID_B],
            forbidden_sub_ids=[_SUB_ID_A],
        )

    assert_ws_tcp_parity([push_a], [push_b], topic="new_tip_header")
    with pytest.raises(AssertionError):
        assert_ws_tcp_parity([push_a], [push_c], topic="new_tip_header")
    with pytest.raises(AssertionError):
        assert_ws_tcp_parity([push_a, push_b], [push_b], topic="new_tip_header")


# ---------------------------------------------------------------------------
# 2b. Adversarial regressions (demux, waiter identity, WS FD leak, strict JSON)
# ---------------------------------------------------------------------------


def _batch_single_null_mock_handler(conn: socket.socket) -> None:
    reader = conn.makefile("rb")
    # Step 1: send_raw(id=41) followed by call_raw([42, 43]); reply 41 dict BEFORE batch list
    single_req = json.loads(reader.readline().decode("utf-8"))
    batch_req = json.loads(reader.readline().decode("utf-8"))
    _send_json_line(
        conn, {"jsonrpc": "2.0", "id": single_req["id"], "result": "single-41"}
    )
    _send_json_line(
        conn,
        [
            {"jsonrpc": "2.0", "id": item["id"], "result": f"b-{item['id']}"}
            for item in reversed(batch_req)
        ],
    )

    # Step 2: send_raw(id=51) followed by call_full(req_id=None); reply 51 BEFORE null
    single_51 = json.loads(reader.readline().decode("utf-8"))
    null_req = json.loads(reader.readline().decode("utf-8"))
    _send_json_line(
        conn, {"jsonrpc": "2.0", "id": single_51["id"], "result": "single-51"}
    )
    _send_json_line(conn, {"jsonrpc": "2.0", "id": null_req["id"], "result": "null-ok"})

    # Step 3: two concurrent disjoint batches [1, 2] & [3, 4], answered in reverse order
    batch_first = json.loads(reader.readline().decode("utf-8"))
    batch_second = json.loads(reader.readline().decode("utf-8"))
    for batch_item in (batch_second, batch_first):
        _send_json_line(
            conn,
            [
                {"jsonrpc": "2.0", "id": item["id"], "result": f"c-{item['id']}"}
                for item in batch_item
            ],
        )


def test_batch_single_null_id_isolation_and_concurrent_out_of_order_batches():
    with _mock_tcp_server(_batch_single_null_mock_handler) as (host, port):
        with TcpSubscriptionClient(host, port, timeout=5.0) as client:
            client.send_raw(
                {"jsonrpc": "2.0", "id": 41, "method": "ping", "params": []}
            )
            batch_resp = client.call_raw(
                [
                    {"jsonrpc": "2.0", "id": 42, "method": "ping", "params": []},
                    {"jsonrpc": "2.0", "id": 43, "method": "ping", "params": []},
                ]
            )
            assert isinstance(batch_resp, list)
            assert {item["id"] for item in batch_resp} == {42, 43}
            assert client.wait_response(req_id=41, timeout=2.0)["result"] == "single-41"

            client.send_raw(
                {"jsonrpc": "2.0", "id": 51, "method": "ping", "params": []}
            )
            null_resp = client.call_full("ping", [], req_id=None)
            assert null_resp["id"] is None and null_resp["result"] == "null-ok"
            assert client.wait_response(req_id=51, timeout=2.0)["result"] == "single-51"

            results: Dict[str, Any] = {}
            second_ready = threading.Event()

            def _run_batch(label: str, req_ids: Tuple[int, int]) -> None:
                if label == "second":
                    second_ready.set()
                results[label] = client.call_raw(
                    [
                        {"jsonrpc": "2.0", "id": rid, "method": "ping", "params": []}
                        for rid in req_ids
                    ],
                    timeout=5.0,
                )

            t_first = threading.Thread(target=_run_batch, args=("first", (1, 2)))
            t_second = threading.Thread(target=_run_batch, args=("second", (3, 4)))
            t_first.start()
            t_second.start()
            second_ready.wait(timeout=2.0)
            t_first.join(timeout=5.0)
            t_second.join(timeout=5.0)
            assert {item["id"] for item in results["first"]} == {1, 2}
            assert {item["id"] for item in results["second"]} == {3, 4}


def _batch_notif_and_null_handler(conn: socket.socket) -> None:
    reader = conn.makefile("rb")
    # 1) send_raw([41]) then call_raw([42, notification]); reply [41] BEFORE [42]
    b_41 = json.loads(reader.readline().decode("utf-8"))
    b_42_notif = json.loads(reader.readline().decode("utf-8"))
    assert len(b_41) == 1 and len(b_42_notif) == 2
    _send_json_line(conn, [{"jsonrpc": "2.0", "id": 41, "result": "from-41"}])
    _send_json_line(conn, [{"jsonrpc": "2.0", "id": 42, "result": "from-42"}])

    # 2) send_raw([41]) then call_raw([42, id=None]); reply [41] BEFORE [42, None]
    reader.readline()
    reader.readline()
    _send_json_line(conn, [{"jsonrpc": "2.0", "id": 41, "result": "stale-41"}])
    _send_json_line(
        conn,
        [
            {"jsonrpc": "2.0", "id": 42, "result": "ok-42"},
            {"jsonrpc": "2.0", "id": None, "result": "ok-null"},
        ],
    )


def test_batch_with_notification_and_null_id_routes_by_multiset():
    with _mock_tcp_server(_batch_notif_and_null_handler) as (host, port):
        with TcpSubscriptionClient(host, port, timeout=5.0) as client:
            client.send_raw(
                [{"jsonrpc": "2.0", "id": 41, "method": "ping", "params": []}]
            )
            resp_notif = client.call_raw(
                [
                    {"jsonrpc": "2.0", "id": 42, "method": "ping", "params": []},
                    {"jsonrpc": "2.0", "method": "ping", "params": []},
                ]
            )
            assert resp_notif == [{"jsonrpc": "2.0", "id": 42, "result": "from-42"}]
            assert client.wait_response(timeout=2.0) == [
                {"jsonrpc": "2.0", "id": 41, "result": "from-41"}
            ]

            client.send_raw(
                [{"jsonrpc": "2.0", "id": 41, "method": "ping", "params": []}]
            )
            resp_null = client.call_raw(
                [
                    {"jsonrpc": "2.0", "id": 42, "method": "ping", "params": []},
                    {"jsonrpc": "2.0", "id": None, "method": "ping", "params": []},
                ]
            )
            assert {item["id"] for item in resp_null} == {42, None}
            assert client.wait_response(timeout=2.0) == [
                {"jsonrpc": "2.0", "id": 41, "result": "stale-41"}
            ]

    # Concurrent identical batch multisets ([42, 43] vs [43, 42]) must raise RuntimeError
    hold = threading.Event()
    got_first = threading.Event()

    def _hold_handler(conn: socket.socket) -> None:
        conn.settimeout(3.0)
        try:
            conn.recv(512)
        except OSError:
            pass
        got_first.set()
        hold.wait(timeout=2.0)

    with _mock_tcp_server(_hold_handler) as (host, port):
        with TcpSubscriptionClient(host, port, timeout=3.0) as client:
            errs: List[BaseException] = []

            def _first_batch() -> None:
                try:
                    client.call_raw(
                        [
                            {
                                "jsonrpc": "2.0",
                                "id": 42,
                                "method": "ping",
                                "params": [],
                            },
                            {
                                "jsonrpc": "2.0",
                                "id": 43,
                                "method": "ping",
                                "params": [],
                            },
                        ],
                        timeout=3.0,
                    )
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    errs.append(exc)

            worker = threading.Thread(target=_first_batch)
            worker.start()
            got_first.wait(timeout=2.0)
            with pytest.raises(RuntimeError):
                client.call_raw(
                    [
                        {"jsonrpc": "2.0", "id": 43, "method": "ping", "params": []},
                        {"jsonrpc": "2.0", "id": 42, "method": "ping", "params": []},
                    ],
                    timeout=0.5,
                )
            hold.set()
            worker.join(timeout=2.0)
            assert len(errs) == 1 and isinstance(errs[0], SubscriptionClosedError)


def test_ws_invalid_utf8_frame_wakes_waiter_immediately_and_zero_fd_leak():
    hold = threading.Event()
    sent_bad = threading.Event()

    def _invalid_utf8_handler(conn: socket.socket) -> None:
        conn.settimeout(4.0)
        _ws_handshake(conn)
        # Send fragmented invalid UTF-8 text frame without ever replying to Close
        conn.sendall(_ws_pack_frame(1, b"\xff\xfe", fin=False))
        conn.sendall(_ws_pack_frame(0, b"\x80\x81", fin=True))
        sent_bad.set()
        hold.wait(timeout=3.0)

    fd_dir = Path("/dev/fd")
    with _mock_tcp_server(_invalid_utf8_handler) as (host, port):
        gc.collect()
        baseline_fds = len(os.listdir(fd_dir)) if fd_dir.is_dir() else 0
        ws_client = WsSubscriptionClient(host, port, timeout=3.0)
        try:
            sent_bad.wait(timeout=2.0)
            start_ts = time.monotonic()
            with pytest.raises(SubscriptionClosedError) as exc_info:
                ws_client.wait_push(timeout=3.0)
            elapsed = time.monotonic() - start_ts
            assert elapsed < 0.5, f"Reader blocked on close handshake ({elapsed:.2f}s)"
            assert exc_info.value.close_reason in (
                "ws_payload_error",
                "utf8_decode_error",
            )
            # pylint: disable=protected-access
            reader_thread = ws_client._reader_thread
            assert reader_thread is not None
            reader_thread.join(timeout=1.0)
            assert not reader_thread.is_alive()
            assert ws_client._ws.sock is None
        finally:
            hold.set()
            ws_client.close()
        gc.collect()
        if fd_dir.is_dir():
            assert len(os.listdir(fd_dir)) <= baseline_fds


def test_ambiguous_concurrent_requests_and_duplicate_wait_response_rejected():
    hold = threading.Event()
    received_first = threading.Event()

    def _silent_then_eof(conn: socket.socket) -> None:
        conn.settimeout(3.0)
        try:
            conn.recv(256)
        except OSError:
            pass
        received_first.set()
        hold.wait(timeout=2.0)

    with _mock_tcp_server(_silent_then_eof) as (host, port):
        with TcpSubscriptionClient(host, port, timeout=5.0) as client:
            errors: List[BaseException] = []
            started = threading.Event()

            def _waiter_one() -> None:
                started.set()
                try:
                    client.wait_response(req_id=99, timeout=5.0)
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    errors.append(exc)

            worker = threading.Thread(target=_waiter_one)
            worker.start()
            started.wait(timeout=1.0)
            # Wait briefly until waiter 99 is registered
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    client.wait_response(req_id=99, timeout=0.05)
                except ValueError:
                    break
                except TimeoutError:
                    continue
            else:
                raise AssertionError("Expected duplicate wait_response(99) ValueError")

            # Also test concurrent anonymous ambiguity rejection
            anon_errors: List[BaseException] = []

            def _anon_call() -> None:
                try:
                    client.call_raw("{bad", timeout=5.0)
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    anon_errors.append(exc)

            anon_worker = threading.Thread(target=_anon_call)
            anon_worker.start()
            received_first.wait(timeout=2.0)
            with pytest.raises(RuntimeError):
                client.call_raw("{bad2", timeout=0.5)

            # Release server -> EOF wakes BOTH original waiter 99 and anon waiter immediately
            start_close = time.monotonic()
            hold.set()
            worker.join(timeout=2.0)
            anon_worker.join(timeout=2.0)
            assert (time.monotonic() - start_close) < 1.5
            assert len(errors) == 1 and isinstance(errors[0], SubscriptionClosedError)
            assert len(anon_errors) == 1 and isinstance(
                anon_errors[0], SubscriptionClosedError
            )


def test_waiter_identity_cleanup_on_timeout_and_send_failure(monkeypatch):
    first = _ResponseWaiter()
    second = _ResponseWaiter()
    assert first is not second and first != second
    items = [first, second]
    assert _remove_by_identity(items, second) is True
    assert items == [first]

    def _silent_handler(conn: socket.socket) -> None:
        conn.settimeout(1.0)
        try:
            conn.recv(64)
        except OSError:
            pass

    with _mock_tcp_server(_silent_handler) as (host, port):
        with TcpSubscriptionClient(host, port, timeout=2.0) as client:

            def _boom(_payload: Any) -> None:
                raise OSError("injected send error")

            monkeypatch.setattr(client, "send_raw", _boom)
            with pytest.raises(OSError, match="injected send error"):
                client.call_raw("{bad", timeout=1.0)
            # Failed send must have removed its anon waiter so a subsequent call is not blocked
            with pytest.raises(OSError, match="injected send error"):
                client.call_raw("{bad", timeout=1.0)


def test_ws_server_close_zero_fd_leak_across_eight_cycles():
    def _close_immediately(conn: socket.socket) -> None:
        conn.settimeout(3.0)
        _ws_handshake(conn)
        conn.sendall(_ws_pack_frame(8, struct.pack("!H", 1000) + b"done"))
        try:
            _ws_read_client_frame(conn)
        except (EOFError, OSError):
            pass

    fd_dir = Path("/dev/fd")
    with _mock_tcp_server(_close_immediately) as (host, port):
        gc.collect()
        baseline_fds = len(os.listdir(fd_dir)) if fd_dir.is_dir() else 0
        for _ in range(8):
            ws_client = WsSubscriptionClient(host, port, timeout=5.0)
            assert ws_client.wait_closed(timeout=3.0) is True
            assert ws_client.close_reason == "ws_close_frame"
            ws_client.close()
            ws_client.close()
            # pylint: disable=protected-access
            reader_thread = ws_client._reader_thread
            assert reader_thread is not None
            reader_thread.join(timeout=1.0)
            assert not reader_thread.is_alive()
            assert ws_client._ws.sock is None
        gc.collect()
        if fd_dir.is_dir():
            after_fds = len(os.listdir(fd_dir))
            assert (
                after_fds <= baseline_fds
            ), f"WS socket FD leak detected: before={baseline_fds}, after={after_fds}"


@pytest.mark.parametrize(
    "bad_inner_json",
    [
        '{"value": NaN}',
        '{"value": Infinity}',
        '{"value": -Infinity}',
        "NaN",
        "Infinity",
        "-Infinity",
    ],
)
def test_parse_push_payload_rejects_non_standard_json_constants(bad_inner_json):
    frame = {
        "jsonrpc": "2.0",
        "method": "subscribe",
        "params": {"subscription": _SUB_ID_A, "result": bad_inner_json},
    }
    with pytest.raises(AssertionError):
        parse_push_payload(frame, expected_sub_id=_SUB_ID_A)


def test_pool_reconciliation_missing_keys_raise_assertion_error():
    entry = _sample_pool_entry(_H256_A)
    bad_cases = [
        # pool_entry is not a dict
        {
            ("get_raw_tx_pool", json.dumps([True], sort_keys=True)): {
                "pending": {_H256_A: None},
                "proposed": {},
            }
        },
        # pool_entry missing fee
        {
            ("get_raw_tx_pool", json.dumps([True], sort_keys=True)): {
                "pending": {
                    _H256_A: {
                        "cycles": entry["cycles"],
                        "size": entry["size"],
                        "timestamp": entry["timestamp"],
                    }
                },
                "proposed": {},
            }
        },
        # get_transaction missing cycles
        {
            ("get_raw_tx_pool", json.dumps([True], sort_keys=True)): {
                "pending": {
                    _H256_A: {
                        "cycles": entry["cycles"],
                        "size": entry["size"],
                        "fee": entry["fee"],
                        "timestamp": entry["timestamp"],
                    }
                },
                "proposed": {},
            },
            ("get_transaction", json.dumps([_H256_A, "0x2", False], sort_keys=True)): {
                "transaction": entry["transaction"],
                "fee": entry["fee"],
                "time_added_to_pool": entry["timestamp"],
                "tx_status": {"status": "pending"},
            },
        },
        # get_transaction.tx_status is None
        {
            ("get_raw_tx_pool", json.dumps([True], sort_keys=True)): {
                "pending": {
                    _H256_A: {
                        "cycles": entry["cycles"],
                        "size": entry["size"],
                        "fee": entry["fee"],
                        "timestamp": entry["timestamp"],
                    }
                },
                "proposed": {},
            },
            ("get_transaction", json.dumps([_H256_A, "0x2", False], sort_keys=True)): {
                "transaction": entry["transaction"],
                "cycles": entry["cycles"],
                "fee": entry["fee"],
                "time_added_to_pool": entry["timestamp"],
                "tx_status": None,
            },
        },
    ]
    for responses in bad_cases:
        with pytest.raises(AssertionError):
            assert_topic_matches_http("new_transaction", entry, _FakeHttpRpc(responses))


def test_log_reconciliation_strict_verify_hash_number_and_calendar_date():
    # Valid non-block verify log & valid leap date pass without calling get_header
    non_block_log = _sample_log_entry("[verify block] uncle: 0x1234")
    non_block_log["date"] = "2024-02-29 23:59:59.999 +00:00"
    assert (
        assert_topic_matches_http("log", non_block_log, _FakeHttpRpc({}))
        == non_block_log
    )

    # Invalid calendar dates fail with AssertionError
    for bad_date in (
        "2026-99-88 66:77:88.999 +00:00",
        "2026-02-29 00:00:00.000 +00:00",
        "2026-13-01 00:00:00.000 +00:00",
    ):
        with pytest.raises(AssertionError):
            assert_topic_matches_http(
                "log", dict(non_block_log, date=bad_date), _FakeHttpRpc({})
            )

    # Empty height / empty hash / partial block-or-hash labels fail with AssertionError
    for malformed_msg in (
        f"block: , hash: {_H256_A}",
        "block: 16, hash: , epoch: 0x0",
        "block: 16, hash:",
        "block: ",
        f"hash: {_H256_A}",
    ):
        with pytest.raises(AssertionError):
            assert_topic_matches_http(
                "log", _sample_log_entry(malformed_msg), _FakeHttpRpc({})
            )

    # 63-hex and 65-hex hashes in verify block log fail with AssertionError
    for bad_hash in ("0x" + "1" * 63, "0x" + "1" * 65):
        with pytest.raises(AssertionError):
            assert_topic_matches_http(
                "log",
                _sample_log_entry(f"block: 16, hash: {bad_hash}, epoch: 0x0"),
                _FakeHttpRpc({}),
            )

    # Off-by-1 get_header.hash, trailing \n number, and missing keys fail with AssertionError
    valid_log = _sample_log_entry(f"block: 16, hash: {_H256_A}, epoch: 0x0")
    for bad_header in (
        dict(_sample_header(), hash=_H256_B),
        dict(_sample_header(), number="0x10\n"),
        {"number": "0x10"},
        {"hash": _H256_A},
    ):
        rpc = _FakeHttpRpc(
            {("get_header", json.dumps([_H256_A], sort_keys=True)): bad_header}
        )
        with pytest.raises(AssertionError):
            assert_topic_matches_http("log", valid_log, rpc)


def test_cross_leak_and_parity_strict_containers_and_bool_int_separation():
    push_true = _make_push_frame(_SUB_ID_A, {"flag": True, "items": [False, 1]})
    push_int = _make_push_frame(_SUB_ID_B, {"flag": 1, "items": [0, True]})

    # bool != int even without topic specified
    with pytest.raises(AssertionError):
        assert_ws_tcp_parity([push_true], [push_int])

    # Non-list/tuple containers must raise AssertionError (never TypeError/silent pass)
    for bad_container in ({}, None, "not-a-seq", 123):
        with pytest.raises(AssertionError):
            assert_no_cross_subscription_leak(bad_container, [_SUB_ID_A])  # type: ignore[arg-type]
        with pytest.raises(AssertionError):
            assert_ws_tcp_parity(bad_container, [])  # type: ignore[arg-type]
        with pytest.raises(AssertionError):
            assert_ws_tcp_parity([], bad_container)  # type: ignore[arg-type]

    # Unhashable / non-string / invalid allowed_sub_ids raise AssertionError
    for bad_allowed in ([[]], [True], _SUB_ID_A, {}, None):
        with pytest.raises(AssertionError):
            assert_no_cross_subscription_leak(
                [push_true], bad_allowed  # type: ignore[arg-type]
            )


# ---------------------------------------------------------------------------
# 3. Live CKB single-node WS & TCP foundation smoke tests
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="foundation_sub_node")
def fixture_foundation_sub_node(
    request: pytest.FixtureRequest,
) -> Iterator[SubNodeHandle]:
    spec = SubNodeSpec(
        name="sub_foundation_smoke",
        premine_blocks=15,
        enable_ws=True,
        enable_tcp=True,
        wait_indexer=True,
    )
    with managed_sub_node(
        spec=spec, keep_logs_on_error=True, request=request
    ) as handle:
        yield handle


def _subscribe_core_topics(client: Any) -> Dict[str, str]:
    topics = ("new_tip_header", "new_tip_block", "log")
    return {topic: client.subscribe(topic) for topic in topics}


def _collect_block_pushes(
    client: Any,
    sub_ids: Dict[str, str],
    expected_log_substr: str,
) -> Dict[str, Dict[str, Any]]:
    def _is_target_log(frame: Dict[str, Any]) -> bool:
        payload = parse_push_payload(frame)
        return (
            isinstance(payload, dict)
            and payload.get("target") == "ckb_chain::verify"
            and expected_log_substr in str(payload.get("message", ""))
        )

    return {
        "new_tip_header": client.wait_push(
            sub_id=sub_ids["new_tip_header"], timeout=10.0
        ),
        "new_tip_block": client.wait_push(
            sub_id=sub_ids["new_tip_block"], timeout=10.0
        ),
        "log": client.wait_push(
            sub_id=sub_ids["log"], predicate=_is_target_log, timeout=10.0
        ),
    }


def _assert_block16_reconciled(
    asserter: SubscriptionAsserter,
    ws_ids: Dict[str, str],
    tcp_ids: Dict[str, str],
    pushes: Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]],
    expected_hash: str,
) -> None:
    ws_pushes, tcp_pushes = pushes
    ws_hdr = asserter.reconcile_header(
        ws_pushes["new_tip_header"], expected_sub_id=ws_ids["new_tip_header"]
    )
    ws_blk = asserter.reconcile_block(
        ws_pushes["new_tip_block"], expected_sub_id=ws_ids["new_tip_block"]
    )
    asserter.assert_log_entry(ws_pushes["log"], expected_sub_id=ws_ids["log"])
    assert_header_block_pair(ws_hdr, ws_blk)
    assert ws_hdr["hash"] == expected_hash

    for topic in ("new_tip_header", "new_tip_block", "log"):
        asserter.assert_topic_matches_http(
            topic, tcp_pushes[topic], expected_sub_id=tcp_ids[topic]
        )
        assert_ws_tcp_parity([ws_pushes[topic]], [tcp_pushes[topic]], topic=topic)


def test_real_ckb_ws_and_tcp_header_block_log_smoke(foundation_sub_node: SubNodeHandle):
    asserter = SubscriptionAsserter(foundation_sub_node.client)
    assert (
        len(
            {
                foundation_sub_node.rpc_port,
                foundation_sub_node.p2p_port,
                foundation_sub_node.ws_port,
                foundation_sub_node.tcp_port,
            }
            - {None}
        )
        == 4
    )

    with (
        foundation_sub_node.open_ws() as ws_client,
        foundation_sub_node.open_tcp() as tcp_client,
    ):
        ws_ids = _subscribe_core_topics(ws_client)
        tcp_ids = _subscribe_core_topics(tcp_client)
        assert len(set(ws_ids.values()) | set(tcp_ids.values())) == 6
        for sid in (*ws_ids.values(), *tcp_ids.values()):
            assert_subscription_id(sid)

        ws_client.drain_pushes(sub_id=ws_ids["log"])
        tcp_client.drain_pushes(sub_id=tcp_ids["log"])

        block_hash_16 = foundation_sub_node.client.generate_block()
        ws_pushes = _collect_block_pushes(
            ws_client, ws_ids, f"block: 16, hash: {block_hash_16}"
        )
        tcp_pushes = _collect_block_pushes(
            tcp_client, tcp_ids, f"block: 16, hash: {block_hash_16}"
        )

        _assert_block16_reconciled(
            asserter, ws_ids, tcp_ids, (ws_pushes, tcp_pushes), block_hash_16
        )
        assert_no_cross_subscription_leak(
            ws_client.all_pushes,
            allowed_sub_ids=ws_ids.values(),
            forbidden_sub_ids=tcp_ids.values(),
        )
        assert_no_cross_subscription_leak(
            tcp_client.all_pushes,
            allowed_sub_ids=tcp_ids.values(),
            forbidden_sub_ids=ws_ids.values(),
        )

        # Unsubscribe header on WS & TCP; repeat returns False; block 17 silences header only
        for client, ids in ((ws_client, ws_ids), (tcp_client, tcp_ids)):
            assert client.unsubscribe(ids["new_tip_header"]) is True
            assert client.unsubscribe(ids["new_tip_header"]) is False

        block_hash_17 = foundation_sub_node.client.generate_block()
        for client, ids in ((ws_client, ws_ids), (tcp_client, tcp_ids)):
            blk_17 = asserter.reconcile_block(
                client.wait_push(sub_id=ids["new_tip_block"], timeout=10.0),
                expected_sub_id=ids["new_tip_block"],
            )
            assert blk_17["header"]["hash"] == block_hash_17
            client.expect_no_push(timeout=0.3, sub_id=ids["new_tip_header"])


def test_real_ckb_batch_and_single_interleaving_on_tcp_and_ws(
    foundation_sub_node: SubNodeHandle,
):
    with (
        foundation_sub_node.open_ws() as ws_client,
        foundation_sub_node.open_tcp() as tcp_client,
    ):
        for client in (tcp_client, ws_client):
            client.send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": 41,
                    "method": "get_tip_block_number",
                    "params": [],
                }
            )
            batch_resp = client.call_raw(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 42,
                        "method": "get_tip_block_number",
                        "params": [],
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 43,
                        "method": "get_blockchain_info",
                        "params": [],
                    },
                ]
            )
            assert isinstance(batch_resp, list) and len(batch_resp) == 2
            assert {item["id"] for item in batch_resp} == {42, 43}
            single_resp = client.wait_response(req_id=41, timeout=5.0)
            assert isinstance(single_resp, dict) and single_resp["id"] == 41
            assert "result" in single_resp

        # M1: TCP call_raw(bytes) single, batch, and large line route by ID; WS keeps Binary
        single_bytes = (
            b'{"jsonrpc":"2.0","id":23,"method":"get_tip_block_number","params":[]}\n'
        )
        resp_23 = tcp_client.call_raw(single_bytes, timeout=5.0)
        assert isinstance(resp_23, dict) and resp_23["id"] == 23 and "result" in resp_23

        batch_bytes = (
            b'[{"jsonrpc":"2.0","id":24,"method":"get_tip_block_number","params":[]},'
            b'{"jsonrpc":"2.0","id":25,"method":"get_blockchain_info","params":[]}]\n'
        )
        resp_batch = tcp_client.call_raw(batch_bytes, timeout=5.0)
        assert isinstance(resp_batch, list) and {item["id"] for item in resp_batch} == {
            24,
            25,
        }

        padded_prefix = (
            b'{"jsonrpc":"2.0","id":26,"method":"get_tip_block_number","params":[]'
        )
        large_bytes = padded_prefix + b" " * 131_072 + b"}\n"
        resp_26 = tcp_client.call_raw(large_bytes, timeout=5.0)
        assert isinstance(resp_26, dict) and resp_26["id"] == 26 and "result" in resp_26

        # WS must NOT treat bytes as JSON text (keeps Binary frame semantics)
        # pylint: disable=protected-access
        assert ws_client._peek_structured_payload(single_bytes) is single_bytes


def test_real_ckb_custom_node_spec_modules_notify_and_cleanup():
    modules_no_sub = [m for m in DEFAULT_SUB_MODULES if m != "Subscription"]
    spec = SubNodeSpec(
        name="sub_foundation_custom",
        premine_blocks=0,
        enable_ws=True,
        enable_tcp=True,
        modules=modules_no_sub,
        logger={"filter": "warn", "color": False},
        notify={"notify_tx_timeout": 100},
        wait_indexer=False,
    )
    with managed_sub_node(spec=spec, keep_logs_on_error=False) as custom:
        node_dir = Path(custom.ckb_dir)
        child_pid = custom.node.ckb_pid
        assert node_dir.is_dir() and child_pid > 0
        with custom.open_ws() as ws_client, custom.open_tcp() as tcp_client:
            assert_jsonrpc_error(
                ws_client.call_full("subscribe", ["new_tip_header"]), -32601
            )
            assert_jsonrpc_error(
                tcp_client.call_full("subscribe", ["new_tip_header"]), -32601
            )
    assert not node_dir.exists()
    assert custom.node.ckb_pid == -1
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
