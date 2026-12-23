# pylint: disable=too-many-lines
"""Domain 2 (POOL) multi-view reconciler & independent math oracles.

Implements cross-RPC black-box reconciliation for `INV-POOL-01` .. `INV-POOL-09`
and `INV-CHAIN-01` .. `INV-CHAIN-02` with zero circular self-verification.
"""

from dataclasses import dataclass, field
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from framework.helper.tx_pool_builder import (
    calc_tx_hash,
    pack_transaction,
    proposal_short_id,
    serialized_size_in_block,
    unpack_transaction,
    wait_until,
)

TX_SIZE_LIMIT = 512_000
MAX_BLOCK_BYTES = 597_000
MAX_BLOCK_CYCLES = 3_500_000_000
U32_MAX = (1 << 32) - 1
U64_MAX = (1 << 64) - 1
_NULL_H256 = "0x" + "0" * 64

GET_TRANSACTION_TOP_KEYS = frozenset(
    (
        "transaction",
        "cycles",
        "time_added_to_pool",
        "tx_status",
        "fee",
        "min_replace_fee",
    )
)
TX_STATUS_KEYS = frozenset(
    ("status", "block_number", "block_hash", "tx_index", "reason")
)
VALID_TX_STATUSES = frozenset(
    ("pending", "proposed", "committed", "unknown", "rejected")
)
VALID_REJECT_TYPES = frozenset(
    (
        "LowFeeRate",
        "ExceededMaximumAncestorsCount",
        "ExceededTransactionSizeLimit",
        "Full",
        "Duplicated",
        "Malformed",
        "DeclaredWrongCycles",
        "Resolve",
        "Verification",
        "Expiry",
        "RBFRejected",
        "Invalidated",
    )
)
TX_POOL_INFO_KEYS = frozenset(
    (
        "tip_hash",
        "tip_number",
        "pending",
        "proposed",
        "orphan",
        "total_tx_size",
        "total_tx_cycles",
        "min_fee_rate",
        "min_rbf_rate",
        "last_txs_updated_at",
        "tx_size_limit",
        "max_tx_pool_size",
        "verify_queue_size",
    )
)
RAW_TX_POOL_IDS_KEYS = frozenset(("pending", "proposed"))
RAW_TX_POOL_VERBOSE_KEYS = frozenset(("pending", "proposed", "conflicted"))
TX_POOL_ENTRY_KEYS = frozenset(
    (
        "cycles",
        "size",
        "fee",
        "ancestors_size",
        "ancestors_cycles",
        "ancestors_count",
        "timestamp",
    )
)
POOL_TX_DETAIL_KEYS = frozenset(
    (
        "timestamp",
        "entry_status",
        "rank_in_pending",
        "pending_count",
        "proposed_count",
        "descendants_count",
        "ancestors_count",
        "score_sortkey",
    )
)
SCORE_SORTKEY_KEYS = frozenset(("fee", "weight", "ancestors_fee", "ancestors_weight"))
VALID_DETAIL_STATUSES = frozenset(("pending", "gap", "proposed", "unknown"))
_TX_BODY_KEYS = frozenset(
    (
        "version",
        "cell_deps",
        "header_deps",
        "inputs",
        "outputs",
        "outputs_data",
        "witnesses",
    )
)
TRANSACTION_VIEW_KEYS = _TX_BODY_KEYS | {"hash"}

_WIRE_HEX_UINT_RE = re.compile(r"\A0x(?:0|[1-9a-f][0-9a-f]*)\Z")
_WIRE_HEX_BYTES_RE = re.compile(r"\A0x(?:[0-9a-f]{2})*\Z")
_WIRE_H256_RE = re.compile(r"\A0x[0-9a-f]{64}\Z")

__all__ = [
    "TX_SIZE_LIMIT",
    "MAX_BLOCK_BYTES",
    "MAX_BLOCK_CYCLES",
    "VALID_REJECT_TYPES",
    "TRANSACTION_VIEW_KEYS",
    "PoolSnapshot",
    "TxOracleSpec",
    "ExpectedTxState",
    "ReconcileOptions",
    "TxPoolAsserter",
    "calc_tx_weight",
    "calc_min_fee",
    "calc_min_replace_fee",
    "calc_fee_rate_stats",
    "compare_sort_keys",
    "assert_wire_hex_uint",
    "assert_wire_hex_bytes",
    "assert_wire_h256",
    "assert_transaction_view_schema",
    "assert_tx_schema",
    "assert_tx_pool_info_schema",
    "assert_raw_tx_pool_schema",
    "assert_pool_tx_detail_schema",
    "assert_tx_verbosity_triplet",
    "assert_pool_snapshot_consistent",
    "assert_tx_views_reconciled",
    "assert_block_template_consistent",
    "assert_preflight_matches_pool",
    "assert_fee_rate_statistics_consistent",
    "wait_until",
]


@dataclass(frozen=True)
class PoolSnapshot:
    """Point-in-time multi-RPC snapshot captured at a quiescent state."""

    tip_header: Dict[str, Any]
    pool_info: Dict[str, Any]
    raw_ids: Dict[str, Any]
    raw_verbose: Dict[str, Any]
    details: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    tx_views: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class TxOracleSpec:
    """Expected independent ground truth for a single transaction."""

    tx_hash: str
    size_in_block: int
    fee: int
    expected_cycles: Optional[int] = None
    expected_bucket: Optional[str] = None
    descendant_hashes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ExpectedTxState:  # pylint: disable=too-many-instance-attributes
    """Expected state & optional ground-truth fields for multi-view reconciliation."""

    status: str
    fee: Optional[int] = None
    size_in_block: Optional[int] = None
    cycles: Optional[int] = None
    descendant_hashes: Tuple[str, ...] = ()
    reject_type: Optional[str] = None
    is_cellbase: bool = False
    is_genesis: bool = False
    check_live_cells: bool = True
    max_live_cell_checks: Optional[int] = None


@dataclass(frozen=True)
class ReconcileOptions:
    """Controls optional cross-RPC checks without exceeding max-args=5."""

    check_tip_sync: bool = True
    check_sort_order: bool = True
    check_rbf_formulas: bool = True
    allow_reorg_oversize: bool = False


