"""Domain 2 (POOL) multi-view reconciler & independent math oracles.

Implements cross-RPC black-box reconciliation for `INV-POOL-01` .. `INV-POOL-09`
and `INV-CHAIN-01` .. `INV-CHAIN-02` with zero circular self-verification.

Adheres strictly to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from dataclasses import dataclass, field
import json
import re
from typing import Any, Dict, Optional, Sequence, Tuple, Union

from framework.helper.tx_pool_builder import (
    calc_tx_hash,
    pack_transaction,
    unpack_transaction,
    wait_until,
)

TX_SIZE_LIMIT = 512_000
MAX_BLOCK_BYTES = 597_000
MAX_BLOCK_CYCLES = 3_500_000_000

GET_TRANSACTION_TOP_KEYS = frozenset(
    {
        "transaction",
        "cycles",
        "time_added_to_pool",
        "tx_status",
        "fee",
        "min_replace_fee",
    }
)
TX_STATUS_KEYS = frozenset(
    {"status", "block_number", "block_hash", "tx_index", "reason"}
)
VALID_TX_STATUSES = frozenset(
    {"pending", "proposed", "committed", "unknown", "rejected"}
)
TX_POOL_INFO_KEYS = frozenset(
    {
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
    }
)
RAW_TX_POOL_IDS_KEYS = frozenset({"pending", "proposed"})
RAW_TX_POOL_VERBOSE_KEYS = frozenset({"pending", "proposed", "conflicted"})
TX_POOL_ENTRY_KEYS = frozenset(
    {
        "cycles",
        "size",
        "fee",
        "ancestors_size",
        "ancestors_cycles",
        "ancestors_count",
        "timestamp",
    }
)
POOL_TX_DETAIL_KEYS = frozenset(
    {
        "timestamp",
        "entry_status",
        "rank_in_pending",
        "pending_count",
        "proposed_count",
        "descendants_count",
        "ancestors_count",
        "score_sortkey",
    }
)
SCORE_SORTKEY_KEYS = frozenset({"fee", "weight", "ancestors_fee", "ancestors_weight"})
VALID_DETAIL_STATUSES = frozenset({"pending", "gap", "proposed", "unknown"})

_WIRE_HEX_BYTES_RE = re.compile(r"^0x(?:[0-9a-f]{2})*$")
_WIRE_H256_RE = re.compile(r"^0x[0-9a-f]{64}$")

__all__ = [
    "TX_SIZE_LIMIT",
    "MAX_BLOCK_BYTES",
    "MAX_BLOCK_CYCLES",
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
    "assert_tx_schema",
    "assert_tx_pool_info_schema",
    "assert_raw_tx_pool_schema",
    "assert_pool_tx_detail_schema",
    "assert_tx_verbosity_triplet",
    "assert_pool_snapshot_consistent",
    "assert_tx_views_reconciled",
    "wait_until",
]


# ---------------------------------------------------------------------------
# 1. Dataclasses (keep every function/method <= 5 args)
# ---------------------------------------------------------------------------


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


@dataclass(frozen=True)
class ReconcileOptions:
    """Controls optional cross-RPC checks without exceeding max-args=5."""

    check_tip_sync: bool = True
    check_sort_order: bool = True
    check_rbf_formulas: bool = True
    allow_reorg_oversize: bool = False


# ---------------------------------------------------------------------------
# 2. Independent Math Oracles & Wire Validators
# ---------------------------------------------------------------------------


def calc_tx_weight(tx_size: int, cycles: int) -> int:
    """Independent CKB weight formula matching `get_transaction_weight`."""
    cycles_weight = (cycles * MAX_BLOCK_BYTES) // MAX_BLOCK_CYCLES
    return max(tx_size, cycles_weight)


def calc_min_fee(tx_size: int, fee_rate: int) -> int:
    """Independent `floor(fee_rate * size / 1000)` matching `FeeRate::fee`."""
    return (fee_rate * tx_size) // 1000


def calc_min_replace_fee(
    self_fee: int,
    descendants_fee: int,
    tx_size: int,
    min_rbf_rate: int,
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


def assert_wire_hex_uint(value: Any, field_name: str) -> int:
    """Validate strict CKB `Uint32`/`Uint64` wire encoding (`0x`, lowercase, no leading 0)."""
    assert isinstance(value, str) and value.startswith(
        "0x"
    ), f"{field_name}: expected 0x-prefixed hex uint, got {value!r}"
    body = value[2:]
    assert body and body == body.lower(), f"{field_name} not lowercase hex: {value!r}"
    assert body == "0" or not body.startswith(
        "0"
    ), f"{field_name} has redundant leading zero: {value!r}"
    try:
        return int(value, 16)
    except ValueError as exc:
        raise AssertionError(f"{field_name} invalid hex uint: {value!r}") from exc


def assert_wire_hex_bytes(value: Any, field_name: str) -> bytes:
    """Validate strict CKB `JsonBytes` wire encoding (`^0x([0-9a-f]{2})*$`)."""
    assert isinstance(value, str) and _WIRE_HEX_BYTES_RE.match(
        value
    ), f"{field_name}: invalid lowercase even-length hex bytes: {value!r}"
    return bytes.fromhex(value[2:])


def assert_wire_h256(value: Any, field_name: str) -> str:
    """Validate strict CKB `H256` wire encoding (`^0x[0-9a-f]{64}$`)."""
    assert isinstance(value, str) and _WIRE_H256_RE.match(
        value
    ), f"{field_name}: invalid lowercase H256: {value!r}"
    return value


def _effective_fee_and_weight(score_key: Dict[str, Any]) -> Tuple[int, int]:
    fee = assert_wire_hex_uint(score_key["fee"], "score_sortkey.fee")
    weight = assert_wire_hex_uint(score_key["weight"], "score_sortkey.weight")
    anc_fee = assert_wire_hex_uint(
        score_key["ancestors_fee"], "score_sortkey.ancestors_fee"
    )
    anc_weight = assert_wire_hex_uint(
        score_key["ancestors_weight"], "score_sortkey.ancestors_weight"
    )
    if fee * anc_weight < anc_fee * weight:
        return fee, weight
    return anc_fee, anc_weight


def compare_sort_keys(key_a: Dict[str, Any], key_b: Dict[str, Any]) -> int:
    """Compare two `AncestorsScoreSortKey` dicts (>0 if a > b, <0 if a < b, 0 if equal)."""
    fee_a, weight_a = _effective_fee_and_weight(key_a)
    fee_b, weight_b = _effective_fee_and_weight(key_b)
    lhs = fee_a * weight_b
    rhs = fee_b * weight_a
    if lhs != rhs:
        return 1 if lhs > rhs else -1
    anc_weight_a = assert_wire_hex_uint(
        key_a["ancestors_weight"], "score_sortkey.ancestors_weight"
    )
    anc_weight_b = assert_wire_hex_uint(
        key_b["ancestors_weight"], "score_sortkey.ancestors_weight"
    )
    if anc_weight_a != anc_weight_b:
        return 1 if anc_weight_a > anc_weight_b else -1
    return 0


# ---------------------------------------------------------------------------
# 3. Strict Schema Validators
# ---------------------------------------------------------------------------


def _assert_reject_reason_json(
    reason: Any, expected_type: Optional[str] = None
) -> Dict[str, Any]:
    assert isinstance(reason, str), f"rejected reason must be JSON str: {reason!r}"
    try:
        parsed = json.loads(reason)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"rejected reason is not valid JSON: {reason!r}") from exc
    assert isinstance(parsed, dict), f"rejected reason must decode to dict: {parsed!r}"
    assert isinstance(parsed.get("type"), str), f"missing type: {parsed!r}"
    assert isinstance(
        parsed.get("description"), str
    ), f"missing description: {parsed!r}"
    if expected_type is not None:
        assert (
            parsed["type"] == expected_type
        ), f"expected {expected_type!r}: {parsed!r}"
    return parsed


def assert_tx_schema(resp: Any) -> Dict[str, Any]:
    """Validate `get_transaction` exact 6 top keys and `tx_status` exact 5 keys."""
    assert isinstance(resp, dict), f"get_transaction response must be dict: {resp!r}"
    assert set(resp.keys()) == GET_TRANSACTION_TOP_KEYS, (
        f"get_transaction top keys mismatch: expected {sorted(GET_TRANSACTION_TOP_KEYS)}, "
        f"got {sorted(resp.keys())}"
    )
    tx_status = resp["tx_status"]
    assert isinstance(tx_status, dict), f"tx_status must be dict: {tx_status!r}"
    assert set(tx_status.keys()) == TX_STATUS_KEYS, (
        f"tx_status keys mismatch: expected {sorted(TX_STATUS_KEYS)}, "
        f"got {sorted(tx_status.keys())}"
    )
    status = tx_status["status"]
    assert status in VALID_TX_STATUSES, f"Invalid tx_status.status: {status!r}"

    for num_field in ("cycles", "time_added_to_pool", "fee", "min_replace_fee"):
        if resp[num_field] is not None:
            assert_wire_hex_uint(resp[num_field], f"get_transaction.{num_field}")

    if status == "committed":
        assert_wire_hex_uint(tx_status["block_number"], "tx_status.block_number")
        assert_wire_h256(tx_status["block_hash"], "tx_status.block_hash")
        assert_wire_hex_uint(tx_status["tx_index"], "tx_status.tx_index")
        assert (
            tx_status["reason"] is None
        ), f"committed must have reason=None: {tx_status}"
    else:
        assert (
            tx_status["block_number"] is None
        ), f"non-committed block_number: {tx_status}"
        assert tx_status["block_hash"] is None, f"non-committed block_hash: {tx_status}"
        assert tx_status["tx_index"] is None, f"non-committed tx_index: {tx_status}"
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
    assert set(info.keys()) == TX_POOL_INFO_KEYS, (
        f"tx_pool_info keys mismatch: expected {sorted(TX_POOL_INFO_KEYS)}, "
        f"got {sorted(info.keys())}"
    )
    assert_wire_h256(info["tip_hash"], "tx_pool_info.tip_hash")
    for field_name in TX_POOL_INFO_KEYS - {"tip_hash"}:
        assert_wire_hex_uint(info[field_name], f"tx_pool_info.{field_name}")
    return info


def assert_raw_tx_pool_schema(raw: Any, verbose: bool) -> Dict[str, Any]:
    """Validate `get_raw_tx_pool(verbose)` exact keys and entry wire encoding."""
    assert isinstance(raw, dict), f"get_raw_tx_pool must be dict: {raw!r}"
    expected_keys = RAW_TX_POOL_VERBOSE_KEYS if verbose else RAW_TX_POOL_IDS_KEYS
    assert set(raw.keys()) == expected_keys, (
        f"get_raw_tx_pool(verbose={verbose}) keys mismatch: "
        f"expected {sorted(expected_keys)}, got {sorted(raw.keys())}"
    )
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
            assert isinstance(entry, dict), f"entry {tx_hash} must be dict"
            assert (
                set(entry.keys()) == TX_POOL_ENTRY_KEYS
            ), f"TxPoolEntry keys mismatch for {tx_hash}: {sorted(entry.keys())}"
            for key in TX_POOL_ENTRY_KEYS:
                assert_wire_hex_uint(entry[key], f"entry[{tx_hash}].{key}")
    return raw


def assert_pool_tx_detail_schema(detail: Any) -> Dict[str, Any]:
    """Validate `get_pool_tx_detail_info` exact 8 top keys and 4 `score_sortkey` keys."""
    assert isinstance(detail, dict), f"detail_info must be dict: {detail!r}"
    assert set(detail.keys()) == POOL_TX_DETAIL_KEYS, (
        f"detail_info keys mismatch: expected {sorted(POOL_TX_DETAIL_KEYS)}, "
        f"got {sorted(detail.keys())}"
    )
    assert (
        detail["entry_status"] in VALID_DETAIL_STATUSES
    ), f"Invalid detail entry_status: {detail['entry_status']!r}"
    for key in POOL_TX_DETAIL_KEYS - {"entry_status", "score_sortkey"}:
        assert_wire_hex_uint(detail[key], f"detail.{key}")
    score_key = detail["score_sortkey"]
    assert isinstance(score_key, dict), f"score_sortkey must be dict: {score_key!r}"
    assert (
        set(score_key.keys()) == SCORE_SORTKEY_KEYS
    ), f"score_sortkey keys mismatch: {sorted(score_key.keys())}"
    for key in SCORE_SORTKEY_KEYS:
        assert_wire_hex_uint(score_key[key], f"score_sortkey.{key}")
    return detail


# ---------------------------------------------------------------------------
# 4. High-Level Black-Box Assertions (`INV-POOL-01` .. `INV-POOL-09`)
# ---------------------------------------------------------------------------


def _coerce_expected_state(expected: Union[str, ExpectedTxState]) -> ExpectedTxState:
    if isinstance(expected, ExpectedTxState):
        return expected
    return ExpectedTxState(status=expected)


def _rpc_tx_status_for(expected_status: str) -> str:
    return "pending" if expected_status == "gap" else expected_status


def _assert_tx_object_matches_molecule(
    tx_hash: str, v0_resp: Dict[str, Any], v2_resp: Dict[str, Any]
) -> None:
    tx_v2 = v2_resp["transaction"]
    assert isinstance(tx_v2, dict), f"verbosity=2 transaction must be dict: {v2_resp}"
    assert_wire_h256(tx_v2.get("hash"), "transaction.hash")
    assert (
        tx_v2["hash"] == tx_hash.lower()
    ), f"transaction.hash mismatch: expected {tx_hash.lower()}, got {tx_v2['hash']}"
    raw_bytes = assert_wire_hex_bytes(v0_resp["transaction"], "verbosity0.transaction")
    assert raw_bytes, "verbosity=0 transaction bytes must be non-empty"
    decoded = unpack_transaction(raw_bytes)
    assert pack_transaction(decoded) == raw_bytes, "Molecule round-trip mismatch"
    assert (
        calc_tx_hash(decoded) == tx_hash.lower()
    ), f"Decoded verbosity=0 tx hash mismatch: {calc_tx_hash(decoded)} != {tx_hash.lower()}"
    v2_without_hash = {k: v for k, v in tx_v2.items() if k != "hash"}
    assert (
        decoded == v2_without_hash
    ), f"Decoded verbosity=0 tx differs from verbosity=2: {decoded} != {v2_without_hash}"


def _assert_unknown_all_null(resp: Dict[str, Any], context: str) -> None:
    assert_tx_schema(resp)
    assert (
        resp["tx_status"]["status"] == "unknown"
    ), f"{context}: expected status='unknown', got {resp['tx_status']}"
    for key in (
        "transaction",
        "cycles",
        "time_added_to_pool",
        "fee",
        "min_replace_fee",
    ):
        assert resp[key] is None, f"{context}: expected {key}=None, got {resp[key]!r}"
    for key in ("block_number", "block_hash", "tx_index", "reason"):
        assert (
            resp["tx_status"][key] is None
        ), f"{context}: expected tx_status.{key}=None, got {resp['tx_status'][key]!r}"


def _assert_present_tx_fields(
    v2_resp: Dict[str, Any], rpc_status: str, expected: ExpectedTxState
) -> None:
    if rpc_status in ("pending", "proposed"):
        assert v2_resp["cycles"] is not None, f"{rpc_status} cycles must be non-None"
        assert v2_resp["time_added_to_pool"] is not None, "in-pool timestamp non-None"
        assert v2_resp["fee"] is not None, "in-pool fee must be non-None"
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


def assert_pool_snapshot_consistent(
    client: Any,
    options: Optional[ReconcileOptions] = None,
) -> PoolSnapshot:
    """Cross-reconcile `tx_pool_info` <-> `get_raw_tx_pool(False/True)` (`INV-POOL-01`)."""
    asserter = TxPoolAsserter(client)
    snap = asserter.capture()
    asserter.assert_inv_pool_01_counts(snap, options or ReconcileOptions())
    return snap


def _assert_detail_unknown_zeros(detail: Dict[str, Any], tx_hash: str) -> None:
    assert_pool_tx_detail_schema(detail)
    assert detail["entry_status"] == "unknown", (
        f"Expected out-of-pool detail entry_status='unknown' for {tx_hash}, "
        f"got {detail['entry_status']!r}"
    )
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
        assert (
            detail["score_sortkey"][key] == "0x0"
        ), f"Out-of-pool score_sortkey.{key} must be 0x0: {detail}"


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
    ), f"INV-POOL-06 rank mismatch for {tx_hash}: got {rank}, expected {expected_rank}"
    score = detail["score_sortkey"]
    size_v = int(entry["size"], 16)
    cyc_v = int(entry["cycles"], 16)
    anc_sz = int(entry["ancestors_size"], 16)
    anc_cyc = int(entry["ancestors_cycles"], 16)
    assert int(score["fee"], 16) == int(entry["fee"], 16)
    assert int(score["weight"], 16) == calc_tx_weight(size_v, cyc_v)
    assert int(score["ancestors_weight"], 16) == calc_tx_weight(anc_sz, anc_cyc)
    if detail_anc == 0:
        assert int(score["ancestors_fee"], 16) == int(entry["fee"], 16)
        assert anc_sz == size_v and anc_cyc == cyc_v


def _assert_in_pool_live_cell(
    client: Any, tx_hash: str, v2_resp: Dict[str, Any]
) -> None:
    if not v2_resp["transaction"]["outputs"]:
        return
    live_chain_only = client.get_live_cell_with_include_tx_pool(
        "0x0", tx_hash, True, False
    )
    live_with_pool = client.get_live_cell_with_include_tx_pool(
        "0x0", tx_hash, True, True
    )
    assert (
        live_chain_only["status"] == "unknown"
    ), f"In-pool output must be unknown when include_tx_pool=False: {live_chain_only}"
    assert (
        live_with_pool["status"] == "live"
    ), f"In-pool output must be live when include_tx_pool=True: {live_with_pool}"


def _assert_in_pool_tx_reconciled(
    client: Any,
    tx_hash: str,
    expected: ExpectedTxState,
    snap: PoolSnapshot,
) -> None:
    v2_resp = snap.tx_views[tx_hash]
    detail = assert_pool_tx_detail_schema(snap.details[tx_hash])
    bucket = "proposed" if expected.status == "proposed" else "pending"
    other_bucket = "pending" if bucket == "proposed" else "proposed"
    assert tx_hash in snap.raw_verbose[bucket], f"{tx_hash} missing from raw.{bucket}"
    assert (
        tx_hash not in snap.raw_verbose[other_bucket]
    ), f"{tx_hash} unexpectedly in raw.{other_bucket}"
    assert detail["entry_status"] == expected.status, (
        f"detail.entry_status mismatch: expected {expected.status!r}, "
        f"got {detail['entry_status']!r}"
    )
    entry = snap.raw_verbose[bucket][tx_hash]
    assert entry["timestamp"] == detail["timestamp"] == v2_resp["time_added_to_pool"]
    assert entry["fee"] == v2_resp["fee"]
    assert entry["cycles"] == v2_resp["cycles"]
    assert int(detail["pending_count"], 16) == int(snap.pool_info["pending"], 16)
    assert int(detail["proposed_count"], 16) == int(snap.pool_info["proposed"], 16)

    expected_rank = (
        1 + snap.raw_ids["pending"].index(tx_hash) if bucket == "pending" else 0
    )
    _assert_entry_ancestors_and_score(tx_hash, entry, detail, expected_rank)
    _assert_rbf_fee_match(snap, tx_hash, expected, detail)
    _assert_optional_ground_truth(
        expected,
        int(entry["fee"], 16),
        int(entry["size"], 16),
        int(entry["cycles"], 16),
    )
    if expected.check_live_cells:
        _assert_in_pool_live_cell(client, tx_hash, v2_resp)


def _assert_rbf_fee_match(
    snap: PoolSnapshot,
    tx_hash: str,
    expected: ExpectedTxState,
    detail: Dict[str, Any],
) -> None:
    min_fee_rate = int(snap.pool_info["min_fee_rate"], 16)
    min_rbf_rate = int(snap.pool_info["min_rbf_rate"], 16)
    rbf_on = min_rbf_rate > min_fee_rate
    v2_resp = snap.tx_views[tx_hash]
    if expected.status == "proposed" or not rbf_on:
        assert v2_resp["min_replace_fee"] is None, (
            f"Expected min_replace_fee=None (status={expected.status}, rbf_on={rbf_on}), "
            f"got {v2_resp['min_replace_fee']!r}"
        )
        return
    assert (
        v2_resp["min_replace_fee"] is not None
    ), f"Expected non-None min_replace_fee for {expected.status} with RBF enabled"
    all_entries = {**snap.raw_verbose["pending"], **snap.raw_verbose["proposed"]}
    entry = all_entries[tx_hash]
    desc_count = int(detail["descendants_count"], 16)
    if desc_count == 0 or expected.descendant_hashes:
        assert len(expected.descendant_hashes) == desc_count, (
            f"descendant_hashes len ({len(expected.descendant_hashes)}) != "
            f"detail.descendants_count ({desc_count})"
        )
        desc_fee = sum(
            int(all_entries[h]["fee"], 16) for h in expected.descendant_hashes
        )
        expected_min_rbf = calc_min_replace_fee(
            int(entry["fee"], 16), desc_fee, int(entry["size"], 16), min_rbf_rate
        )
        actual_min_rbf = int(v2_resp["min_replace_fee"], 16)
        assert actual_min_rbf == expected_min_rbf, (
            f"INV-POOL-03 min_replace_fee mismatch: got {actual_min_rbf}, "
            f"expected {expected_min_rbf}"
        )


def _assert_optional_ground_truth(
    expected: ExpectedTxState, fee_val: int, size_val: int, cycles_val: int
) -> None:
    if expected.fee is not None:
        assert fee_val == expected.fee, f"fee mismatch: {fee_val} != {expected.fee}"
    if expected.size_in_block is not None:
        assert (
            size_val == expected.size_in_block
        ), f"size mismatch: {size_val} != {expected.size_in_block}"
    if expected.cycles is not None:
        assert (
            cycles_val == expected.cycles
        ), f"cycles mismatch: {cycles_val} != {expected.cycles}"


def assert_tx_views_reconciled(
    client: Any,
    tx_hash: str,
    expected: Union[str, ExpectedTxState],
) -> PoolSnapshot:
    """Reconcile `get_transaction`, `raw_tx_pool`, `detail_info`, `live_cell`."""
    spec = _coerce_expected_state(expected)
    asserter = TxPoolAsserter(client)
    snap = asserter.capture(watch_hashes=[tx_hash])
    asserter.assert_inv_pool_01_counts(snap, ReconcileOptions())
    asserter.assert_inv_pool_06_07_ancestors_and_rank(snap, ReconcileOptions())
    assert_tx_verbosity_triplet(client, tx_hash, spec, only_committed=False)

    if spec.status in ("pending", "gap", "proposed"):
        _assert_in_pool_tx_reconciled(client, tx_hash, spec, snap)
    else:
        assert tx_hash not in snap.raw_verbose["pending"]
        assert tx_hash not in snap.raw_verbose["proposed"]
        _assert_detail_unknown_zeros(snap.details[tx_hash], tx_hash)
        if spec.status == "committed":
            block_hash = snap.tx_views[tx_hash]["tx_status"]["block_hash"]
            asserter.assert_inv_chain_02_block_cycles(block_hash)
    return snap


# ---------------------------------------------------------------------------
# 5. Multi-View Domain Reconciler Class (`tx-pool.md` Section 2.2)
# ---------------------------------------------------------------------------


class TxPoolAsserter:
    """Domain 2 multi-view reconciler verifying `INV-POOL-01..09` & `INV-CHAIN-01..02`."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self, watch_hashes: Sequence[str] = ()) -> PoolSnapshot:
        """Capture consistent multi-RPC snapshot via `RPCClient`."""
        tip_header = self.rpc.get_tip_header()
        pool_info = self.rpc.tx_pool_info()
        raw_ids = self.rpc.get_raw_tx_pool(False)
        raw_verbose = self.rpc.get_raw_tx_pool(True)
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

        pending_ids = set(ids["pending"])
        proposed_ids = set(ids["proposed"])
        assert len(pending_ids) == len(
            ids["pending"]
        ), "Duplicate hashes in ids.pending"
        assert len(proposed_ids) == len(
            ids["proposed"]
        ), "Duplicate hashes in ids.proposed"
        assert pending_ids == set(
            verbose["pending"].keys()
        ), "pending ids vs verbose keys"
        assert proposed_ids == set(
            verbose["proposed"].keys()
        ), "proposed ids vs verbose keys"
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
        ), f"total_tx_size mismatch: info={int(info['total_tx_size'], 16)}, sum={sum_size}"
        assert int(info["total_tx_cycles"], 16) == sum_cycles, (
            f"total_tx_cycles mismatch: info={int(info['total_tx_cycles'], 16)}, "
            f"sum={sum_cycles}"
        )
        assert int(info["last_txs_updated_at"], 16) == max_ts, (
            f"last_txs_updated_at mismatch: info={int(info['last_txs_updated_at'], 16)}, "
            f"max={max_ts}"
        )

        if not opts.allow_reorg_oversize:
            for entry in all_entries:
                assert (
                    int(entry["size"], 16) <= TX_SIZE_LIMIT
                ), f"In-pool entry exceeds TX_SIZE_LIMIT: {entry}"
        if opts.check_tip_sync:
            assert info["tip_hash"] == snap.tip_header["hash"]
            assert info["tip_number"] == snap.tip_header["number"]

    def assert_inv_pool_02_views(
        self, snap: PoolSnapshot, specs: Sequence[TxOracleSpec]
    ) -> None:
        """Verify `INV-POOL-02`: `get_transaction` <-> `raw_tx_pool` <-> `detail_info`."""
        in_pool = set(snap.raw_verbose["pending"]) | set(snap.raw_verbose["proposed"])
        for tx_hash in in_pool:
            tx_view = assert_tx_schema(snap.tx_views[tx_hash])
            detail = assert_pool_tx_detail_schema(snap.details[tx_hash])
            if tx_hash in snap.raw_verbose["pending"]:
                entry = snap.raw_verbose["pending"][tx_hash]
                assert detail["entry_status"] in ("pending", "gap")
                assert tx_view["tx_status"]["status"] == "pending"
            else:
                entry = snap.raw_verbose["proposed"][tx_hash]
                assert detail["entry_status"] == "proposed"
                assert tx_view["tx_status"]["status"] == "proposed"
            assert (
                entry["timestamp"]
                == detail["timestamp"]
                == tx_view["time_added_to_pool"]
            )
            assert entry["fee"] == tx_view["fee"]
            assert entry["cycles"] == tx_view["cycles"]

        for tx_hash, detail in snap.details.items():
            if tx_hash not in in_pool:
                _assert_detail_unknown_zeros(detail, tx_hash)

        all_entries = {**snap.raw_verbose["pending"], **snap.raw_verbose["proposed"]}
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
        """Verify `INV-POOL-03`: exact `min_replace_fee` formula & null rules."""
        spec_by_hash = {spec.tx_hash: spec for spec in specs}
        in_pool = set(snap.raw_verbose["pending"]) | set(snap.raw_verbose["proposed"])
        for tx_hash in in_pool:
            detail = snap.details[tx_hash]
            spec = spec_by_hash.get(tx_hash)
            expected = ExpectedTxState(
                status=detail["entry_status"],
                descendant_hashes=spec.descendant_hashes if spec else (),
            )
            _assert_rbf_fee_match(snap, tx_hash, expected, detail)

    def assert_inv_pool_05_reject_boundary(
        self,
        tx_hash: str,
        expect_recorded: bool,
        expect_type: Optional[str] = None,
    ) -> None:
        """Verify `INV-POOL-05`: `recent_reject` recorded vs non-recorded unknown boundary."""
        expected = ExpectedTxState(
            status="rejected" if expect_recorded else "unknown",
            reject_type=expect_type if expect_recorded else None,
        )
        assert_tx_verbosity_triplet(self.rpc, tx_hash, expected, only_committed=False)
        detail = self.rpc.get_pool_tx_detail_info(tx_hash)
        _assert_detail_unknown_zeros(detail, tx_hash)

    def assert_inv_pool_06_07_ancestors_and_rank(
        self, snap: PoolSnapshot, opts: ReconcileOptions
    ) -> None:
        """Verify `INV-POOL-06` (off-by-1, 1-based rank, sort order) & `INV-POOL-07`."""
        info_pending = int(snap.pool_info["pending"], 16)
        info_proposed = int(snap.pool_info["proposed"], 16)

        for bucket in ("pending", "proposed"):
            ordered = snap.raw_ids[bucket]
            for idx, tx_hash in enumerate(ordered):
                entry = snap.raw_verbose[bucket][tx_hash]
                detail = assert_pool_tx_detail_schema(snap.details[tx_hash])
                assert int(detail["pending_count"], 16) == info_pending
                assert int(detail["proposed_count"], 16) == info_proposed
                expected_rank = idx + 1 if bucket == "pending" else 0
                _assert_entry_ancestors_and_score(tx_hash, entry, detail, expected_rank)

            if opts.check_sort_order:
                for idx in range(len(ordered) - 1):
                    key_a = snap.details[ordered[idx]]["score_sortkey"]
                    key_b = snap.details[ordered[idx + 1]]["score_sortkey"]
                    assert compare_sort_keys(key_a, key_b) >= 0, (
                        f"INV-POOL-06 descending sort violated in {bucket} at {idx}: "
                        f"{key_a} < {key_b}"
                    )

    def assert_inv_chain_02_block_cycles(self, block_hash: str) -> None:
        """Verify `INV-CHAIN-01/02`: `get_block(with_cycles=True)` <-> `get_transaction`."""
        block_with_cycles = self.rpc.get_block(block_hash, "0x2", True)
        block = block_with_cycles["block"]
        cycles_list = block_with_cycles["cycles"]
        block_num_hex = block["header"]["number"]
        block_num = int(block_num_hex, 16)
        assert self.rpc.get_block_hash(block_num_hex) == block_hash

        for tx_idx, tx_obj in enumerate(block["transactions"]):
            tx_hash = tx_obj["hash"]
            resp = assert_tx_schema(self.rpc.get_transaction(tx_hash, "0x2", False))
            assert resp["tx_status"]["status"] == "committed"
            assert resp["tx_status"]["block_hash"] == block_hash
            assert resp["tx_status"]["block_number"] == block_num_hex
            assert int(resp["tx_status"]["tx_index"], 16) == tx_idx
            assert resp["transaction"] == tx_obj
            if tx_idx == 0 or block_num == 0:
                assert resp["cycles"] is None
            else:
                assert resp["cycles"] == cycles_list[tx_idx - 1]
