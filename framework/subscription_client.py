# pylint: disable=too-many-lines
"""Duplex TCP and WebSocket JSON-RPC 2.0 subscription clients for Domain 5 (SUB).

Provides a unified, thread-safe interface (`TcpSubscriptionClient` and
`WsSubscriptionClient`) backed by a background demultiplexer thread:
- Routes RPC responses to pending request waiters keyed by JSON-RPC `id`
  (preserving Python type distinction such as `0` vs `False` and `None`).
- Routes `method == "subscribe"` notifications to per-subscription queues and
  an ordered global history log (`all_pushes`) without losing interleaved pushes.
- Tracks peer EOF / Close frames / codec errors (`wait_closed`, `close_reason`,
  `close_code`, `last_error`) for disconnect and 2 MiB truncation assertions.
- Exposes raw WS control frames (Ping/Pong/Binary/Close, configurable
  `auto_pong`, custom HTTP upgrade headers) and raw TCP byte / RST helpers.
- Uses `selectors` + wakeup socketpair + `threading.Condition` deadlines,
  avoiding legacy stdlib telnet clients, racy non-blocking reads, and blind sleeps.
"""

from collections import Counter, deque
from dataclasses import dataclass
import json
import re
import selectors
import socket
import struct
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple, Union

from websocket import (
    ABNF,
    WebSocket,
    WebSocketConnectionClosedException,
    WebSocketException,
    WebSocketPayloadException,
    WebSocketProtocolException,
    WebSocketTimeoutException,
    create_connection,
)

from framework.rpc import UNSET

_SUB_ID_RE = re.compile(r"\A0x[0-9a-f]{32}\Z")
_OPCODE_KIND = {
    ABNF.OPCODE_BINARY: "binary",
    ABNF.OPCODE_CLOSE: "close",
    ABNF.OPCODE_PING: "ping",
    ABNF.OPCODE_PONG: "pong",
}

__all__ = [
    "SubscriptionClosedError",
    "WsClientOptions",
    "WsControlFrame",
    "BaseSubscriptionClient",
    "TcpSubscriptionClient",
    "WsSubscriptionClient",
]