def calc_tx_weight(tx_size: int, cycles: int) -> int:
    """Independent CKB weight formula matching `get_transaction_weight`."""
    return max(tx_size, (cycles * MAX_BLOCK_BYTES) // MAX_BLOCK_CYCLES)


def calc_min_fee(tx_size: int, fee_rate: int) -> int:
    """Independent `floor(fee_rate * size / 1000)` matching `FeeRate::fee`."""
    return (fee_rate * tx_size) // 1000


def calc_min_replace_fee(
    self_fee: int, descendants_fee: int, tx_size: int, min_rbf_rate: int
) -> int:
    """Independent `INV-POOL-03` `min_replace_fee` formula (per-Shannon exact)."""
    return self_fee + descendants_fee + calc_min_fee(tx_size, min_rbf_rate)


def calc_fee_rate_stats(
    samples: Sequence[Tuple[int, int, int]],
) -> Optional[Dict[str, int]]:
    """Compute exact `(mean, median)` from `(fee, size, cycles)` tuples (`INV-POOL-09`)."""
    if not samples:
        return None
    rates = sorted((fee * 1000) // calc_tx_weight(sz, cyc) for fee, sz, cyc in samples)
    mid = len(rates) // 2
    median = rates[mid] if len(rates) % 2 == 1 else (rates[mid - 1] + rates[mid]) // 2
    return {"mean": sum(rates) // len(rates), "median": median}


def assert_wire_hex_uint(value: Any, field_name: str, max_bits: int = 64) -> int:
    """Validate strict CKB `Uint32`/`Uint64` wire encoding (no underscores/overflow)."""
    assert isinstance(value, str) and _WIRE_HEX_UINT_RE.fullmatch(
        value
    ), f"{field_name}: invalid strict hex uint: {value!r}"
    parsed = int(value, 16)
    max_val = (1 << max_bits) - 1
    assert parsed <= max_val, f"{field_name}: {value!r} exceeds u{max_bits}::MAX"
    return parsed


def assert_wire_hex_bytes(value: Any, field_name: str) -> bytes:
    """Validate strict CKB `JsonBytes` wire encoding (`\\A0x([0-9a-f]{2})*\\Z`)."""
    assert isinstance(value, str) and _WIRE_HEX_BYTES_RE.fullmatch(
        value
    ), f"{field_name}: invalid lowercase even-length hex bytes: {value!r}"
    return bytes.fromhex(value[2:])


def assert_wire_h256(value: Any, field_name: str) -> str:
    """Validate strict CKB `H256` wire encoding (`\\A0x[0-9a-f]{64}\\Z`)."""
    assert isinstance(value, str) and _WIRE_H256_RE.fullmatch(
        value
    ), f"{field_name}: invalid lowercase H256: {value!r}"
    return value


def _effective_fee_and_weight(score_key: Any) -> Tuple[int, int]:
    assert isinstance(score_key, dict) and SCORE_SORTKEY_KEYS.issubset(
        score_key.keys()
    ), f"Invalid score_sortkey: {score_key!r}"
    fee = assert_wire_hex_uint(score_key["fee"], "score_sortkey.fee")
    weight = assert_wire_hex_uint(score_key["weight"], "score_sortkey.weight")
    anc_fee = assert_wire_hex_uint(
        score_key["ancestors_fee"], "score_sortkey.ancestors_fee"
    )
    anc_weight = assert_wire_hex_uint(
        score_key["ancestors_weight"], "score_sortkey.ancestors_weight"
    )
    return (
        (fee, weight) if fee * anc_weight < anc_fee * weight else (anc_fee, anc_weight)
    )


def compare_sort_keys(key_a: Dict[str, Any], key_b: Dict[str, Any]) -> int:
    """Compare two `AncestorsScoreSortKey` dicts (>0 if a > b, <0 if a < b, 0 if equal)."""
    fee_a, weight_a = _effective_fee_and_weight(key_a)
    fee_b, weight_b = _effective_fee_and_weight(key_b)
    if fee_a * weight_b != fee_b * weight_a:
        return 1 if fee_a * weight_b > fee_b * weight_a else -1
    anc_a = assert_wire_hex_uint(key_a["ancestors_weight"], "ancestors_weight")
    anc_b = assert_wire_hex_uint(key_b["ancestors_weight"], "ancestors_weight")
    return 0 if anc_a == anc_b else (1 if anc_a > anc_b else -1)


def _assert_reject_reason_json(
    reason: Any, expected_type: Optional[str] = None
) -> Dict[str, Any]:
    assert isinstance(reason, str), f"rejected reason must be JSON str: {reason!r}"
    try:
        parsed = json.loads(reason)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"rejected reason is not valid JSON: {reason!r}") from exc
    assert isinstance(parsed, dict), f"rejected reason must decode to dict: {parsed!r}"
    rej_type = parsed.get("type")
    assert (
        isinstance(rej_type, str) and rej_type in VALID_REJECT_TYPES
    ), f"unknown PoolTransactionReject type: {parsed!r}"
    assert isinstance(
        parsed.get("description"), str
    ), f"missing description: {parsed!r}"
    if expected_type is not None:
        assert rej_type == expected_type, f"expected {expected_type!r}, got {parsed!r}"
    return parsed


def assert_transaction_view_schema(
    tx_obj: Any, expected_hash: Optional[str] = None
) -> Dict[str, Any]:
    """Validate CKB `TransactionView` exact 8 keys and core field types."""
    assert isinstance(tx_obj, dict), f"TransactionView must be dict: {tx_obj!r}"
    assert (
        set(tx_obj.keys()) == TRANSACTION_VIEW_KEYS
    ), f"TransactionView keys mismatch: {sorted(tx_obj.keys())}"
    assert_wire_h256(tx_obj["hash"], "transaction.hash")
    if expected_hash is not None:
        assert (
            tx_obj["hash"] == expected_hash.lower()
        ), f"TransactionView hash mismatch: {tx_obj['hash']} != {expected_hash.lower()}"
    assert_wire_hex_uint(tx_obj["version"], "transaction.version", max_bits=32)
    for list_key in (
        "cell_deps",
        "header_deps",
        "inputs",
        "outputs",
        "outputs_data",
        "witnesses",
    ):
        assert isinstance(
            tx_obj[list_key], list
        ), f"transaction.{list_key} must be list: {tx_obj[list_key]!r}"
    assert len(tx_obj["outputs"]) == len(
        tx_obj["outputs_data"]
    ), "TransactionView outputs/outputs_data length mismatch"
    return tx_obj


def assert_tx_schema(resp: Any) -> Dict[str, Any]:
    """Validate `get_transaction` exact 6 top keys and `tx_status` exact 5 keys."""
    assert isinstance(resp, dict), f"get_transaction response must be dict: {resp!r}"
    assert (
        set(resp.keys()) == GET_TRANSACTION_TOP_KEYS
    ), f"get_transaction top keys mismatch: {sorted(resp.keys())}"
    tx_val = resp["transaction"]
    if isinstance(tx_val, dict):
        assert_transaction_view_schema(tx_val)
    elif isinstance(tx_val, str):
        assert_wire_hex_bytes(tx_val, "get_transaction.transaction")
    elif tx_val is not None:
        raise AssertionError(
            f"get_transaction.transaction invalid type: {type(tx_val).__name__}"
        )
    tx_status = resp["tx_status"]
    assert isinstance(tx_status, dict), f"tx_status must be dict: {tx_status!r}"
    assert (
        set(tx_status.keys()) == TX_STATUS_KEYS
    ), f"tx_status keys mismatch: {sorted(tx_status.keys())}"
    status = tx_status["status"]
    assert (
        isinstance(status, str) and status in VALID_TX_STATUSES
    ), f"Invalid tx_status.status: {status!r}"
    for num_field in ("cycles", "time_added_to_pool", "fee", "min_replace_fee"):
        if resp[num_field] is not None:
            assert_wire_hex_uint(resp[num_field], f"get_transaction.{num_field}")
    if status == "committed":
        assert_wire_hex_uint(tx_status["block_number"], "tx_status.block_number")
        assert_wire_h256(tx_status["block_hash"], "tx_status.block_hash")
        assert_wire_hex_uint(tx_status["tx_index"], "tx_status.tx_index", max_bits=32)
        assert (
            tx_status["reason"] is None
        ), f"committed must have reason=None: {tx_status}"
    else:
        for key in ("block_number", "block_hash", "tx_index"):
            assert (
                tx_status[key] is None
            ), f"non-committed {key} must be None: {tx_status}"
        if status == "rejected":
            _assert_reject_reason_json(tx_status["reason"])
        else:
            assert (
                tx_status["reason"] is None
            ), f"non-rejected reason must be None: {tx_status}"
    return resp


def assert_tx_pool_info_schema(info: Any) -> Dict[str, Any]:
    """Validate `tx_pool_info` exact 13 keys and wire hex encoding."""
    assert isinstance(info, dict), f"tx_pool_info must be dict: {info!r}"
    assert (
        set(info.keys()) == TX_POOL_INFO_KEYS
    ), f"tx_pool_info keys mismatch: {sorted(info)}"
    assert_wire_h256(info["tip_hash"], "tx_pool_info.tip_hash")
    for field_name in TX_POOL_INFO_KEYS - {"tip_hash"}:
        assert_wire_hex_uint(info[field_name], f"tx_pool_info.{field_name}")
    return info


def assert_raw_tx_pool_schema(raw: Any, verbose: bool) -> Dict[str, Any]:
    """Validate `get_raw_tx_pool(verbose)` exact keys and entry wire encoding."""
    assert isinstance(raw, dict), f"get_raw_tx_pool must be dict: {raw!r}"
    expected_keys = RAW_TX_POOL_VERBOSE_KEYS if verbose else RAW_TX_POOL_IDS_KEYS
    assert (
        set(raw.keys()) == expected_keys
    ), f"get_raw_tx_pool(verbose={verbose}) keys mismatch: {sorted(raw.keys())}"
    if not verbose:
        for bucket in ("pending", "proposed"):
            assert isinstance(raw[bucket], list), f"raw.{bucket} must be list"
            for tx_hash in raw[bucket]:
                assert_wire_h256(tx_hash, f"raw.{bucket}[]")
        return raw
    assert isinstance(raw["conflicted"], list), "raw.conflicted must be list"
    for tx_hash in raw["conflicted"]:
        assert_wire_h256(tx_hash, "raw.conflicted[]")
    for bucket in ("pending", "proposed"):
        assert isinstance(raw[bucket], dict), f"raw_verbose.{bucket} must be dict"
        for tx_hash, entry in raw[bucket].items():
            assert_wire_h256(tx_hash, f"raw_verbose.{bucket} key")
            assert (
                isinstance(entry, dict) and set(entry.keys()) == TX_POOL_ENTRY_KEYS
            ), f"TxPoolEntry keys mismatch for {tx_hash}: {entry!r}"
            for key in TX_POOL_ENTRY_KEYS:
                assert_wire_hex_uint(entry[key], f"entry[{tx_hash}].{key}")
    return raw


def assert_pool_tx_detail_schema(detail: Any) -> Dict[str, Any]:
    """Validate `get_pool_tx_detail_info` exact 8 top keys and 4 `score_sortkey` keys."""
    assert isinstance(detail, dict), f"detail_info must be dict: {detail!r}"
    assert (
        set(detail.keys()) == POOL_TX_DETAIL_KEYS
    ), f"detail_info keys mismatch: {sorted(detail.keys())}"
    entry_status = detail["entry_status"]
    assert (
        isinstance(entry_status, str) and entry_status in VALID_DETAIL_STATUSES
    ), f"bad status: {entry_status!r}"
    for key in POOL_TX_DETAIL_KEYS - {"entry_status", "score_sortkey"}:
        assert_wire_hex_uint(detail[key], f"detail.{key}")
    score_key = detail["score_sortkey"]
    assert (
        isinstance(score_key, dict) and set(score_key.keys()) == SCORE_SORTKEY_KEYS
    ), f"score_sortkey keys mismatch: {score_key!r}"
    for key in SCORE_SORTKEY_KEYS:
        assert_wire_hex_uint(score_key[key], f"score_sortkey.{key}")
    return detail


def _coerce_expected_state(expected: Union[str, ExpectedTxState]) -> ExpectedTxState:
    return (
        expected
        if isinstance(expected, ExpectedTxState)
        else ExpectedTxState(status=expected)
    )


def _rpc_tx_status_for(expected_status: str) -> str:
    return "pending" if expected_status == "gap" else expected_status


def _assert_tx_object_matches_molecule(
    tx_hash: str, v0_resp: Dict[str, Any], v2_resp: Dict[str, Any]
) -> bytes:
    tx_v2 = assert_transaction_view_schema(v2_resp["transaction"], tx_hash)
    raw_bytes = assert_wire_hex_bytes(v0_resp["transaction"], "verbosity0.transaction")
    assert raw_bytes, "verbosity=0 transaction bytes must be non-empty"
    try:
        decoded = unpack_transaction(raw_bytes)
        repacked = pack_transaction(decoded)
        decoded_hash = calc_tx_hash(decoded)
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(
            f"Invalid Molecule Transaction in verbosity=0: {exc}"
        ) from exc
    assert repacked == raw_bytes, "Molecule round-trip mismatch"
    assert decoded_hash == tx_hash.lower(), f"Decoded hash mismatch: {decoded_hash}"
    v2_without_hash = {k: v for k, v in tx_v2.items() if k != "hash"}
    assert decoded == v2_without_hash, "Decoded verbosity=0 tx differs from verbosity=2"
    return raw_bytes


def _assert_unknown_all_null(resp: Dict[str, Any], context: str) -> None:
    assert_tx_schema(resp)
    assert (
        resp["tx_status"]["status"] == "unknown"
    ), f"{context}: got {resp['tx_status']}"
    for key in (
        "transaction",
        "cycles",
        "time_added_to_pool",
        "fee",
        "min_replace_fee",
    ):
        assert resp[key] is None, f"{context}: expected {key}=None, got {resp[key]!r}"
    for key in ("block_number", "block_hash", "tx_index", "reason"):
        assert resp["tx_status"][key] is None, f"{context}: expected {key}=None"


def _assert_present_tx_fields(
    v2_resp: Dict[str, Any], rpc_status: str, expected: ExpectedTxState
) -> None:
    if rpc_status in ("pending", "proposed"):
        assert v2_resp["cycles"] is not None, f"{rpc_status} cycles must be non-None"
        assert v2_resp["time_added_to_pool"] is not None, "in-pool timestamp non-None"
        assert v2_resp["fee"] is not None, "in-pool fee must be non-None"
        if expected.cycles is not None:
            assert int(v2_resp["cycles"], 16) == expected.cycles, (
                f"{rpc_status} cycles mismatch: "
                f"{int(v2_resp['cycles'], 16)} != {expected.cycles}"
            )
        if expected.fee is not None:
            assert int(v2_resp["fee"], 16) == expected.fee, (
                f"{rpc_status} fee mismatch: "
                f"{int(v2_resp['fee'], 16)} != {expected.fee}"
            )
        if rpc_status == "proposed":
            assert (
                v2_resp["min_replace_fee"] is None
            ), "proposed min_replace_fee must be None"
        return
    for key in ("time_added_to_pool", "fee", "min_replace_fee"):
        assert v2_resp[key] is None, f"committed {key} must be None"
    if expected.is_cellbase or expected.is_genesis:
        assert v2_resp["cycles"] is None, "cellbase/genesis cycles must be None"
    else:
        assert v2_resp["cycles"] is not None, "normal committed tx cycles non-None"
    if expected.cycles is not None:
        assert (
            v2_resp["cycles"] is not None
            and int(v2_resp["cycles"], 16) == expected.cycles
        ), f"committed cycles mismatch: {v2_resp['cycles']!r} != {expected.cycles}"


def _assert_triplet_for_status(
    tx_hash: str, triplet: Dict[str, Dict[str, Any]], expected: ExpectedTxState
) -> None:
    v0_resp, v1_resp, v2_resp = triplet["0x0"], triplet["0x1"], triplet["0x2"]
    rpc_status = _rpc_tx_status_for(expected.status)
    for ver, resp in triplet.items():
        assert_tx_schema(resp)
        assert (
            resp["tx_status"]["status"] == rpc_status
        ), f"v={ver}: {resp['tx_status']}"
    if rpc_status == "unknown":
        for ver, resp in triplet.items():
            _assert_unknown_all_null(resp, f"unknown verbosity={ver}")
        return
    if rpc_status == "rejected":
        null_keys = (
            "transaction",
            "cycles",
            "time_added_to_pool",
            "fee",
            "min_replace_fee",
        )
        for ver, resp in triplet.items():
            for key in null_keys:
                assert resp[key] is None, f"rejected v={ver} {key} must be None"
            _assert_reject_reason_json(
                resp["tx_status"]["reason"], expected.reject_type
            )
        assert v0_resp["tx_status"] == v1_resp["tx_status"] == v2_resp["tx_status"]
        return
    _assert_tx_object_matches_molecule(tx_hash, v0_resp, v2_resp)
    for key in ("cycles", "time_added_to_pool", "fee", "min_replace_fee", "tx_status"):
        assert v0_resp[key] == v2_resp[key], f"v0 vs v2 mismatch on {key}"
    assert v1_resp["transaction"] is None, "verbosity=1 transaction must be None"
    assert v1_resp["cycles"] == v2_resp["cycles"], "verbosity=1 must preserve cycles"
    assert (
        v1_resp["tx_status"] == v2_resp["tx_status"]
    ), "verbosity=1 tx_status mismatch"
    for key in ("time_added_to_pool", "fee", "min_replace_fee"):
        assert (
            v1_resp[key] is None
        ), f"verbosity=1 must clear {key}, got {v1_resp[key]!r}"
    _assert_present_tx_fields(v2_resp, rpc_status, expected)


def assert_tx_verbosity_triplet(
    client: Any,
    tx_hash: str,
    expected_state: Union[str, ExpectedTxState],
    only_committed: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Verify `verbosity=0x0/0x1/0x2` plus `only_committed=False/True` at one point."""
    expected = _coerce_expected_state(expected_state)
    rpc_status = _rpc_tx_status_for(expected.status)
    vers = ("0x0", "0x1", "0x2")

    def _fetch(oc_flag: bool) -> Dict[str, Dict[str, Any]]:
        return {ver: client.get_transaction(tx_hash, ver, oc_flag) for ver in vers}

    if only_committed:
        oc_triplet = _fetch(True)
        if rpc_status != "committed":
            for ver, resp in oc_triplet.items():
                _assert_unknown_all_null(resp, f"only_committed=True v={ver}")
        else:
            _assert_triplet_for_status(tx_hash, oc_triplet, expected)
        return oc_triplet
    normal_triplet = _fetch(False)
    _assert_triplet_for_status(tx_hash, normal_triplet, expected)
    oc_triplet = _fetch(True)
    if rpc_status != "committed":
        for ver, resp in oc_triplet.items():
            _assert_unknown_all_null(resp, f"only_committed=True v={ver}")
    else:
        for ver in vers:
            assert oc_triplet[ver] == normal_triplet[ver], f"oc mismatch v={ver}"
    return normal_triplet


def _parse_outpoint(raw_op: Any, label: str) -> Tuple[str, int]:
    assert isinstance(raw_op, dict), f"{label} must be dict: {raw_op!r}"
    tx_hash = assert_wire_h256(raw_op.get("tx_hash"), f"{label}.tx_hash")
    idx = assert_wire_hex_uint(raw_op.get("index"), f"{label}.index", max_bits=32)
    return tx_hash, idx


def _build_pool_dep_graph(
    snap: PoolSnapshot,
) -> Optional[Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]]:
    """Build transitive (ancestors, descendants) maps from full in-pool tx_views."""
    in_pool = set(snap.raw_verbose["pending"]) | set(snap.raw_verbose["proposed"])
    if not in_pool:
        return {}, {}
    tx_bodies: Dict[str, Dict[str, Any]] = {}
    for tx_hash in in_pool:
        view = snap.tx_views.get(tx_hash)
        if view is None:
            return None
        assert isinstance(view, dict), f"tx_view[{tx_hash}] must be dict: {view!r}"
        tx_bodies[tx_hash] = assert_transaction_view_schema(
            view.get("transaction"), tx_hash
        )

    parents: Dict[str, Set[str]] = {h: set() for h in in_pool}
    children: Dict[str, Set[str]] = {h: set() for h in in_pool}
    dep_ref_by_outpoint: Dict[Tuple[str, int], Set[str]] = {}
    for tx_hash, body in tx_bodies.items():
        for dep in body["cell_deps"]:
            assert isinstance(dep, dict), f"cell_dep must be dict: {dep!r}"
            outpoint = _parse_outpoint(dep.get("out_point"), "cell_dep.out_point")
            dep_ref_by_outpoint.setdefault(outpoint, set()).add(tx_hash)
            if outpoint[0] in in_pool and outpoint[0] != tx_hash:
                parents[tx_hash].add(outpoint[0])
                children[outpoint[0]].add(tx_hash)
    for tx_hash, body in tx_bodies.items():
        for inp in body["inputs"]:
            assert isinstance(inp, dict), f"input must be dict: {inp!r}"
            outpoint = _parse_outpoint(
                inp.get("previous_output"), "input.previous_output"
            )
            if outpoint[0] in in_pool and outpoint[0] != tx_hash:
                parents[tx_hash].add(outpoint[0])
                children[outpoint[0]].add(tx_hash)
            for ref_tx in dep_ref_by_outpoint.get(outpoint, ()):
                if ref_tx != tx_hash:
                    parents[tx_hash].add(ref_tx)
                    children[ref_tx].add(tx_hash)

    def _closure(adj: Dict[str, Set[str]]) -> Dict[str, Set[str]]:
        out: Dict[str, Set[str]] = {}
        for start in in_pool:
            visited: Set[str] = set()
            stack = list(adj[start])
            while stack:
                node = stack.pop()
                if node not in visited:
                    visited.add(node)
                    stack.extend(adj[node] - visited)
            out[start] = visited
        return out

    return _closure(parents), _closure(children)


def _assert_detail_unknown_zeros(detail: Dict[str, Any], tx_hash: str) -> None:
    assert_pool_tx_detail_schema(detail)
    assert detail["entry_status"] == "unknown", f"out-of-pool {tx_hash}: {detail}"
    for key in (
        "timestamp",
        "rank_in_pending",
        "pending_count",
        "proposed_count",
        "descendants_count",
        "ancestors_count",
    ):
        assert detail[key] == "0x0", f"Out-of-pool detail.{key} must be 0x0: {detail}"
    for key in SCORE_SORTKEY_KEYS:
        assert detail["score_sortkey"][key] == "0x0", f"Out-of-pool score.{key} != 0x0"


def _assert_entry_ancestors_and_score(
    tx_hash: str,
    entry: Dict[str, Any],
    detail: Dict[str, Any],
    expected_rank: int,
) -> None:
    raw_anc = int(entry["ancestors_count"], 16)
    detail_anc = int(detail["ancestors_count"], 16)
    assert (
        raw_anc >= 1 and raw_anc == detail_anc + 1
    ), f"INV-POOL-06 off-by-1 failed for {tx_hash}: raw={raw_anc}, detail={detail_anc}"
    rank = int(detail["rank_in_pending"], 16)
    assert (
        rank == expected_rank
    ), f"rank mismatch for {tx_hash}: {rank} != {expected_rank}"
    score = detail["score_sortkey"]
    size_v, cyc_v = int(entry["size"], 16), int(entry["cycles"], 16)
    anc_sz, anc_cyc = int(entry["ancestors_size"], 16), int(
        entry["ancestors_cycles"], 16
    )
    assert int(score["fee"], 16) == int(entry["fee"], 16)
    assert int(score["weight"], 16) == calc_tx_weight(size_v, cyc_v)
    assert int(score["ancestors_weight"], 16) == calc_tx_weight(anc_sz, anc_cyc)
    if detail_anc == 0:
        assert int(score["ancestors_fee"], 16) == int(entry["fee"], 16)
        assert anc_sz == size_v and anc_cyc == cyc_v


def _assert_graph_aggregates(
    snap: PoolSnapshot,
    anc_map: Dict[str, Set[str]],
    desc_map: Dict[str, Set[str]],
) -> None:
    all_entries = {**snap.raw_verbose["pending"], **snap.raw_verbose["proposed"]}
    for tx_hash, entry in all_entries.items():
        detail = snap.details[tx_hash]
        anc_set = anc_map[tx_hash]
        desc_set = desc_map[tx_hash]
        assert int(detail["ancestors_count"], 16) == len(
            anc_set
        ), f"ancestors_count mismatch for {tx_hash}: {detail['ancestors_count']} != {len(anc_set)}"
        assert int(detail["descendants_count"], 16) == len(
            desc_set
        ), f"descendants_count mismatch for {tx_hash}: {detail['descendants_count']}"
        with_self = anc_set | {tx_hash}
        exp_sz = sum(int(all_entries[h]["size"], 16) for h in with_self)
        exp_cyc = sum(int(all_entries[h]["cycles"], 16) for h in with_self)
        exp_fee = sum(int(all_entries[h]["fee"], 16) for h in with_self)
        assert (
            int(entry["ancestors_size"], 16) == exp_sz
        ), f"ancestors_size mismatch: {tx_hash}"
        assert (
            int(entry["ancestors_cycles"], 16) == exp_cyc
        ), f"ancestors_cycles mismatch: {tx_hash}"
        assert (
            int(detail["score_sortkey"]["ancestors_fee"], 16) == exp_fee
        ), f"ancestors_fee mismatch: {tx_hash}"


def _resolve_descendant_hashes(
    tx_hash: str,
    expected: ExpectedTxState,
    detail: Dict[str, Any],
    desc_map: Optional[Dict[str, Set[str]]],
) -> Sequence[str]:
    desc_count = int(detail["descendants_count"], 16)
    if expected.descendant_hashes:
        desc_hashes: Optional[Sequence[str]] = expected.descendant_hashes
    elif desc_map is not None:
        desc_hashes = sorted(desc_map[tx_hash])
    elif desc_count == 0:
        desc_hashes = ()
    else:
        desc_hashes = None
    if desc_hashes is None:
        raise AssertionError(
            f"Cannot verify min_replace_fee for {tx_hash} with {desc_count} descendants "
            "without full tx_views or descendant_hashes"
        )
    assert (
        len(desc_hashes) == desc_count
    ), f"descendant_hashes len ({len(desc_hashes)}) != descendants_count ({desc_count})"
    return desc_hashes


def _assert_rbf_fee_match(
    snap: PoolSnapshot,
    tx_hash: str,
    expected: ExpectedTxState,
    desc_map: Optional[Dict[str, Set[str]]],
) -> None:
    min_fee_rate = int(snap.pool_info["min_fee_rate"], 16)
    min_rbf_rate = int(snap.pool_info["min_rbf_rate"], 16)
    rbf_on = min_rbf_rate > min_fee_rate
    v2_resp = snap.tx_views[tx_hash]
    if expected.status == "proposed" or not rbf_on:
        assert (
            v2_resp["min_replace_fee"] is None
        ), f"Expected min_replace_fee=None (status={expected.status}, rbf_on={rbf_on})"
        return
    all_entries = {**snap.raw_verbose["pending"], **snap.raw_verbose["proposed"]}
    entry = all_entries[tx_hash]
    desc_hashes = _resolve_descendant_hashes(
        tx_hash, expected, snap.details[tx_hash], desc_map
    )
    desc_fee = sum(int(all_entries[h]["fee"], 16) for h in desc_hashes)
    expected_min_rbf = calc_min_replace_fee(
        int(entry["fee"], 16), desc_fee, int(entry["size"], 16), min_rbf_rate
    )
    if expected_min_rbf > U64_MAX:
        assert (
            v2_resp["min_replace_fee"] is None
        ), "u64 overflow must yield min_replace_fee=None"
        return
    assert (
        v2_resp["min_replace_fee"] is not None
    ), f"Expected non-None min_replace_fee: {tx_hash}"
    actual_min_rbf = assert_wire_hex_uint(v2_resp["min_replace_fee"], "min_replace_fee")
    assert (
        actual_min_rbf == expected_min_rbf
    ), f"INV-POOL-03 min_replace_fee mismatch: got {actual_min_rbf}, expected {expected_min_rbf}"


def _select_live_cell_indices(total: int, max_checks: Optional[int]) -> List[int]:
    if max_checks is None or total <= max_checks:
        return list(range(total))
    assert max_checks > 0, f"max_live_cell_checks must be > 0, got {max_checks}"
    return list(range(max_checks - 1)) + [total - 1]


def _assert_live_cell_status(resp: Any, expected_status: str, label: str) -> None:
    assert (
        isinstance(resp, dict) and "status" in resp
    ), f"{label}: invalid get_live_cell response: {resp!r}"
    assert (
        resp["status"] == expected_status
    ), f"{label}: expected {expected_status}, got {resp}"


def _collect_pool_spent_outpoints(
    snap: PoolSnapshot, in_pool: Set[str]
) -> Set[Tuple[str, int]]:
    pool_spent: Set[Tuple[str, int]] = set()
    for pool_h in in_pool:
        body = assert_transaction_view_schema(
            snap.tx_views[pool_h]["transaction"], pool_h
        )
        for inp in body["inputs"]:
            assert isinstance(inp, dict), f"input must be dict: {inp!r}"
            pool_spent.add(
                _parse_outpoint(inp.get("previous_output"), "input.previous_output")
            )
    return pool_spent


def _assert_inputs_live_status(
    client: Any,
    tx_body: Dict[str, Any],
    spec: ExpectedTxState,
    in_pool: Set[str],
) -> None:
    inputs = tx_body["inputs"]
    for idx in _select_live_cell_indices(len(inputs), spec.max_live_cell_checks):
        inp = inputs[idx]
        assert isinstance(inp, dict), f"input[{idx}] must be dict: {inp!r}"
        prev_h, prev_idx = _parse_outpoint(
            inp.get("previous_output"), f"input[{idx}].previous_output"
        )
        if prev_h == _NULL_H256 and prev_idx == U32_MAX:
            continue
        no_pool = client.get_live_cell_with_include_tx_pool(
            hex(prev_idx), prev_h, False, False
        )
        with_pool = client.get_live_cell_with_include_tx_pool(
            hex(prev_idx), prev_h, False, True
        )
        exp_no_pool = (
            "unknown" if spec.status == "committed" or prev_h in in_pool else "live"
        )
        _assert_live_cell_status(no_pool, exp_no_pool, f"input[{idx}] no_pool")
        _assert_live_cell_status(with_pool, "unknown", f"input[{idx}] with_pool")


def _assert_outputs_live_status(
    client: Any,
    tx_hash: str,
    spec: ExpectedTxState,
    pool_context: Tuple[Dict[str, Any], Set[Tuple[str, int]]],
) -> None:
    tx_body, pool_spent = pool_context
    indices = _select_live_cell_indices(
        len(tx_body["outputs"]), spec.max_live_cell_checks
    )
    for idx in indices:
        no_pool = client.get_live_cell_with_include_tx_pool(
            hex(idx), tx_hash, True, False
        )
        with_pool = client.get_live_cell_with_include_tx_pool(
            hex(idx), tx_hash, True, True
        )
        _assert_live_cell_status(no_pool, "unknown", f"in-pool output[{idx}] no_pool")
        exp_pool = "unknown" if (tx_hash, idx) in pool_spent else "live"
        _assert_live_cell_status(
            with_pool, exp_pool, f"in-pool output[{idx}] with_pool"
        )


def _assert_live_cells_consistent(
    client: Any, tx_hash: str, spec: ExpectedTxState, snap: PoolSnapshot
) -> None:
    tx_body = assert_transaction_view_schema(
        snap.tx_views[tx_hash]["transaction"], tx_hash
    )
    in_pool = set(snap.raw_verbose["pending"]) | set(snap.raw_verbose["proposed"])
    _assert_inputs_live_status(client, tx_body, spec, in_pool)
    if spec.status in ("pending", "gap", "proposed"):
        pool_spent = _collect_pool_spent_outpoints(snap, in_pool)
        _assert_outputs_live_status(client, tx_hash, spec, (tx_body, pool_spent))


def assert_pool_snapshot_consistent(
    client: Any, options: Optional[ReconcileOptions] = None
) -> PoolSnapshot:
    """Cross-reconcile `tx_pool_info`, `get_raw_tx_pool(False/True)`, `detail_info`, `get_tx`."""
    asserter = TxPoolAsserter(client)
    snap = asserter.capture()
    asserter.assert_all(snap, options=options or ReconcileOptions())
    return snap


def assert_tx_views_reconciled(
    client: Any, tx_hash: str, expected: Union[str, ExpectedTxState]
) -> PoolSnapshot:
    """Reconcile `get_transaction`, `raw_tx_pool`, `detail_info`, `live_cell`, `get_block`."""
    spec = _coerce_expected_state(expected)
    asserter = TxPoolAsserter(client)
    snap = asserter.capture(watch_hashes=[tx_hash])
    asserter.assert_all(snap)
    triplet = assert_tx_verbosity_triplet(client, tx_hash, spec, only_committed=False)

    if spec.status in ("pending", "gap", "proposed"):
        bucket = "proposed" if spec.status == "proposed" else "pending"
        assert (
            tx_hash in snap.raw_verbose[bucket]
        ), f"{tx_hash} missing from raw.{bucket}"
        assert snap.details[tx_hash]["entry_status"] == spec.status
        entry = snap.raw_verbose[bucket][tx_hash]
        v0_bytes = assert_wire_hex_bytes(
            triplet["0x0"]["transaction"], "v0.transaction"
        )
        assert len(v0_bytes) + 4 == int(entry["size"], 16), "len(v0) + 4 != raw.size"
        if spec.fee is not None:
            assert int(entry["fee"], 16) == spec.fee
        if spec.size_in_block is not None:
            assert int(entry["size"], 16) == spec.size_in_block
        if spec.cycles is not None:
            assert int(entry["cycles"], 16) == spec.cycles
        if spec.descendant_hashes:
            _assert_rbf_fee_match(snap, tx_hash, spec, None)
        if spec.check_live_cells:
            _assert_live_cells_consistent(client, tx_hash, spec, snap)
    else:
        assert tx_hash not in snap.raw_verbose["pending"]
        assert tx_hash not in snap.raw_verbose["proposed"]
        _assert_detail_unknown_zeros(snap.details[tx_hash], tx_hash)
        if spec.status == "committed":
            tx_view = assert_tx_schema(snap.tx_views[tx_hash])
            tx_status = tx_view["tx_status"]
            asserter.assert_inv_chain_02_block_cycles(
                tx_status["block_hash"], expected_tx_hash=tx_hash
            )
            if spec.cycles is not None:
                assert (
                    tx_view["cycles"] is not None
                    and int(tx_view["cycles"], 16) == spec.cycles
                ), f"Committed cycles mismatch: {tx_view['cycles']!r} != {spec.cycles}"
            if spec.size_in_block is not None:
                v0_bytes = assert_wire_hex_bytes(
                    triplet["0x0"]["transaction"], "v0.transaction"
                )
                assert len(v0_bytes) + 4 == spec.size_in_block, (
                    f"Committed size_in_block mismatch: "
                    f"{len(v0_bytes) + 4} != {spec.size_in_block}"
                )
            if spec.check_live_cells:
                _assert_live_cells_consistent(client, tx_hash, spec, snap)
    return snap


def _extract_template_lists(template: Any, tip: Any) -> Tuple[List[str], List[Any]]:
    assert isinstance(
        template, dict
    ), f"get_block_template must return dict: {template!r}"
    assert isinstance(tip, dict), f"get_tip_header must return dict: {tip!r}"
    tip_hash = assert_wire_h256(tip.get("hash"), "tip.hash")
    tip_num = assert_wire_hex_uint(tip.get("number"), "tip.number")
    assert (
        assert_wire_h256(template.get("parent_hash"), "template.parent_hash")
        == tip_hash
    ), "template.parent_hash != tip.hash"
    assert (
        assert_wire_hex_uint(template.get("number"), "template.number") == tip_num + 1
    ), "template.number != tip.number + 1"
    raw_txs = template.get("transactions")
    raw_props = template.get("proposals")
    assert isinstance(raw_txs, list), f"template.transactions must be list: {raw_txs!r}"
    assert isinstance(
        raw_props, list
    ), f"template.proposals must be list: {raw_props!r}"
    tx_hashes: List[str] = []
    for item in raw_txs:
        assert isinstance(item, dict), f"template tx entry must be dict: {item!r}"
        tx_hashes.append(assert_wire_h256(item.get("hash"), "template.tx.hash"))
    return tx_hashes, list(raw_props)


def assert_block_template_consistent(
    client: Any,
    expected_empty: bool = False,
    watch_hashes: Sequence[str] = (),
) -> Dict[str, Any]:
    """Verify `INV-POOL-08`: `get_block_template` consistency with tip and tx_pool."""
    template = client.get_block_template()
    raw_ids = assert_raw_tx_pool_schema(client.get_raw_tx_pool(False), verbose=False)
    tpl_tx_hashes, tpl_proposals = _extract_template_lists(
        template, client.get_tip_header()
    )
    if expected_empty:
        assert (
            not tpl_tx_hashes
        ), f"Expected empty template transactions: {tpl_tx_hashes}"
        assert not tpl_proposals, f"Expected empty template proposals: {tpl_proposals}"
        return template
    proposed_set = set(raw_ids["proposed"])
    for tx_hash in tpl_tx_hashes:
        assert tx_hash in proposed_set, f"template tx {tx_hash} not in raw_ids.proposed"
    if len(tpl_proposals) < 1500:
        for tx_hash in watch_hashes:
            detail = assert_pool_tx_detail_schema(
                client.get_pool_tx_detail_info(tx_hash)
            )
            if detail["entry_status"] == "pending":
                assert (
                    proposal_short_id(tx_hash) in tpl_proposals
                ), f"pending tx {tx_hash} missing from template proposals"
    return template


def _capture_preflight_pool_state(
    client: Any,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    info = assert_tx_pool_info_schema(client.tx_pool_info())
    raw_ids = assert_raw_tx_pool_schema(client.get_raw_tx_pool(False), verbose=False)
    raw_verbose = assert_raw_tx_pool_schema(client.get_raw_tx_pool(True), verbose=True)
    return info, raw_ids, raw_verbose


def _assert_preflight_pool_unchanged(
    before: Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]],
    after: Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]],
) -> None:
    info_before, ids_before, verbose_before = before
    info_after, ids_after, verbose_after = after
    for key in (
        "pending",
        "proposed",
        "orphan",
        "total_tx_size",
        "total_tx_cycles",
        "last_txs_updated_at",
    ):
        assert info_after[key] == info_before[key], (
            f"test_tx_pool_accept mutated tx_pool_info.{key}: "
            f"{info_before[key]} -> {info_after[key]}"
        )
    assert ids_after == ids_before, (
        f"test_tx_pool_accept mutated raw_tx_pool(False): "
        f"{ids_before} -> {ids_after}"
    )
    assert verbose_after == verbose_before, (
        f"test_tx_pool_accept mutated raw_tx_pool(True): "
        f"{verbose_before} -> {verbose_after}"
    )


def assert_preflight_matches_pool(
    client: Any,
    tx_dict: Dict[str, Any],
    outputs_validator: str = "passthrough",
) -> Tuple[str, Dict[str, Any]]:
    """Verify `INV-POOL-04`: `test_tx_pool_accept` zero-side-effect & exact pool match."""
    tx_hash = calc_tx_hash(tx_dict)
    pool_before = _capture_preflight_pool_state(client)
    accept = client.test_tx_pool_accept(tx_dict, outputs_validator)
    assert isinstance(accept, dict) and set(accept.keys()) == {
        "cycles",
        "fee",
    }, f"test_tx_pool_accept invalid schema: {accept!r}"
    assert_wire_hex_uint(accept["cycles"], "accept.cycles")
    assert_wire_hex_uint(accept["fee"], "accept.fee")
    pool_after = _capture_preflight_pool_state(client)
    _assert_preflight_pool_unchanged(pool_before, pool_after)
    pre_view = assert_tx_schema(client.get_transaction(tx_hash, "0x2", False))
    assert (
        pre_view["tx_status"]["status"] == "unknown"
    ), f"test_tx_pool_accept must not admit tx: {pre_view['tx_status']}"
    rpc_hash = client.send_transaction(tx_dict, outputs_validator)
    assert rpc_hash == tx_hash
    raw_verbose = assert_raw_tx_pool_schema(client.get_raw_tx_pool(True), verbose=True)
    all_entries = {**raw_verbose["pending"], **raw_verbose["proposed"]}
    assert tx_hash in all_entries, f"submitted tx {tx_hash} missing from raw_tx_pool"
    assert all_entries[tx_hash]["cycles"] == accept["cycles"]
    assert all_entries[tx_hash]["fee"] == accept["fee"]
    return tx_hash, accept


def _tx_fee_from_chain(client: Any, tx_obj: Dict[str, Any]) -> int:
    try:
        in_cap = 0
        for inp in tx_obj["inputs"]:
            prev_h, prev_idx = _parse_outpoint(
                inp["previous_output"], "input.previous_output"
            )
            prev_resp = assert_tx_schema(client.get_transaction(prev_h, "0x2", True))
            prev_tx = assert_transaction_view_schema(prev_resp["transaction"], prev_h)
            in_cap += assert_wire_hex_uint(
                prev_tx["outputs"][prev_idx]["capacity"], "prev_output.capacity"
            )
        out_cap = sum(
            assert_wire_hex_uint(out["capacity"], "output.capacity")
            for out in tx_obj["outputs"]
        )
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise AssertionError(
            f"Malformed tx/output while computing chain fee: {exc}"
        ) from exc
    return in_cap - out_cap


def _collect_fee_rate_samples(
    client: Any, eff_target: int
) -> List[Tuple[int, int, int]]:
    tip_num = client.get_tip_block_number()
    start = max(1, tip_num + 1 - eff_target)
    samples: List[Tuple[int, int, int]] = []
    for height in range(start, tip_num + 1):
        blk_hash = assert_wire_h256(
            client.get_block_hash(hex(height)), f"block_hash[{height}]"
        )
        bwc = client.get_block(blk_hash, "0x2", True)
        assert isinstance(bwc, dict) and isinstance(
            bwc.get("block"), dict
        ), f"Invalid get_block response at height {height}: {bwc!r}"
        txs = bwc["block"].get("transactions")
        cycles_list = bwc.get("cycles")
        assert isinstance(txs, list) and isinstance(
            cycles_list, list
        ), f"Invalid block transactions/cycles at height {height}: {bwc!r}"
        assert len(cycles_list) == max(0, len(txs) - 1), "block cycles len mismatch"
        for idx in range(1, len(txs)):
            tx_obj = assert_transaction_view_schema(txs[idx])
            try:
                size_in_blk = serialized_size_in_block(tx_obj)
            except (KeyError, TypeError, ValueError) as exc:
                raise AssertionError(f"Malformed block tx body: {exc}") from exc
            samples.append(
                (
                    _tx_fee_from_chain(client, tx_obj),
                    size_in_blk,
                    assert_wire_hex_uint(cycles_list[idx - 1], "block.cycles[]"),
                )
            )
    return samples


def assert_fee_rate_statistics_consistent(
    client: Any, target: Optional[int] = None
) -> Optional[Dict[str, str]]:
    """Verify `INV-POOL-09`: alias parity and exact canonical-chain `(mean, median)`."""
    params = [hex(target)] if target is not None else []
    resp_new = client.call_full("get_fee_rate_statistics", params)
    resp_old = client.call_full("get_fee_rate_statics", params)
    assert isinstance(resp_new, dict) and isinstance(
        resp_old, dict
    ), f"Invalid fee rate RPC response type: {resp_new!r} / {resp_old!r}"
    assert resp_new == resp_old, f"alias mismatch: {resp_new} != {resp_old}"
    assert "result" in resp_new, f"Unexpected fee rate RPC error: {resp_new}"
    result = resp_new["result"]

    eff_target = 21 if target is None else target
    if eff_target % 2 == 0:
        eff_target += 1
    eff_target = min(101, eff_target)
    expected = calc_fee_rate_stats(_collect_fee_rate_samples(client, eff_target))
    if expected is None:
        assert result is None, f"Expected None fee rate stats, got {result!r}"
        return None
    assert isinstance(result, dict) and set(result.keys()) == {"mean", "median"}
    assert assert_wire_hex_uint(result["mean"], "mean") == expected["mean"]
    assert assert_wire_hex_uint(result["median"], "median") == expected["median"]
    return result


class TxPoolAsserter:
    """Domain 2 multi-view reconciler verifying `INV-POOL-01..09` & `INV-CHAIN-01..02`."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self, watch_hashes: Sequence[str] = ()) -> PoolSnapshot:
        """Capture consistent multi-RPC snapshot via `RPCClient`."""
        tip_header = self.rpc.get_tip_header()
        pool_info = self.rpc.tx_pool_info()
        raw_ids = assert_raw_tx_pool_schema(
            self.rpc.get_raw_tx_pool(False), verbose=False
        )
        raw_verbose = assert_raw_tx_pool_schema(
            self.rpc.get_raw_tx_pool(True), verbose=True
        )
        targets = set(watch_hashes) | set(raw_ids["pending"]) | set(raw_ids["proposed"])
        details = {h: self.rpc.get_pool_tx_detail_info(h) for h in targets}
        tx_views = {h: self.rpc.get_transaction(h, "0x2", False) for h in targets}
        return PoolSnapshot(
            tip_header=tip_header,
            pool_info=pool_info,
            raw_ids=raw_ids,
            raw_verbose=raw_verbose,
            details=details,
            tx_views=tx_views,
        )

    def assert_all(
        self,
        snap: PoolSnapshot,
        specs: Sequence[TxOracleSpec] = (),
        options: Optional[ReconcileOptions] = None,
    ) -> None:
        """Run `INV-POOL-01`, `02`, `03`, `06`, `07` across the full captured snapshot."""
        opts = options or ReconcileOptions()
        self.assert_inv_pool_01_counts(snap, opts)
        self.assert_inv_pool_02_views(snap, specs)
        self.assert_inv_pool_06_07_ancestors_and_rank(snap, opts)
        if opts.check_rbf_formulas:
            self.assert_inv_pool_03_rbf(snap, specs)

    def assert_inv_pool_01_counts(
        self, snap: PoolSnapshot, opts: ReconcileOptions
    ) -> None:
        """Verify `INV-POOL-01`: `tx_pool_info` <-> `get_raw_tx_pool(false/true)`."""
        info = assert_tx_pool_info_schema(snap.pool_info)
        ids = assert_raw_tx_pool_schema(snap.raw_ids, verbose=False)
        verbose = assert_raw_tx_pool_schema(snap.raw_verbose, verbose=True)
        pending_ids, proposed_ids = set(ids["pending"]), set(ids["proposed"])
        assert len(pending_ids) == len(
            ids["pending"]
        ), "Duplicate hashes in ids.pending"
        assert len(proposed_ids) == len(
            ids["proposed"]
        ), "Duplicate hashes in ids.proposed"
        assert pending_ids == set(verbose["pending"]), "pending ids vs verbose keys"
        assert proposed_ids == set(verbose["proposed"]), "proposed ids vs verbose keys"
        assert pending_ids.isdisjoint(
            proposed_ids
        ), "pending and proposed must be disjoint"
        assert int(info["pending"], 16) == len(pending_ids)
        assert int(info["proposed"], 16) == len(proposed_ids)
        assert int(info["tx_size_limit"], 16) == TX_SIZE_LIMIT

        all_entries = list(verbose["pending"].values()) + list(
            verbose["proposed"].values()
        )
        sum_size = sum(int(e["size"], 16) for e in all_entries)
        sum_cycles = sum(int(e["cycles"], 16) for e in all_entries)
        max_ts = max((int(e["timestamp"], 16) for e in all_entries), default=0)
        assert (
            int(info["total_tx_size"], 16) == sum_size
        ), f"total_tx_size mismatch: {sum_size}"
        assert (
            int(info["total_tx_cycles"], 16) == sum_cycles
        ), "total_tx_cycles mismatch"
        assert (
            int(info["last_txs_updated_at"], 16) == max_ts
        ), "last_txs_updated_at mismatch"
        if not opts.allow_reorg_oversize:
            for entry in all_entries:
                assert (
                    int(entry["size"], 16) <= TX_SIZE_LIMIT
                ), f"entry > 512KB: {entry}"
        if opts.check_tip_sync:
            assert isinstance(snap.tip_header, dict)
            assert info["tip_hash"] == snap.tip_header.get("hash")
            assert info["tip_number"] == snap.tip_header.get("number")

    def assert_inv_pool_02_views(
        self, snap: PoolSnapshot, specs: Sequence[TxOracleSpec]
    ) -> None:
        """Verify `INV-POOL-02`: `get_transaction` <-> `raw_tx_pool` <-> `detail_info`."""
        verbose = assert_raw_tx_pool_schema(snap.raw_verbose, verbose=True)
        in_pool = set(verbose["pending"]) | set(verbose["proposed"])
        for tx_hash in in_pool:
            assert tx_hash in snap.tx_views, f"Missing tx_view for in-pool {tx_hash}"
            assert tx_hash in snap.details, f"Missing detail for in-pool {tx_hash}"
            tx_view = assert_tx_schema(snap.tx_views[tx_hash])
            detail = assert_pool_tx_detail_schema(snap.details[tx_hash])
            tx_obj = assert_transaction_view_schema(tx_view["transaction"], tx_hash)
            if tx_hash in verbose["pending"]:
                entry = verbose["pending"][tx_hash]
                assert detail["entry_status"] in ("pending", "gap")
                assert tx_view["tx_status"]["status"] == "pending"
            else:
                entry = verbose["proposed"][tx_hash]
                assert detail["entry_status"] == "proposed"
                assert tx_view["tx_status"]["status"] == "proposed"
            assert (
                entry["timestamp"]
                == detail["timestamp"]
                == tx_view["time_added_to_pool"]
            )
            assert (
                entry["fee"] == tx_view["fee"] and entry["cycles"] == tx_view["cycles"]
            )
            try:
                assert serialized_size_in_block(tx_obj) == int(entry["size"], 16)
                assert calc_tx_hash(tx_obj) == tx_hash.lower()
            except (KeyError, TypeError, ValueError) as exc:
                raise AssertionError(
                    f"Malformed TransactionView body for {tx_hash}: {exc}"
                ) from exc

        for tx_hash, detail in snap.details.items():
            if tx_hash not in in_pool:
                _assert_detail_unknown_zeros(detail, tx_hash)
        for tx_hash, tx_view in snap.tx_views.items():
            if tx_hash not in in_pool:
                assert_tx_schema(tx_view)
                assert tx_view["tx_status"]["status"] not in (
                    "pending",
                    "proposed",
                ), f"Out-of-pool {tx_hash} cannot report in-pool status: {tx_view['tx_status']}"

        self._assert_oracle_specs(
            snap, {**verbose["pending"], **verbose["proposed"]}, specs
        )

    @staticmethod
    def _assert_oracle_specs(
        snap: PoolSnapshot,
        all_entries: Dict[str, Dict[str, Any]],
        specs: Sequence[TxOracleSpec],
    ) -> None:
        for spec in specs:
            if spec.expected_bucket == "unknown":
                assert spec.tx_hash not in all_entries
                if spec.tx_hash in snap.details:
                    _assert_detail_unknown_zeros(
                        snap.details[spec.tx_hash], spec.tx_hash
                    )
                continue
            assert (
                spec.tx_hash in all_entries
            ), f"Spec tx missing from pool: {spec.tx_hash}"
            entry = all_entries[spec.tx_hash]
            assert int(entry["size"], 16) == spec.size_in_block
            assert int(entry["fee"], 16) == spec.fee
            if spec.expected_cycles is not None:
                assert int(entry["cycles"], 16) == spec.expected_cycles
            if spec.expected_bucket is not None:
                assert (
                    snap.details[spec.tx_hash]["entry_status"] == spec.expected_bucket
                )

    def assert_inv_pool_03_rbf(
        self, snap: PoolSnapshot, specs: Sequence[TxOracleSpec]
    ) -> None:
        """Verify `INV-POOL-03`: exact `min_replace_fee` formula & null/overflow rules."""
        assert_tx_pool_info_schema(snap.pool_info)
        verbose = assert_raw_tx_pool_schema(snap.raw_verbose, verbose=True)
        graph = _build_pool_dep_graph(snap)
        desc_map = graph[1] if graph is not None else None
        spec_by_hash = {spec.tx_hash: spec for spec in specs}
        for tx_hash in set(verbose["pending"]) | set(verbose["proposed"]):
            assert tx_hash in snap.details and tx_hash in snap.tx_views
            spec = spec_by_hash.get(tx_hash)
            expected = ExpectedTxState(
                status=snap.details[tx_hash]["entry_status"],
                descendant_hashes=spec.descendant_hashes if spec else (),
            )
            _assert_rbf_fee_match(snap, tx_hash, expected, desc_map)

    def assert_inv_pool_05_reject_boundary(
        self, tx_hash: str, expect_recorded: bool, expect_type: Optional[str] = None
    ) -> None:
        """Verify `INV-POOL-05`: `recent_reject` recorded vs non-recorded unknown boundary."""
        expected = ExpectedTxState(
            status="rejected" if expect_recorded else "unknown",
            reject_type=expect_type if expect_recorded else None,
        )
        assert_tx_verbosity_triplet(self.rpc, tx_hash, expected, only_committed=False)
        _assert_detail_unknown_zeros(self.rpc.get_pool_tx_detail_info(tx_hash), tx_hash)

    def assert_inv_pool_06_07_ancestors_and_rank(
        self, snap: PoolSnapshot, opts: ReconcileOptions
    ) -> None:
        """Verify `INV-POOL-06` (off-by-1, 1-based rank, sort) & `INV-POOL-07` (ancestors)."""
        info = assert_tx_pool_info_schema(snap.pool_info)
        ids = assert_raw_tx_pool_schema(snap.raw_ids, verbose=False)
        verbose = assert_raw_tx_pool_schema(snap.raw_verbose, verbose=True)
        info_pending, info_proposed = int(info["pending"], 16), int(
            info["proposed"], 16
        )

        for bucket in ("pending", "proposed"):
            ordered = ids[bucket]
            for idx, tx_hash in enumerate(ordered):
                assert tx_hash in verbose[bucket] and tx_hash in snap.details
                detail = assert_pool_tx_detail_schema(snap.details[tx_hash])
                assert int(detail["pending_count"], 16) == info_pending
                assert int(detail["proposed_count"], 16) == info_proposed
                _assert_entry_ancestors_and_score(
                    tx_hash,
                    verbose[bucket][tx_hash],
                    detail,
                    idx + 1 if bucket == "pending" else 0,
                )
            if opts.check_sort_order:
                for idx in range(len(ordered) - 1):
                    assert (
                        compare_sort_keys(
                            snap.details[ordered[idx]]["score_sortkey"],
                            snap.details[ordered[idx + 1]]["score_sortkey"],
                        )
                        >= 0
                    ), f"INV-POOL-06 descending sort violated in {bucket} at {idx}"
        graph = _build_pool_dep_graph(snap)
        if graph is not None:
            _assert_graph_aggregates(snap, graph[0], graph[1])

    def _assert_block_tx_match(
        self,
        tx_idx: int,
        tx_obj: Any,
        block_meta: Tuple[str, str, int, List[str]],
    ) -> str:
        block_hash, block_num_hex, block_num, cycles_list = block_meta
        valid_tx = assert_transaction_view_schema(tx_obj)
        tx_hash = valid_tx["hash"]
        resp = assert_tx_schema(self.rpc.get_transaction(tx_hash, "0x2", False))
        assert resp["tx_status"]["status"] == "committed"
        assert resp["tx_status"]["block_hash"] == block_hash
        assert resp["tx_status"]["block_number"] == block_num_hex
        assert int(resp["tx_status"]["tx_index"], 16) == tx_idx
        assert resp["transaction"] == valid_tx
        if tx_idx == 0 or block_num == 0:
            assert resp["cycles"] is None
        else:
            assert_wire_hex_uint(cycles_list[tx_idx - 1], "block.cycles[]")
            assert resp["cycles"] == cycles_list[tx_idx - 1]
        return tx_hash.lower()

    def assert_inv_chain_02_block_cycles(
        self, block_hash: str, expected_tx_hash: Optional[str] = None
    ) -> None:
        """Verify `INV-CHAIN-01/02`: `get_block(with_cycles=True)` <-> `get_transaction`."""
        block_with_cycles = self.rpc.get_block(block_hash, "0x2", True)
        assert isinstance(block_with_cycles, dict) and isinstance(
            block_with_cycles.get("block"), dict
        ), f"Invalid get_block response: {block_with_cycles!r}"
        block = block_with_cycles["block"]
        header = block.get("header")
        assert isinstance(header, dict), f"Invalid block.header: {header!r}"
        cycles_list = block_with_cycles.get("cycles")
        block_num_hex = header.get("number")
        block_num = assert_wire_hex_uint(block_num_hex, "block.header.number")
        assert header.get("hash") == block_hash, "block.header.hash mismatch"
        assert self.rpc.get_block_hash(block_num_hex) == block_hash
        txs = block.get("transactions")
        assert isinstance(txs, list) and txs, "block.transactions must be non-empty"
        if block_num == 0:
            assert (
                cycles_list == []
            ), f"genesis block cycles must be []: {cycles_list!r}"
        else:
            assert (
                isinstance(cycles_list, list) and len(cycles_list) == len(txs) - 1
            ), f"block cycles len mismatch: {cycles_list!r} vs {len(txs) - 1}"
        block_meta = (block_hash, block_num_hex, block_num, cycles_list)
        seen_hashes = {
            self._assert_block_tx_match(tx_idx, tx_obj, block_meta)
            for tx_idx, tx_obj in enumerate(txs)
        }
        if expected_tx_hash is not None:
            assert (
                expected_tx_hash.lower() in seen_hashes
            ), f"Expected committed tx {expected_tx_hash} missing from block {block_hash}"
