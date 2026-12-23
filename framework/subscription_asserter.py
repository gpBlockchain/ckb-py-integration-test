"""Domain 5 (SUB) subscription schema validators & HTTP RPC multi-view reconciler.

Implements invariants `INV-SUB-01` .. `INV-SUB-06` from
`docs/test-design/domains/subscription.md`:
- Strict `sub_id` validation (`\\A0x[0-9a-f]{32}\\Z`, exact 34 chars, never raises
  `TypeError`/`ValueError` on non-string inputs).
- Double-JSON notification envelope parsing (`parse_push_payload` / `decode_push_frame`),
  converting any malformed structure into `AssertionError`.
- Exact schema & HTTP RPC cross-reconciliation for all 6 CKB subscription topics:
  `new_tip_header`, `new_tip_block`, `new_transaction`, `proposed_transaction`,
  `rejected_transaction`, and `log`.
- Cross-subscription isolation (`assert_no_cross_subscription_leak`) and WS/TCP
  behavioral parity (`assert_ws_tcp_parity`).
"""

from dataclasses import dataclass
import datetime
import json
import re
from typing import Any, Collection, Dict, Optional, Sequence, Set, Tuple

from framework.tx_pool_asserter import (
    VALID_REJECT_TYPES,
    assert_transaction_view_schema,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
)

ALL_TOPICS: Tuple[str, ...] = (
    "new_tip_header",
    "new_tip_block",
    "new_transaction",
    "proposed_transaction",
    "rejected_transaction",
    "log",
)

PUSH_ENVELOPE_KEYS = frozenset(("jsonrpc", "method", "params"))
PUSH_PARAMS_KEYS = frozenset(("subscription", "result"))
HEADER_VIEW_KEYS = frozenset(
    (
        "version",
        "compact_target",
        "timestamp",
        "number",
        "epoch",
        "parent_hash",
        "transactions_root",
        "proposals_hash",
        "extra_hash",
        "dao",
        "nonce",
        "hash",
    )
)
BLOCK_REQUIRED_KEYS = frozenset(("header", "uncles", "transactions", "proposals"))
BLOCK_OPTIONAL_KEYS = frozenset(("extension",))
UNCLE_VIEW_KEYS = frozenset(("header", "proposals"))
POOL_TX_ENTRY_KEYS = frozenset(("transaction", "cycles", "size", "fee", "timestamp"))
REJECT_REASON_KEYS = frozenset(("type", "description"))
LOG_ENTRY_KEYS = frozenset(("message", "level", "target", "date"))
VALID_LOG_LEVELS = frozenset(("error", "warn", "info", "debug", "trace"))

SUB_ID_LEN = 34
_SUB_ID_RE = re.compile(r"\A0x[0-9a-f]{32}\Z")
_PROPOSAL_SHORT_ID_RE = re.compile(r"\A0x[0-9a-f]{20}\Z")
_LOG_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \+00:00\Z")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_VERIFY_BLOCK_LABEL_RE = re.compile(r"\b(?:block|hash)\s*:")
_VERIFY_BLOCK_LOG_RE = re.compile(r"\bblock:\s*([^,\s]+)\s*,\s*hash:\s*([^,\s]+)")
_DECIMAL_UINT_RE = re.compile(r"\A\d+\Z")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant is forbidden: {token!r}")