class SubscriptionClosedError(ConnectionError):
    """Raised when a subscription transport closes while awaiting a frame."""

    def __init__(
        self,
        message: str,
        close_reason: Optional[str] = None,
        last_error: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.close_reason = close_reason
        self.last_error = last_error


@dataclass(frozen=True)
class WsClientOptions:
    """Optional WebSocket handshake and control-frame settings."""

    path: str = "/"
    headers: Optional[Dict[str, str]] = None
    auto_pong: bool = True
    subprotocols: Optional[List[str]] = None


@dataclass(frozen=True)
class WsControlFrame:
    """Observed non-text WebSocket frame (ping, pong, close, or binary)."""

    opcode: int
    kind: str
    payload: bytes
    received_at: float
    close_code: Optional[int] = None


@dataclass(eq=False)
class _ResponseWaiter:
    """Internal response slot compared strictly by object identity (`is`)."""

    batch_id_counts: Optional[Counter] = None
    allow_any_unmatched: bool = False
    ready: bool = False
    value: Any = None
    closed: bool = False
    close_reason: Optional[str] = None
    last_error: Optional[BaseException] = None


def _id_key(req_id: Any) -> Tuple[str, Any]:
    """Key JSON-RPC `id` by `(type_name, value)` so `0`/`False` and `1`/`True` never collide."""
    return (type(req_id).__name__, req_id)


def _extract_request_batch_id_counts(items: List[Any]) -> Optional[Counter]:
    """Extract expected typed response ID multiset for a JSON-RPC batch request.

    Skips pure JSON-RPC notification dicts (no `id` key with string `method`),
    preserves explicit `id: None` as `("NoneType", None)`, and counts malformed
    non-dict/methodless items as `("NoneType", None)` since JSON-RPC 2.0 replies
    with `id: null` error objects for them. Returns `None` for empty or
    notification-only batches.
    """
    if not items:
        return None
    counts: Counter = Counter()
    for item in items:
        if not isinstance(item, dict):
            counts[_id_key(None)] += 1
        elif "id" in item:
            counts[_id_key(item["id"])] += 1
        elif item.get("jsonrpc") == "2.0" and isinstance(item.get("method"), str):
            continue
        else:
            counts[_id_key(None)] += 1
    return counts if counts else None


def _extract_response_batch_id_counts(items: List[Any]) -> Optional[Counter]:
    """Extract typed ID multiset from a JSON-RPC batch response list."""
    if not items:
        return None
    counts: Counter = Counter()
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            return None
        counts[_id_key(item["id"])] += 1
    return counts


def _remove_by_identity(container: Any, target: _ResponseWaiter) -> bool:
    """Remove `target` from a list/deque strictly by object identity (`is`)."""
    for idx, item in enumerate(container):
        if item is target:
            del container[idx]
            return True
    return False


def _peek_structured_text_or_obj(
    payload: Union[bytes, str, Dict[str, Any], List[Any]],
) -> Any:
    """Return structured JSON object/list if payload is dict/list or valid JSON text."""
    if isinstance(payload, (dict, list)):
        return payload
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            return payload
        if isinstance(parsed, (dict, list)):
            return parsed
    return payload


def _is_push_notification(msg: Any) -> bool:
    """Return True iff `msg` is a JSON-RPC subscription notification frame."""
    return (
        isinstance(msg, dict) and msg.get("method") == "subscribe" and "id" not in msg
    )


def _extract_sub_id(push_msg: Dict[str, Any]) -> Optional[str]:
    params = push_msg.get("params")
    if not isinstance(params, dict):
        return None
    sub_id = params.get("subscription")
    return sub_id if isinstance(sub_id, str) else None


def _matches_push(
    push_msg: Dict[str, Any],
    sub_id: Optional[str],
    predicate: Optional[Callable[[Dict[str, Any]], bool]],
) -> bool:
    if sub_id is not None and _extract_sub_id(push_msg) != sub_id:
        return False
    if predicate is not None and not predicate(push_msg):
        return False
    return True


def _serialize_json_payload(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    return json.dumps(payload)


def _parse_close_code(payload: bytes) -> Optional[int]:
    if len(payload) >= 2:
        return int(struct.unpack("!H", payload[:2])[0])
    return None


class BaseSubscriptionClient:  # pylint: disable=too-many-instance-attributes
    """Base duplex JSON-RPC 2.0 subscription client with background demultiplexer."""

    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = timeout
        self._next_id = 1
        self._id_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._cond = threading.Condition()

        self._pending_by_id: Dict[Tuple[str, Any], _ResponseWaiter] = {}
        self._batch_waiters: List[_ResponseWaiter] = []
        self._anon_waiters: Deque[_ResponseWaiter] = deque()
        self._unmatched_responses: Deque[Any] = deque()

        self._pending_pushes: Deque[Dict[str, Any]] = deque()
        self._all_pushes: List[Dict[str, Any]] = []
        self._malformed_frames: List[str] = []

        self._closing = False
        self._closed = False
        self._closed_by_peer = False
        self._close_reason: Optional[str] = None
        self._close_code: Optional[int] = None
        self._last_error: Optional[BaseException] = None

        self._stop_event = threading.Event()
        self._wakeup_r, self._wakeup_w = socket.socketpair()
        self._wakeup_r.setblocking(False)
        self._wakeup_w.setblocking(False)
        self._reader_thread: Optional[threading.Thread] = None

    def _start_reader(self, thread_name: str) -> None:
        self._reader_thread = threading.Thread(
            target=self._reader_entry,
            name=thread_name,
            daemon=True,
        )
        self._reader_thread.start()

    def _reader_entry(self) -> None:
        try:
            self._reader_loop()
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            self._mark_closed("reader_error", error=exc)
        finally:
            if not self._closed:
                self._mark_closed("eof")

    def _reader_loop(self) -> None:
        raise NotImplementedError

    def _send_wire(self, payload: Union[bytes, str, Dict[str, Any], List[Any]]) -> None:
        raise NotImplementedError

    def _shutdown_transport(self) -> None:
        raise NotImplementedError

    def _close_transport(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> "BaseSubscriptionClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @property
    def is_closed(self) -> bool:
        """Return True once the transport has closed (locally or by peer)."""
        with self._cond:
            return self._closed

    @property
    def closed_by_peer(self) -> bool:
        """Return True if the reader stopped due to peer EOF, close frame, or error."""
        with self._cond:
            return self._closed_by_peer

    @property
    def close_reason(self) -> Optional[str]:
        """Short reason tag describing why the connection closed."""
        with self._cond:
            return self._close_reason

    @property
    def close_code(self) -> Optional[int]:
        """Optional WebSocket close status code received from peer."""
        with self._cond:
            return self._close_code

    @property
    def last_error(self) -> Optional[BaseException]:
        """Underlying exception captured by the reader loop, if any."""
        with self._cond:
            return self._last_error

    @property
    def all_pushes(self) -> List[Dict[str, Any]]:
        """Ordered snapshot of every push notification received on this connection."""
        with self._cond:
            return list(self._all_pushes)

    @property
    def malformed_frames(self) -> List[str]:
        """Snapshot of non-JSON text frames received outside a waiting raw call."""
        with self._cond:
            return list(self._malformed_frames)

    def _signal_wakeup(self) -> None:
        try:
            self._wakeup_w.send(b"\x01")
        except OSError:
            pass

    def _mark_closed(
        self,
        reason: str,
        error: Optional[BaseException] = None,
        close_code: Optional[int] = None,
    ) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._closed_by_peer = not self._closing
            self._close_reason = "client_closed" if self._closing else reason
            self._close_code = close_code
            self._last_error = error
            all_waiters = (
                list(self._pending_by_id.values())
                + list(self._batch_waiters)
                + list(self._anon_waiters)
            )
            self._pending_by_id.clear()
            self._batch_waiters.clear()
            self._anon_waiters.clear()
            for waiter in all_waiters:
                waiter.closed = True
                waiter.close_reason = self._close_reason
                waiter.last_error = error
            self._cond.notify_all()

    def _deliver_waiter(self, waiter: _ResponseWaiter, value: Any) -> None:
        waiter.value = value
        waiter.ready = True

    def _peek_structured_payload(
        self, payload: Union[bytes, str, Dict[str, Any], List[Any]]
    ) -> Any:
        return _peek_structured_text_or_obj(payload)

    def _route_batch_response_locked(self, decoded: List[Any]) -> bool:
        resp_counts = _extract_response_batch_id_counts(decoded)
        if resp_counts is not None:
            for idx, waiter in enumerate(self._batch_waiters):
                if waiter.batch_id_counts == resp_counts:
                    del self._batch_waiters[idx]
                    self._deliver_waiter(waiter, decoded)
                    return True
        if self._anon_waiters and self._anon_waiters[0].allow_any_unmatched:
            self._deliver_waiter(self._anon_waiters.popleft(), decoded)
            return True
        return False

    def _route_dict_response_locked(self, decoded: Dict[str, Any]) -> bool:
        target: Optional[_ResponseWaiter] = None
        if "id" in decoded:
            target = self._pending_by_id.pop(_id_key(decoded["id"]), None)
            if target is None and decoded["id"] is None:
                if self._anon_waiters:
                    target = self._anon_waiters.popleft()
                else:
                    for idx, batch_waiter in enumerate(self._batch_waiters):
                        if batch_waiter.batch_id_counts is None:
                            target = self._batch_waiters.pop(idx)
                            break
            elif (
                target is None
                and self._anon_waiters
                and self._anon_waiters[0].allow_any_unmatched
            ):
                target = self._anon_waiters.popleft()
        elif self._anon_waiters:
            target = self._anon_waiters.popleft()

        if target is None:
            return False
        self._deliver_waiter(target, decoded)
        return True

    def _handle_text_message(self, text: str) -> None:
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            with self._cond:
                if self._anon_waiters:
                    self._deliver_waiter(self._anon_waiters.popleft(), text)
                else:
                    self._malformed_frames.append(text)
                self._cond.notify_all()
            return

        if _is_push_notification(decoded):
            with self._cond:
                self._all_pushes.append(decoded)
                self._pending_pushes.append(decoded)
                self._cond.notify_all()
            return

        with self._cond:
            routed = False
            if isinstance(decoded, list):
                routed = self._route_batch_response_locked(decoded)
            elif isinstance(decoded, dict):
                routed = self._route_dict_response_locked(decoded)
            elif self._anon_waiters:
                self._deliver_waiter(self._anon_waiters.popleft(), decoded)
                routed = True
            if not routed:
                self._unmatched_responses.append(decoded)
            self._cond.notify_all()

    def _unregister_waiter_locked(
        self,
        waiter: _ResponseWaiter,
        key: Optional[Tuple[str, Any]] = None,
    ) -> None:
        if key is not None and self._pending_by_id.get(key) is waiter:
            self._pending_by_id.pop(key, None)
            return
        if _remove_by_identity(self._batch_waiters, waiter):
            return
        _remove_by_identity(self._anon_waiters, waiter)

    def _next_request_id(self) -> int:
        with self._id_lock:
            call_id = self._next_id
            self._next_id += 1
            return call_id

    def _await_waiter(
        self,
        waiter: _ResponseWaiter,
        timeout: float,
        key: Optional[Tuple[str, Any]] = None,
    ) -> Any:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not waiter.ready and not waiter.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._unregister_waiter_locked(waiter, key=key)
                    raise TimeoutError(
                        f"Timed out after {timeout:.2f}s waiting for JSON-RPC response"
                    )
                self._cond.wait(remaining)
            if waiter.ready:
                return waiter.value
            raise SubscriptionClosedError(
                f"Connection closed while waiting for response ({waiter.close_reason})",
                close_reason=waiter.close_reason,
                last_error=waiter.last_error,
            )

    def _register_batch_waiter_locked(self, items: List[Any]) -> _ResponseWaiter:
        batch_counts = _extract_request_batch_id_counts(items)
        if batch_counts is None:
            if (
                any(w.batch_id_counts is None for w in self._batch_waiters)
                or self._anon_waiters
                or _id_key(None) in self._pending_by_id
            ):
                raise RuntimeError(
                    "Concurrent ambiguous empty/anonymous/id=None request in flight"
                )
            waiter = _ResponseWaiter(batch_id_counts=None)
            self._batch_waiters.append(waiter)
            return waiter
        for existing in self._batch_waiters:
            if existing.batch_id_counts == batch_counts:
                raise RuntimeError(
                    "Concurrent batch request with identical expected ID multiset"
                )
        waiter = _ResponseWaiter(batch_id_counts=batch_counts)
        self._batch_waiters.append(waiter)
        return waiter

    def _register_call_waiter_locked(
        self, payload: Union[bytes, str, Dict[str, Any], List[Any]]
    ) -> Tuple[_ResponseWaiter, Optional[Tuple[str, Any]]]:
        structured = self._peek_structured_payload(payload)
        if isinstance(structured, dict) and "id" in structured:
            key = _id_key(structured["id"])
            if key in self._pending_by_id:
                raise ValueError(
                    f"Duplicate in-flight JSON-RPC id: {structured['id']!r}"
                )
            if structured["id"] is None and (
                self._anon_waiters
                or any(w.batch_id_counts is None for w in self._batch_waiters)
            ):
                raise RuntimeError(
                    "Ambiguous concurrent id=None and anonymous/empty-batch request"
                )
            waiter = _ResponseWaiter()
            self._pending_by_id[key] = waiter
            return waiter, key
        if isinstance(structured, list):
            return self._register_batch_waiter_locked(structured), None
        if (
            self._anon_waiters
            or _id_key(None) in self._pending_by_id
            or any(w.batch_id_counts is None for w in self._batch_waiters)
        ):
            raise RuntimeError(
                "Concurrent anonymous raw request is ambiguous with active waiter"
            )
        waiter = _ResponseWaiter(allow_any_unmatched=False)
        self._anon_waiters.append(waiter)
        return waiter, None

    def send_raw(self, payload: Union[bytes, str, Dict[str, Any], List[Any]]) -> None:
        """Send a raw frame or JSON-RPC payload without awaiting a response."""
        with self._send_lock:
            self._send_wire(payload)

    def call_raw(
        self,
        payload: Union[bytes, str, Dict[str, Any], List[Any]],
        timeout: Optional[float] = None,
    ) -> Any:
        """Send `payload` and wait for its matching JSON-RPC response (dict or batch list)."""
        eff_timeout = self._timeout if timeout is None else timeout
        with self._cond:
            if self._closed:
                raise SubscriptionClosedError(
                    f"Cannot send request on closed connection ({self._close_reason})",
                    close_reason=self._close_reason,
                    last_error=self._last_error,
                )
            waiter, key = self._register_call_waiter_locked(payload)

        try:
            self.send_raw(payload)
        except BaseException:
            with self._cond:
                self._unregister_waiter_locked(waiter, key=key)
            raise

        return self._await_waiter(waiter, eff_timeout, key=key)

    def call_full(
        self,
        method: str,
        params: Any = UNSET,
        req_id: Any = UNSET,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Send a JSON-RPC 2.0 request and return the full response object."""
        call_id = self._next_request_id() if req_id is UNSET else req_id
        payload: Dict[str, Any] = {
            "id": call_id,
            "jsonrpc": "2.0",
            "method": method,
        }
        if params is not UNSET:
            payload["params"] = params
        resp = self.call_raw(payload, timeout=timeout)
        assert isinstance(resp, dict), f"Expected JSON-RPC dict response, got {resp!r}"
        return resp

    def wait_response(
        self,
        req_id: Any = UNSET,
        timeout: Optional[float] = None,
    ) -> Any:
        """Await an unmatched RPC response (e.g. after pipelined `send_raw` calls)."""
        eff_timeout = self._timeout if timeout is None else timeout
        key = None if req_id is UNSET else _id_key(req_id)

        with self._cond:
            if key is not None:
                for idx, item in enumerate(self._unmatched_responses):
                    if (
                        isinstance(item, dict)
                        and "id" in item
                        and _id_key(item["id"]) == key
                    ):
                        del self._unmatched_responses[idx]
                        return item
            elif self._unmatched_responses:
                return self._unmatched_responses.popleft()

            if self._closed:
                raise SubscriptionClosedError(
                    f"Connection closed before response arrived ({self._close_reason})",
                    close_reason=self._close_reason,
                    last_error=self._last_error,
                )
            if key is not None:
                if key in self._pending_by_id:
                    raise ValueError(
                        f"Duplicate in-flight waiter for JSON-RPC id: {req_id!r}"
                    )
                if req_id is None and (
                    self._anon_waiters
                    or any(w.batch_id_counts is None for w in self._batch_waiters)
                ):
                    raise RuntimeError(
                        "Ambiguous concurrent wait_response(None) and anonymous waiter"
                    )
                waiter = _ResponseWaiter()
                self._pending_by_id[key] = waiter
            else:
                if (
                    self._anon_waiters
                    or _id_key(None) in self._pending_by_id
                    or any(w.batch_id_counts is None for w in self._batch_waiters)
                ):
                    raise RuntimeError(
                        "Concurrent anonymous wait_response is ambiguous"
                    )
                waiter = _ResponseWaiter(allow_any_unmatched=True)
                self._anon_waiters.append(waiter)

        return self._await_waiter(waiter, eff_timeout, key=key)

    def subscribe(self, topic: str, timeout: Optional[float] = None) -> str:
        """Subscribe to `topic`, validate the 34-char `sub_id`, and return it."""
        resp = self.call_full("subscribe", [topic], timeout=timeout)
        assert (
            "error" not in resp and "result" in resp
        ), f"subscribe({topic!r}) failed: {resp!r}"
        sub_id = resp["result"]
        assert isinstance(sub_id, str) and _SUB_ID_RE.fullmatch(
            sub_id
        ), f"Invalid subscription_id returned for {topic!r}: {sub_id!r}"
        return sub_id

    def unsubscribe(self, sub_id: str, timeout: Optional[float] = None) -> bool:
        """Unsubscribe `sub_id` and return the boolean result."""
        resp = self.call_full("unsubscribe", [sub_id], timeout=timeout)
        assert (
            "error" not in resp and "result" in resp
        ), f"unsubscribe({sub_id!r}) failed: {resp!r}"
        result = resp["result"]
        assert isinstance(
            result, bool
        ), f"Expected bool result from unsubscribe, got {resp!r}"
        return result

    def _pop_matching_push_locked(
        self,
        sub_id: Optional[str],
        predicate: Optional[Callable[[Dict[str, Any]], bool]],
    ) -> Optional[Dict[str, Any]]:
        for idx, msg in enumerate(self._pending_pushes):
            if _matches_push(msg, sub_id, predicate):
                del self._pending_pushes[idx]
                return msg
        return None

    def wait_push(
        self,
        sub_id: Optional[str] = None,
        predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Wait for and pop the next matching raw push notification within `timeout`."""
        eff_timeout = self._timeout if timeout is None else timeout
        deadline = time.monotonic() + eff_timeout
        with self._cond:
            while True:
                found = self._pop_matching_push_locked(sub_id, predicate)
                if found is not None:
                    return found
                if self._closed:
                    raise SubscriptionClosedError(
                        f"Connection closed while waiting for push ({self._close_reason})",
                        close_reason=self._close_reason,
                        last_error=self._last_error,
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {eff_timeout:.2f}s waiting for push "
                        f"(sub_id={sub_id!r})"
                    )
                self._cond.wait(remaining)

    def drain_pushes(self, sub_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Pop and return all currently buffered pushes (optionally filtered by `sub_id`)."""
        with self._cond:
            if sub_id is None:
                drained = list(self._pending_pushes)
                self._pending_pushes.clear()
                return drained
            drained = []
            remaining: Deque[Dict[str, Any]] = deque()
            for msg in self._pending_pushes:
                if _extract_sub_id(msg) == sub_id:
                    drained.append(msg)
                else:
                    remaining.append(msg)
            self._pending_pushes = remaining
            return drained

    def expect_no_push(
        self,
        timeout: float = 0.5,
        sub_id: Optional[str] = None,
        predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> None:
        """Assert that no matching push is buffered or arrives within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for msg in self._pending_pushes:
                    if _matches_push(msg, sub_id, predicate):
                        raise AssertionError(
                            f"Unexpected push received for sub_id={sub_id!r}: {msg!r}"
                        )
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    return
                self._cond.wait(remaining)

    def wait_closed(self, timeout: float = 5.0) -> bool:
        """Wait up to `timeout` seconds for the transport to close; return `is_closed`."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def close(self) -> None:
        """Stop the background reader thread cleanly and close all sockets."""
        with self._cond:
            self._closing = True
        self._stop_event.set()
        self._signal_wakeup()
        self._shutdown_transport()

        thread = self._reader_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

        self._close_transport()
        self._mark_closed("client_closed")
        for sock in (self._wakeup_r, self._wakeup_w):
            try:
                sock.close()
            except OSError:
                pass


class TcpSubscriptionClient(BaseSubscriptionClient):
    """Line-delimited JSON-RPC 2.0 subscription client over stdlib `socket`."""

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        super().__init__(timeout=timeout)
        self._host = host
        self._port = port
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.setblocking(False)
        self._start_reader(f"tcp-sub-{host}:{port}")

    def _peek_structured_payload(
        self, payload: Union[bytes, str, Dict[str, Any], List[Any]]
    ) -> Any:
        """On TCP, also inspect single-line UTF-8 JSON bytes for exact ID/batch routing."""
        if isinstance(payload, bytes):
            stripped = payload.rstrip(b"\r\n")
            if b"\n" in stripped:
                return payload
            try:
                parsed = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return payload
            if isinstance(parsed, (dict, list)):
                return parsed
            return payload
        return super()._peek_structured_payload(payload)

    def _send_wire(self, payload: Union[bytes, str, Dict[str, Any], List[Any]]) -> None:
        if isinstance(payload, bytes):
            data = payload
        elif isinstance(payload, str):
            text = payload if payload.endswith("\n") else payload + "\n"
            data = text.encode("utf-8")
        else:
            data = (json.dumps(payload) + "\n").encode("utf-8")
        self._sendall_blocking(data)

    def _sendall_blocking(self, data: bytes) -> None:
        view = memoryview(data)
        sent = 0
        deadline = time.monotonic() + self._timeout
        with selectors.DefaultSelector() as sel:
            sel.register(self._sock, selectors.EVENT_WRITE)
            while sent < len(view):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "Timed out sending bytes on TCP subscription socket"
                    )
                events = sel.select(timeout=remaining)
                if not events:
                    continue
                try:
                    written = self._sock.send(view[sent:])
                except BlockingIOError:
                    continue
                if written == 0:
                    raise ConnectionResetError("TCP socket closed during send")
                sent += written

    def send_raw_bytes(self, data: bytes) -> None:
        """Send exact raw bytes (for non-UTF-8, partial lines, or >2 MiB line tests)."""
        self.send_raw(data)

    def _flush_lines(self, buf: bytearray) -> None:
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                return
            raw_line = bytes(buf[:nl_idx]).rstrip(b"\r")
            del buf[: nl_idx + 1]
            if not raw_line:
                continue
            try:
                line_text = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                self._mark_closed("utf8_decode_error", error=exc)
                return
            self._handle_text_message(line_text)

    def _reader_loop(self) -> None:
        buf = bytearray()
        with selectors.DefaultSelector() as sel:
            sel.register(self._sock, selectors.EVENT_READ, data="sock")
            sel.register(self._wakeup_r, selectors.EVENT_READ, data="wake")
            while not self._stop_event.is_set() and not self._closed:
                events = sel.select()
                if self._stop_event.is_set():
                    break
                for key, _ in events:
                    if key.data != "sock":
                        continue
                    try:
                        chunk = self._sock.recv(65536)
                    except BlockingIOError:
                        continue
                    except ConnectionResetError as exc:
                        self._mark_closed("connection_reset", error=exc)
                        return
                    except OSError as exc:
                        self._mark_closed("socket_error", error=exc)
                        return
                    if not chunk:
                        self._mark_closed("eof")
                        return
                    buf.extend(chunk)
                    self._flush_lines(buf)

    def _shutdown_transport(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _close_transport(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def close_abrupt(self) -> None:
        """Force TCP RST via `SO_LINGER(1, 0)` and cleanly join the reader thread."""
        with self._cond:
            self._closing = True
        self._stop_event.set()
        self._signal_wakeup()
        try:
            self._sock.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_LINGER,
                struct.pack("ii", 1, 0),
            )
        except OSError:
            pass
        self._close_transport()
        thread = self._reader_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._mark_closed("client_closed")
        for sock in (self._wakeup_r, self._wakeup_w):
            try:
                sock.close()
            except OSError:
                pass


class WsSubscriptionClient(BaseSubscriptionClient):
    """WebSocket JSON-RPC 2.0 subscription client with raw control-frame support."""

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float = 10.0,
        options: Optional[WsClientOptions] = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self._options = options or WsClientOptions()
        self._control_frames: List[WsControlFrame] = []
        self._control_queue: Deque[WsControlFrame] = deque()

        path = (
            self._options.path
            if self._options.path.startswith("/")
            else f"/{self._options.path}"
        )
        url = f"ws://{host}:{port}{path}"
        ws_kwargs: Dict[str, Any] = {"timeout": timeout}
        if self._options.headers:
            ws_kwargs["header"] = dict(self._options.headers)
        if self._options.subprotocols:
            ws_kwargs["subprotocols"] = list(self._options.subprotocols)

        self._ws: WebSocket = create_connection(url, **ws_kwargs)
        self._ws.settimeout(timeout)
        self._start_reader(f"ws-sub-{host}:{port}")

    @property
    def control_frames(self) -> List[WsControlFrame]:
        """Ordered snapshot of all observed Ping/Pong/Close/Binary WS frames."""
        with self._cond:
            return list(self._control_frames)

    def _record_control_frame(
        self,
        opcode: int,
        payload: bytes,
        close_code: Optional[int] = None,
    ) -> WsControlFrame:
        frame = WsControlFrame(
            opcode=opcode,
            kind=_OPCODE_KIND.get(opcode, f"opcode_{opcode}"),
            payload=payload,
            received_at=time.monotonic(),
            close_code=close_code,
        )
        with self._cond:
            self._control_frames.append(frame)
            self._control_queue.append(frame)
            self._cond.notify_all()
        return frame

    def wait_control_frame(
        self,
        kind: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> WsControlFrame:
        """Wait for and pop the next observed WS control/binary frame of `kind`."""
        eff_timeout = self._timeout if timeout is None else timeout
        deadline = time.monotonic() + eff_timeout
        with self._cond:
            while True:
                for idx, item in enumerate(self._control_queue):
                    if kind is None or item.kind == kind:
                        del self._control_queue[idx]
                        return item
                if self._closed:
                    raise SubscriptionClosedError(
                        f"WebSocket closed while waiting for {kind or 'control'} frame "
                        f"({self._close_reason})",
                        close_reason=self._close_reason,
                        last_error=self._last_error,
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {eff_timeout:.2f}s waiting for WS "
                        f"{kind or 'control'} frame"
                    )
                self._cond.wait(remaining)

    def _send_wire(self, payload: Union[bytes, str, Dict[str, Any], List[Any]]) -> None:
        if isinstance(payload, bytes):
            self._ws.send_binary(payload)
            return
        self._ws.send(_serialize_json_payload(payload))

    def send_binary(self, payload: bytes) -> None:
        """Send a WebSocket Binary frame (opcode 0x2)."""
        with self._send_lock:
            self._ws.send_binary(payload)

    def send_ping(self, payload: Union[bytes, str] = b"") -> None:
        """Send a WebSocket Ping control frame (opcode 0x9)."""
        with self._send_lock:
            self._ws.ping(payload)

    def send_pong(self, payload: Union[bytes, str] = b"") -> None:
        """Send a WebSocket Pong control frame (opcode 0xA)."""
        with self._send_lock:
            self._ws.pong(payload)

    def send_close(self, status: int = 1000, reason: bytes = b"") -> None:
        """Send a WebSocket Close control frame (opcode 0x8)."""
        with self._send_lock:
            self._ws.send_close(status=status, reason=reason)

    def _handle_ws_data_frame(self, frame: ABNF) -> bool:
        self._ws.cont_frame.validate(frame)
        self._ws.cont_frame.add(frame)
        if not self._ws.cont_frame.is_fire(frame):
            return True
        msg_opcode, assembled = self._ws.cont_frame.extract(frame)
        data = (
            assembled.data
            if isinstance(assembled.data, bytes)
            else bytes(assembled.data)
        )
        if msg_opcode == ABNF.OPCODE_TEXT:
            try:
                self._handle_text_message(data.decode("utf-8"))
            except UnicodeDecodeError as exc:
                self._mark_closed("utf8_decode_error", error=exc)
                return False
        else:
            self._record_control_frame(ABNF.OPCODE_BINARY, data)
        return True

    def _handle_ws_frame(self, frame: ABNF) -> bool:
        """Process one decoded WS ABNF frame; return False if loop should terminate."""
        opcode = frame.opcode
        if opcode in (ABNF.OPCODE_TEXT, ABNF.OPCODE_BINARY, ABNF.OPCODE_CONT):
            return self._handle_ws_data_frame(frame)

        data = frame.data if isinstance(frame.data, bytes) else bytes(frame.data)
        if opcode == ABNF.OPCODE_PING:
            self._record_control_frame(opcode, data)
            if self._options.auto_pong and len(data) < 126:
                try:
                    self.send_pong(data)
                except (OSError, WebSocketException):
                    pass
            return True
        if opcode == ABNF.OPCODE_PONG:
            self._record_control_frame(opcode, data)
            return True
        if opcode == ABNF.OPCODE_CLOSE:
            code = _parse_close_code(data)
            self._record_control_frame(opcode, data, close_code=code)
            if not self._closing:
                try:
                    self.send_close()
                except (OSError, WebSocketException):
                    pass
            self._mark_closed("ws_close_frame", close_code=code)
            return False
        return True

    def _wait_ws_readable(self, sel: selectors.BaseSelector) -> bool:
        if self._ws.frame_buffer.recv_buffer:
            return True
        events = sel.select()
        if self._stop_event.is_set():
            return False
        return any(key.data == "sock" for key, _ in events)

    def _read_and_dispatch_ws_frame(self) -> bool:
        """Read and dispatch one WS frame; return False if reader loop should stop."""
        try:
            frame = self._ws.recv_frame()
            if not frame:
                self._mark_closed("eof")
                return False
            return self._handle_ws_frame(frame)
        except WebSocketTimeoutException:
            return True
        except WebSocketConnectionClosedException as exc:
            self._mark_closed("eof", error=exc)
        except WebSocketPayloadException as exc:
            self._mark_closed("ws_payload_error", error=exc)
        except WebSocketProtocolException as exc:
            self._mark_closed("ws_protocol_error", error=exc)
        except (WebSocketException, OSError) as exc:
            self._mark_closed("socket_error", error=exc)
        return False

    def _reader_loop(self) -> None:
        sock = self._ws.sock
        if sock is None:
            self._mark_closed("eof")
            return
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(sock, selectors.EVENT_READ, data="sock")
                sel.register(self._wakeup_r, selectors.EVENT_READ, data="wake")
                while not self._stop_event.is_set() and not self._closed:
                    if not self._wait_ws_readable(sel):
                        continue
                    if not self._read_and_dispatch_ws_frame():
                        return
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            self._mark_closed("reader_error", error=exc)
        finally:
            if not self._closed:
                self._mark_closed("eof")
            self._close_socket_nonblocking()

    def _shutdown_transport(self) -> None:
        sock = getattr(self._ws, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _close_socket_nonblocking(self) -> None:
        """Close underlying WS socket immediately without blocking on Close handshake."""
        sock = getattr(self._ws, "sock", None)
        self._ws.sock = None
        self._ws.connected = False
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _close_transport(self) -> None:
        if getattr(self._ws, "connected", False) and not self._closed_by_peer:
            try:
                self.send_close()
            except (OSError, WebSocketException):
                pass
        self._close_socket_nonblocking()