def _strict_json_loads(raw_text: str, context: str) -> Any:
    try:
        return json.loads(raw_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise AssertionError(
            f"{context} is not valid JSON string: {raw_text!r} ({exc})"
        ) from exc


def _json_strict_equal(left: Any, right: Any) -> bool:
    """Compare decoded JSON values strictly (e.g. `True` is never equal to `1`)."""
    if isinstance(left, bool) != isinstance(right, bool) or type(left) is not type(
        right
    ):
        return False
    if isinstance(left, dict):
        return set(left.keys()) == set(right.keys()) and all(
            _json_strict_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_strict_equal(item_a, item_b) for item_a, item_b in zip(left, right)
        )
    return bool(left == right)


__all__ = [
    "ALL_TOPICS",
    "SUB_ID_LEN",
    "HEADER_VIEW_KEYS",
    "BLOCK_REQUIRED_KEYS",
    "POOL_TX_ENTRY_KEYS",
    "LOG_ENTRY_KEYS",
    "VALID_LOG_LEVELS",
    "PushEvent",
    "SubscriptionAsserter",
    "assert_subscription_id",
    "assert_sub_id_format",
    "decode_push_frame",
    "parse_push_payload",
    "assert_header_view_schema",
    "assert_block_view_schema",
    "assert_pool_transaction_entry_schema",
    "assert_rejected_transaction_schema",
    "assert_log_entry_schema",
    "assert_header_block_pair",
    "assert_topic_matches_http",
    "assert_no_cross_subscription_leak",
    "assert_ws_tcp_parity",
]


@dataclass(frozen=True)
class PushEvent:
    """Validated and decoded subscription push notification."""

    sub_id: str
    raw_result_str: str
    payload: Any
    raw_frame: Dict[str, Any]


def assert_subscription_id(sub_id: Any) -> str:
    """Assert `sub_id` is a 34-char lowercase hex string matching `\\A0x[0-9a-f]{32}\\Z`."""
    assert isinstance(
        sub_id, str
    ), f"subscription_id must be str, got {type(sub_id).__name__}: {sub_id!r}"
    assert (
        len(sub_id) == SUB_ID_LEN
    ), f"subscription_id must have length {SUB_ID_LEN}, got {len(sub_id)}: {sub_id!r}"
    assert _SUB_ID_RE.fullmatch(
        sub_id
    ), f"subscription_id does not match \\A0x[0-9a-f]{{32}}\\Z: {sub_id!r}"
    return sub_id


assert_sub_id_format = assert_subscription_id


def decode_push_frame(
    push_msg: Any, expected_sub_id: Optional[str] = None
) -> PushEvent:
    """Validate outer JSON-RPC notification & double-JSON `params.result` (`INV-SUB-02`)."""
    assert isinstance(
        push_msg, dict
    ), f"push frame must be dict, got {type(push_msg).__name__}: {push_msg!r}"
    assert (
        set(push_msg.keys()) == PUSH_ENVELOPE_KEYS
    ), f"push frame keys mismatch (must have no 'id'): {sorted(push_msg.keys())}"
    assert (
        push_msg["jsonrpc"] == "2.0"
    ), f"push frame jsonrpc must be '2.0', got {push_msg['jsonrpc']!r}"
    assert (
        push_msg["method"] == "subscribe"
    ), f"push frame method must be 'subscribe', got {push_msg['method']!r}"

    params = push_msg["params"]
    assert isinstance(
        params, dict
    ), f"push frame params must be dict, got {type(params).__name__}: {params!r}"
    assert (
        set(params.keys()) == PUSH_PARAMS_KEYS
    ), f"push frame params keys mismatch: {sorted(params.keys())}"

    sub_id = assert_subscription_id(params["subscription"])
    if expected_sub_id is not None:
        assert (
            sub_id == expected_sub_id
        ), f"subscription mismatch: got {sub_id!r}, expected {expected_sub_id!r}"

    raw_result = params["result"]
    assert isinstance(raw_result, str), (
        f"push params.result must be double-encoded JSON str, "
        f"got {type(raw_result).__name__}: {raw_result!r}"
    )
    decoded_payload = _strict_json_loads(raw_result, "push params.result")

    return PushEvent(
        sub_id=sub_id,
        raw_result_str=raw_result,
        payload=decoded_payload,
        raw_frame=push_msg,
    )


def parse_push_payload(push_msg: Any, expected_sub_id: Optional[str] = None) -> Any:
    """Validate push notification envelope and return decoded inner JSON payload."""
    return decode_push_frame(push_msg, expected_sub_id=expected_sub_id).payload


def _assert_proposal_short_id(value: Any, field_name: str) -> str:
    assert isinstance(value, str) and _PROPOSAL_SHORT_ID_RE.fullmatch(
        value
    ), f"{field_name}: invalid lowercase ProposalShortId: {value!r}"
    return value


def assert_header_view_schema(header: Any) -> Dict[str, Any]:
    """Validate CKB 12-key `HeaderView` schema and strict wire hex encoding."""
    assert isinstance(
        header, dict
    ), f"HeaderView must be dict, got {type(header).__name__}: {header!r}"
    assert (
        set(header.keys()) == HEADER_VIEW_KEYS
    ), f"HeaderView keys mismatch: {sorted(header.keys())}"
    assert_wire_hex_uint(header["version"], "header.version", max_bits=32)
    assert_wire_hex_uint(header["compact_target"], "header.compact_target", max_bits=32)
    assert_wire_hex_uint(header["timestamp"], "header.timestamp", max_bits=64)
    assert_wire_hex_uint(header["number"], "header.number", max_bits=64)
    assert_wire_hex_uint(header["epoch"], "header.epoch", max_bits=64)
    assert_wire_hex_uint(header["nonce"], "header.nonce", max_bits=128)
    for h256_field in (
        "parent_hash",
        "transactions_root",
        "proposals_hash",
        "extra_hash",
        "dao",
        "hash",
    ):
        assert_wire_h256(header[h256_field], f"header.{h256_field}")
    return header


def assert_block_view_schema(block: Any) -> Dict[str, Any]:
    """Validate CKB `BlockView` schema (4 required keys + conditional `extension`)."""
    assert isinstance(
        block, dict
    ), f"BlockView must be dict, got {type(block).__name__}: {block!r}"
    keys = set(block.keys())
    assert BLOCK_REQUIRED_KEYS.issubset(
        keys
    ), f"BlockView missing required keys: {sorted(BLOCK_REQUIRED_KEYS - keys)}"
    extra_keys = keys - BLOCK_REQUIRED_KEYS - BLOCK_OPTIONAL_KEYS
    assert not extra_keys, f"BlockView has unexpected keys: {sorted(extra_keys)}"

    assert_header_view_schema(block["header"])
    assert isinstance(
        block["uncles"], list
    ), f"block.uncles must be list: {block['uncles']!r}"
    for idx, uncle in enumerate(block["uncles"]):
        assert (
            isinstance(uncle, dict) and set(uncle.keys()) == UNCLE_VIEW_KEYS
        ), f"block.uncles[{idx}] schema mismatch: {uncle!r}"
        assert_header_view_schema(uncle["header"])
        assert isinstance(
            uncle["proposals"], list
        ), f"uncle[{idx}].proposals must be list"
        for prop_idx, prop_id in enumerate(uncle["proposals"]):
            _assert_proposal_short_id(prop_id, f"uncle[{idx}].proposals[{prop_idx}]")

    assert isinstance(
        block["transactions"], list
    ), f"block.transactions must be list: {block['transactions']!r}"
    for tx_obj in block["transactions"]:
        assert_transaction_view_schema(tx_obj)

    assert isinstance(
        block["proposals"], list
    ), f"block.proposals must be list: {block['proposals']!r}"
    for prop_idx, prop_id in enumerate(block["proposals"]):
        _assert_proposal_short_id(prop_id, f"block.proposals[{prop_idx}]")

    if "extension" in block:
        assert (
            block["extension"] is not None
        ), "block.extension must be omitted when None (skip_serializing_if)"
        assert_wire_hex_bytes(block["extension"], "block.extension")
    return block


def assert_pool_transaction_entry_schema(entry: Any) -> Dict[str, Any]:
    """Validate 5-key `PoolTransactionEntry` schema for pool transaction topics."""
    assert isinstance(
        entry, dict
    ), f"PoolTransactionEntry must be dict, got {type(entry).__name__}: {entry!r}"
    assert (
        set(entry.keys()) == POOL_TX_ENTRY_KEYS
    ), f"PoolTransactionEntry keys mismatch: {sorted(entry.keys())}"
    assert_transaction_view_schema(entry["transaction"])
    for uint_field in ("cycles", "size", "fee", "timestamp"):
        assert_wire_hex_uint(
            entry[uint_field], f"pool_tx_entry.{uint_field}", max_bits=64
        )
    return entry


def assert_rejected_transaction_schema(
    payload: Any, expected_type: Optional[str] = None
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Validate `[PoolTransactionEntry, PoolTransactionReject]` 2-tuple schema."""
    assert (
        isinstance(payload, list) and len(payload) == 2
    ), f"rejected_transaction payload must be 2-element list, got: {payload!r}"
    entry = assert_pool_transaction_entry_schema(payload[0])
    reject = payload[1]
    assert isinstance(
        reject, dict
    ), f"PoolTransactionReject must be dict, got {type(reject).__name__}: {reject!r}"
    assert (
        set(reject.keys()) == REJECT_REASON_KEYS
    ), f"PoolTransactionReject keys mismatch: {sorted(reject.keys())}"
    rej_type = reject["type"]
    assert (
        isinstance(rej_type, str) and rej_type in VALID_REJECT_TYPES
    ), f"Invalid PoolTransactionReject.type: {rej_type!r}"
    assert isinstance(
        reject["description"], str
    ), f"PoolTransactionReject.description must be str: {reject['description']!r}"
    if expected_type is not None:
        assert (
            rej_type == expected_type
        ), f"Expected reject.type={expected_type!r}, got {rej_type!r}"
    return entry, reject


def assert_log_entry_schema(entry: Any) -> Dict[str, Any]:
    """Validate 4-key `LogEntry` schema, UTC ms date, valid level, and zero ANSI codes."""
    assert isinstance(
        entry, dict
    ), f"LogEntry must be dict, got {type(entry).__name__}: {entry!r}"
    assert (
        set(entry.keys()) == LOG_ENTRY_KEYS
    ), f"LogEntry keys mismatch: {sorted(entry.keys())}"
    level = entry["level"]
    assert (
        isinstance(level, str) and level in VALID_LOG_LEVELS
    ), f"Invalid LogEntry.level: {level!r}"
    date_str = entry["date"]
    assert isinstance(date_str, str) and _LOG_DATE_RE.fullmatch(
        date_str
    ), f"Invalid LogEntry.date (expected UTC ms timestamp): {date_str!r}"
    try:
        datetime.datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S.%f +00:00")
    except ValueError as exc:
        raise AssertionError(
            f"Invalid calendar timestamp in LogEntry.date: {date_str!r}"
        ) from exc
    target = entry["target"]
    assert isinstance(target, str) and bool(
        target.strip()
    ), f"LogEntry.target must be non-empty str: {target!r}"
    message = entry["message"]
    assert isinstance(
        message, str
    ), f"LogEntry.message must be str, got {type(message).__name__}: {message!r}"
    assert "\x1b[" not in message and not _ANSI_ESCAPE_RE.search(
        message
    ), f"LogEntry.message must not contain ANSI escape codes: {message!r}"
    return entry


def assert_header_block_pair(header_payload: Any, block_payload: Any) -> None:
    """Assert `new_tip_header` and `new_tip_block` payloads match 1:1 (`INV-SUB-02`)."""
    header = assert_header_view_schema(header_payload)
    block = assert_block_view_schema(block_payload)
    assert (
        header == block["header"]
    ), f"Header/Block mismatch: header={header['hash']} vs block={block['header']['hash']}"


def _rpc_call(http_rpc: Any, method: str, params: Sequence[Any]) -> Any:
    if hasattr(http_rpc, "call_full"):
        resp = http_rpc.call_full(method, list(params))
        assert isinstance(resp, dict), f"HTTP RPC {method} returned non-dict: {resp!r}"
        assert (
            "error" not in resp and "result" in resp
        ), f"HTTP RPC {method}({params!r}) failed: {resp!r}"
        return resp["result"]
    if hasattr(http_rpc, method):
        return getattr(http_rpc, method)(*params)
    raise AssertionError(f"http_rpc object does not support {method!r} or 'call_full'")


def _unwrap_payload(payload_or_push: Any, expected_sub_id: Optional[str]) -> Any:
    if isinstance(payload_or_push, PushEvent):
        if expected_sub_id is not None:
            assert (
                payload_or_push.sub_id == expected_sub_id
            ), f"sub_id mismatch: {payload_or_push.sub_id!r} != {expected_sub_id!r}"
        return payload_or_push.payload
    if expected_sub_id is not None or (
        isinstance(payload_or_push, dict)
        and set(payload_or_push.keys()) == PUSH_ENVELOPE_KEYS
        and payload_or_push.get("method") == "subscribe"
    ):
        return parse_push_payload(payload_or_push, expected_sub_id=expected_sub_id)
    return payload_or_push


def _reconcile_header_http(payload: Any, http_rpc: Any) -> Dict[str, Any]:
    header = assert_header_view_schema(payload)
    http_by_hash = _rpc_call(http_rpc, "get_header", [header["hash"]])
    assert (
        http_by_hash == header
    ), f"new_tip_header differs from get_header({header['hash']}): {header!r} != {http_by_hash!r}"
    http_by_num = _rpc_call(http_rpc, "get_header_by_number", [header["number"]])
    assert http_by_num == header, (
        f"new_tip_header differs from get_header_by_number({header['number']}): "
        f"{header!r} != {http_by_num!r}"
    )
    return header


def _reconcile_block_http(payload: Any, http_rpc: Any) -> Dict[str, Any]:
    block = assert_block_view_schema(payload)
    block_hash = block["header"]["hash"]
    http_block = _rpc_call(http_rpc, "get_block", [block_hash, "0x2", False])
    assert (
        http_block == block
    ), f"new_tip_block differs from get_block({block_hash}, '0x2', False)"
    return block


def _reconcile_pool_tx_http(payload: Any, http_rpc: Any, bucket: str) -> Dict[str, Any]:
    entry = assert_pool_transaction_entry_schema(payload)
    tx_hash = entry["transaction"]["hash"]
    raw_pool = _rpc_call(http_rpc, "get_raw_tx_pool", [True])
    assert (
        isinstance(raw_pool, dict) and bucket in raw_pool
    ), f"get_raw_tx_pool(True) missing {bucket!r}: {raw_pool!r}"
    bucket_map = raw_pool[bucket]
    assert (
        isinstance(bucket_map, dict) and tx_hash in bucket_map
    ), f"tx {tx_hash} not found in get_raw_tx_pool(True)[{bucket!r}]"
    pool_entry = bucket_map[tx_hash]
    assert isinstance(
        pool_entry, dict
    ), f"get_raw_tx_pool(True)[{bucket!r}][{tx_hash}] must be dict, got {pool_entry!r}"
    for field_name in ("cycles", "size", "fee", "timestamp"):
        assert field_name in pool_entry, (
            f"get_raw_tx_pool(True)[{bucket!r}][{tx_hash}] missing {field_name!r}: "
            f"{pool_entry!r}"
        )
        assert entry[field_name] == pool_entry[field_name], (
            f"{bucket} tx {tx_hash} field {field_name!r} mismatch: "
            f"push={entry[field_name]!r} vs raw_pool={pool_entry[field_name]!r}"
        )

    tx_resp = _rpc_call(http_rpc, "get_transaction", [tx_hash, "0x2", False])
    assert isinstance(tx_resp, dict), f"get_transaction returned non-dict: {tx_resp!r}"
    for req_key in ("transaction", "cycles", "fee", "time_added_to_pool", "tx_status"):
        assert (
            req_key in tx_resp
        ), f"get_transaction({tx_hash}) missing key {req_key!r}: {tx_resp!r}"
    assert (
        tx_resp["transaction"] == entry["transaction"]
    ), f"{bucket} tx {tx_hash} transaction view differs from get_transaction"
    assert (
        tx_resp["cycles"] == entry["cycles"]
    ), f"{bucket} tx {tx_hash} cycles differs from get_transaction"
    assert (
        tx_resp["fee"] == entry["fee"]
    ), f"{bucket} tx {tx_hash} fee differs from get_transaction"
    assert (
        tx_resp["time_added_to_pool"] == entry["timestamp"]
    ), f"{bucket} tx {tx_hash} timestamp differs from get_transaction.time_added_to_pool"
    tx_status = tx_resp["tx_status"]
    assert (
        isinstance(tx_status, dict) and "status" in tx_status
    ), f"get_transaction({tx_hash}).tx_status malformed: {tx_status!r}"
    expected_status = "pending" if bucket == "pending" else "proposed"
    assert (
        tx_status["status"] == expected_status
    ), f"Expected tx_status={expected_status!r}, got {tx_status!r}"

    detail = _rpc_call(http_rpc, "get_pool_tx_detail_info", [tx_hash])
    assert isinstance(
        detail, dict
    ), f"get_pool_tx_detail_info returned non-dict: {detail!r}"
    assert (
        "timestamp" in detail and detail["timestamp"] == entry["timestamp"]
    ), f"{bucket} tx {tx_hash} timestamp differs from get_pool_tx_detail_info"
    valid_detail_statuses = ("pending", "gap") if bucket == "pending" else ("proposed",)
    assert (
        "entry_status" in detail and detail["entry_status"] in valid_detail_statuses
    ), (
        f"Expected detail entry_status in {valid_detail_statuses!r}, "
        f"got {detail.get('entry_status')!r}"
    )
    return entry


def _reconcile_rejected_tx_http(
    payload: Any, http_rpc: Any
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    entry, reject = assert_rejected_transaction_schema(payload)
    tx_hash = entry["transaction"]["hash"]
    tx_resp = _rpc_call(http_rpc, "get_transaction", [tx_hash, "0x2", False])
    assert isinstance(tx_resp, dict), f"get_transaction returned non-dict: {tx_resp!r}"
    tx_status = tx_resp.get("tx_status")
    assert (
        isinstance(tx_status, dict) and tx_status.get("status") == "rejected"
    ), f"Expected rejected tx_status for {tx_hash}, got {tx_status!r}"
    reason_raw = tx_status.get("reason")
    assert isinstance(reason_raw, str), f"Expected JSON reason str, got {reason_raw!r}"
    http_reason = _strict_json_loads(reason_raw, "tx_status.reason")
    assert isinstance(http_reason, dict) and _json_strict_equal(
        reject, http_reason
    ), f"rejected_transaction reason mismatch: push={reject!r} vs http={http_reason!r}"
    return entry, reject


def _reconcile_log_http(payload: Any, http_rpc: Any) -> Dict[str, Any]:
    log_entry = assert_log_entry_schema(payload)
    if http_rpc is not None and log_entry["target"] == "ckb_chain::verify":
        message = log_entry["message"]
        if _VERIFY_BLOCK_LABEL_RE.search(message) is not None:
            match = _VERIFY_BLOCK_LOG_RE.search(message)
            assert (
                match is not None
            ), f"Malformed verify block/hash log entry: {message!r}"
            num_token, hash_token = match.group(1), match.group(2)
            assert _DECIMAL_UINT_RE.fullmatch(
                num_token
            ), f"Invalid block number token in verify log: {num_token!r}"
            logged_num = int(num_token)
            logged_hash = assert_wire_h256(hash_token, "log.verify_block_hash")
            http_header = _rpc_call(http_rpc, "get_header", [logged_hash])
            assert isinstance(
                http_header, dict
            ), f"Logged block hash {logged_hash} not found via get_header"
            assert (
                "hash" in http_header and "number" in http_header
            ), f"get_header({logged_hash}) missing hash/number: {http_header!r}"
            http_hash = assert_wire_h256(http_header["hash"], "get_header.hash")
            assert (
                http_hash == logged_hash
            ), f"Logged block hash {logged_hash} != get_header hash {http_hash}"
            http_num = assert_wire_hex_uint(
                http_header["number"], "get_header.number", max_bits=64
            )
            assert (
                http_num == logged_num
            ), f"Logged block number {logged_num} != get_header number {http_header['number']}"
    return log_entry


def assert_topic_matches_http(
    topic: str,
    payload_or_push: Any,
    http_rpc: Any,
    expected_sub_id: Optional[str] = None,
) -> Any:
    """Validate topic schema & reconcile against HTTP RPC (`INV-SUB-01` / `INV-SUB-05`)."""
    payload = _unwrap_payload(payload_or_push, expected_sub_id)
    if topic == "new_tip_header":
        return _reconcile_header_http(payload, http_rpc)
    if topic == "new_tip_block":
        return _reconcile_block_http(payload, http_rpc)
    if topic == "new_transaction":
        return _reconcile_pool_tx_http(payload, http_rpc, bucket="pending")
    if topic == "proposed_transaction":
        return _reconcile_pool_tx_http(payload, http_rpc, bucket="proposed")
    if topic == "rejected_transaction":
        return _reconcile_rejected_tx_http(payload, http_rpc)
    if topic == "log":
        return _reconcile_log_http(payload, http_rpc)
    raise AssertionError(f"Unknown subscription topic: {topic!r}")


def _assert_topic_schema_only(topic: str, payload: Any) -> None:
    if topic == "new_tip_header":
        assert_header_view_schema(payload)
    elif topic == "new_tip_block":
        assert_block_view_schema(payload)
    elif topic in ("new_transaction", "proposed_transaction"):
        assert_pool_transaction_entry_schema(payload)
    elif topic == "rejected_transaction":
        assert_rejected_transaction_schema(payload)
    elif topic == "log":
        assert_log_entry_schema(payload)
    else:
        raise AssertionError(f"Unknown subscription topic: {topic!r}")


def _validate_sub_id_collection(values: Any, field_name: str) -> Set[str]:
    assert isinstance(values, Collection) and not isinstance(
        values, (str, bytes, bytearray, dict)
    ), f"{field_name} must be a sequence/set of subscription_ids, got {type(values).__name__}"
    validated: Set[str] = set()
    for item in values:
        validated.add(assert_subscription_id(item))
    return validated


def assert_no_cross_subscription_leak(
    pushes: Sequence[Any],
    allowed_sub_ids: Collection[str],
    forbidden_sub_ids: Optional[Collection[str]] = None,
) -> None:
    """Assert every push belongs to `allowed_sub_ids` and none to `forbidden_sub_ids`."""
    assert isinstance(
        pushes, (list, tuple)
    ), f"pushes must be list or tuple, got {type(pushes).__name__}: {pushes!r}"
    allowed = _validate_sub_id_collection(allowed_sub_ids, "allowed_sub_ids")
    forbidden = (
        set()
        if forbidden_sub_ids is None
        else _validate_sub_id_collection(forbidden_sub_ids, "forbidden_sub_ids")
    )
    for idx, push_msg in enumerate(pushes):
        event = (
            push_msg if isinstance(push_msg, PushEvent) else decode_push_frame(push_msg)
        )
        assert (
            event.sub_id not in forbidden
        ), f"Push[{idx}] leaked forbidden subscription_id {event.sub_id!r}"
        assert event.sub_id in allowed, (
            f"Push[{idx}] carried unexpected subscription_id {event.sub_id!r} "
            f"(allowed={sorted(allowed)})"
        )


def assert_ws_tcp_parity(
    ws_pushes: Sequence[Any],
    tcp_pushes: Sequence[Any],
    topic: Optional[str] = None,
) -> None:
    """Assert WS and TCP push streams carry identical decoded payloads (`INV-SUB-04`)."""
    assert isinstance(
        ws_pushes, (list, tuple)
    ), f"ws_pushes must be list or tuple, got {type(ws_pushes).__name__}: {ws_pushes!r}"
    assert isinstance(
        tcp_pushes, (list, tuple)
    ), f"tcp_pushes must be list or tuple, got {type(tcp_pushes).__name__}: {tcp_pushes!r}"
    assert len(ws_pushes) == len(
        tcp_pushes
    ), f"WS/TCP push count mismatch: ws={len(ws_pushes)} vs tcp={len(tcp_pushes)}"
    for idx, (ws_raw, tcp_raw) in enumerate(zip(ws_pushes, tcp_pushes)):
        ws_ev = ws_raw if isinstance(ws_raw, PushEvent) else decode_push_frame(ws_raw)
        tcp_ev = (
            tcp_raw if isinstance(tcp_raw, PushEvent) else decode_push_frame(tcp_raw)
        )
        if topic is not None:
            _assert_topic_schema_only(topic, ws_ev.payload)
            _assert_topic_schema_only(topic, tcp_ev.payload)
        assert _json_strict_equal(ws_ev.payload, tcp_ev.payload), (
            f"WS/TCP decoded payload mismatch at index {idx} (topic={topic!r}): "
            f"ws={ws_ev.payload!r} != tcp={tcp_ev.payload!r}"
        )


class SubscriptionAsserter:
    """Domain 5 multi-view reconciler bound to a node's HTTP RPC client."""

    def __init__(self, http_rpc: Any) -> None:
        self.rpc = http_rpc

    def reconcile_header(
        self, push_or_payload: Any, expected_sub_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Validate `new_tip_header` schema and exact parity with HTTP RPC."""
        return assert_topic_matches_http(
            "new_tip_header", push_or_payload, self.rpc, expected_sub_id=expected_sub_id
        )

    def reconcile_block(
        self, push_or_payload: Any, expected_sub_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Validate `new_tip_block` schema and exact parity with HTTP `get_block`."""
        return assert_topic_matches_http(
            "new_tip_block", push_or_payload, self.rpc, expected_sub_id=expected_sub_id
        )

    def reconcile_pool_tx(
        self,
        push_or_payload: Any,
        topic: str = "new_transaction",
        expected_sub_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate `new_transaction` or `proposed_transaction` against HTTP pool RPCs."""
        assert topic in (
            "new_transaction",
            "proposed_transaction",
        ), f"Invalid pool tx topic: {topic!r}"
        return assert_topic_matches_http(
            topic, push_or_payload, self.rpc, expected_sub_id=expected_sub_id
        )

    def reconcile_rejected_tx(
        self,
        push_or_payload: Any,
        expected_type: Optional[str] = None,
        expected_sub_id: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Validate `rejected_transaction` 2-tuple against HTTP `get_transaction`."""
        entry, reject = assert_topic_matches_http(
            "rejected_transaction",
            push_or_payload,
            self.rpc,
            expected_sub_id=expected_sub_id,
        )
        if expected_type is not None:
            assert (
                reject["type"] == expected_type
            ), f"Expected reject.type={expected_type!r}, got {reject['type']!r}"
        return entry, reject

    def assert_log_entry(
        self, push_or_payload: Any, expected_sub_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Validate `log` entry schema, UTC ms date, no ANSI, and block-log consistency."""
        return assert_topic_matches_http(
            "log", push_or_payload, self.rpc, expected_sub_id=expected_sub_id
        )

    def assert_topic_matches_http(
        self,
        topic: str,
        push_or_payload: Any,
        expected_sub_id: Optional[str] = None,
    ) -> Any:
        """Dispatch schema & HTTP reconciliation for any of the 6 subscription topics."""
        return assert_topic_matches_http(
            topic, push_or_payload, self.rpc, expected_sub_id=expected_sub_id
        )
