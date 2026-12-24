# pylint: disable=too-many-lines
"""Domain 1 (CHAIN) multi-view reconciler & independent math/crypto oracles.

Implements cross-RPC black-box reconciliation for `INV-CHAIN-01` .. `INV-CHAIN-14`
with zero circular self-verification. Reuses wire validators from
`framework.tx_pool_asserter` and crypto/Molecule primitives from
`framework.helper.chain_builder` & `framework.helper.tx_pool_builder`.
Adheres strictly to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from dataclasses import dataclass
import re
import struct
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from framework.helper.chain_builder import (
    DAO_AR_SCALE,
    DaoFieldStats,
    HEADER_MOLECULE_BYTES,
    SHANNON_PER_CKB,
    ZERO_H256,
    calc_block_filter_hash,
    calc_cbmt_root,
    calc_dao_maximum_withdraw_oracle,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_transactions_root,
    calc_witness_hash,
    ckb_blake2b_hex,
    collect_block_filter_script_hashes,
    decode_gcs_filter,
    gcs_contains,
    occupied_capacity,
    pack_block,
    pack_dao_field,
    pack_header,
    proposal_short_id,
    reconstruct_cbmt_root,
    unpack_block,
    unpack_dao_field,
    unpack_epoch_number_with_fraction,
    unpack_header_208b,
)
from framework.tx_pool_asserter import (
    assert_raw_tx_pool_schema,
    assert_transaction_view_schema,
    assert_tx_schema,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
)

U32_MAX = (1 << 32) - 1
U64_MAX = (1 << 64) - 1
U256_MAX = (1 << 256) - 1
SHANNONS_PER_BYTE = SHANNON_PER_CKB

_WIRE_PROPOSAL_SHORT_ID_RE = re.compile(r"\A0x[0-9a-f]{20}\Z")

HEADER_RAW_KEYS = frozenset(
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
    )
)
HEADER_VIEW_KEYS = HEADER_RAW_KEYS | {"hash"}
OUT_POINT_KEYS = frozenset(("tx_hash", "index"))
CELL_DEP_KEYS = frozenset(("out_point", "dep_type"))
VALID_DEP_TYPES = frozenset(("code", "dep_group"))
CELL_INPUT_KEYS = frozenset(("previous_output", "since"))
TX_RAW_KEYS = frozenset(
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
TX_VIEW_KEYS = TX_RAW_KEYS | {"hash"}
CELLBASE_TEMPLATE_KEYS = frozenset(("hash", "cycles", "data"))
TX_TEMPLATE_KEYS = frozenset(("hash", "required", "cycles", "depends", "data"))
UNCLE_TEMPLATE_KEYS = frozenset(("hash", "required", "proposals", "header"))
UNCLE_BLOCK_VIEW_KEYS = frozenset(("header", "proposals"))
BLOCK_VIEW_BASE_KEYS = frozenset(("header", "uncles", "transactions", "proposals"))
BLOCK_VIEW_V1_KEYS = BLOCK_VIEW_BASE_KEYS | {"extension"}
BLOCK_WITH_CYCLES_KEYS = frozenset(("block", "cycles"))
BLOCK_FILTER_KEYS = frozenset(("data", "hash"))
LIVE_CELL_KEYS = frozenset(("status", "cell", "block_hash"))
VALID_LIVE_CELL_STATUSES = frozenset(("live", "unknown"))
CELL_INFO_KEYS = frozenset(("output", "data"))
CELL_OUTPUT_KEYS = frozenset(("capacity", "lock", "type"))
CELL_DATA_KEYS = frozenset(("content", "hash"))
SCRIPT_KEYS = frozenset(("code_hash", "hash_type", "args"))
MERKLE_PROOF_KEYS = frozenset(("indices", "lemmas"))
TX_PROOF_KEYS = frozenset(("block_hash", "witnesses_root", "proof"))
TX_AND_WITNESS_PROOF_KEYS = frozenset(
    ("block_hash", "transactions_proof", "witnesses_proof")
)
ECONOMIC_STATE_KEYS = frozenset(("issuance", "miner_reward", "txs_fee", "finalized_at"))
BLOCK_ISSUANCE_KEYS = frozenset(("primary", "secondary"))
MINER_REWARD_KEYS = frozenset(("primary", "secondary", "committed", "proposal"))
EPOCH_VIEW_KEYS = frozenset(("number", "start_number", "length", "compact_target"))
BLOCKCHAIN_INFO_KEYS = frozenset(
    (
        "chain",
        "median_time",
        "epoch",
        "difficulty",
        "is_initial_block_download",
        "alerts",
    )
)
CONSENSUS_KEYS = frozenset(
    (
        "id",
        "genesis_hash",
        "dao_type_hash",
        "secp256k1_blake160_sighash_all_type_hash",
        "secp256k1_blake160_multisig_all_type_hash",
        "initial_primary_epoch_reward",
        "secondary_epoch_reward",
        "max_uncles_num",
        "orphan_rate_target",
        "epoch_duration_target",
        "tx_proposal_window",
        "proposer_reward_ratio",
        "cellbase_maturity",
        "median_time_block_count",
        "max_block_cycles",
        "max_block_bytes",
        "block_version",
        "tx_version",
        "type_id_code_hash",
        "max_block_proposals_limit",
        "primary_epoch_reward_halving_interval",
        "permanent_difficulty_in_dummy",
        "hardfork_features",
        "softforks",
    )
)
DEPLOYMENTS_INFO_KEYS = frozenset(("hash", "epoch", "deployments"))
DEPLOYMENT_ENTRY_KEYS = frozenset(
    (
        "bit",
        "start",
        "timeout",
        "min_activation_epoch",
        "period",
        "threshold",
        "since",
        "state",
    )
)
VALID_DEPLOYMENT_STATES = frozenset(
    ("defined", "started", "locked_in", "active", "failed")
)
RFC0043_FIELDS = frozenset(
    ("bit", "start", "timeout", "min_activation_epoch", "period", "threshold")
)
BLOCK_TEMPLATE_KEYS = frozenset(
    (
        "version",
        "compact_target",
        "current_time",
        "number",
        "epoch",
        "parent_hash",
        "cycles_limit",
        "bytes_limit",
        "uncles_count_limit",
        "uncles",
        "transactions",
        "proposals",
        "cellbase",
        "work_id",
        "dao",
        "extension",
    )
)

__all__ = [
    "BLOCKCHAIN_INFO_KEYS",
    "BLOCK_FILTER_KEYS",
    "BLOCK_TEMPLATE_KEYS",
    "BLOCK_VIEW_BASE_KEYS",
    "BLOCK_VIEW_V1_KEYS",
    "BLOCK_WITH_CYCLES_KEYS",
    "CONSENSUS_KEYS",
    "ChainAsserter",
    "ChainReconcileOptions",
    "ChainSnapshot",
    "DAO_AR_SCALE",
    "DEPLOYMENTS_INFO_KEYS",
    "DEPLOYMENT_ENTRY_KEYS",
    "DaoFieldStats",
    "ECONOMIC_STATE_KEYS",
    "EPOCH_VIEW_KEYS",
    "EconomicOracleInputs",
    "HEADER_MOLECULE_BYTES",
    "HEADER_VIEW_KEYS",
    "LIVE_CELL_KEYS",
    "MERKLE_PROOF_KEYS",
    "SHANNONS_PER_BYTE",
    "TX_AND_WITNESS_PROOF_KEYS",
    "TX_PROOF_KEYS",
    "VALID_DEPLOYMENT_STATES",
    "VALID_LIVE_CELL_STATUSES",
    "assert_block_filter_schema",
    "assert_block_template_schema",
    "assert_block_view_schema",
    "assert_block_with_cycles_schema",
    "assert_blockchain_info_schema",
    "assert_consensus_schema",
    "assert_deployments_info_schema",
    "assert_economic_state_schema",
    "assert_epoch_view_schema",
    "assert_header_schema",
    "assert_header_view_schema",
    "assert_live_cell_schema",
    "assert_merkle_proof_schema",
    "assert_transaction_deep_schema",
    "assert_transaction_proof_schema",
    "assert_tx_and_witness_proof_schema",
    "assert_uncle_block_view_schema",
    "assert_wire_bool",
    "assert_wire_h256",
    "assert_wire_hex_bytes",
    "assert_wire_hex_uint",
    "assert_wire_int",
    "assert_wire_proposal_short_id",
    "assert_wire_u256",
    "assert_wire_uint128",
    "calc_block_filter_hash",
    "calc_cbmt_root",
    "calc_dao_maximum_withdraw_oracle",
    "calc_economic_state_oracle",
    "calc_epoch_block_primary_reward",
    "calc_epoch_block_secondary_issuance",
    "calc_median_timestamp",
    "compact_to_difficulty",
    "difficulty_to_compact",
    "reconstruct_cbmt_root",
    "unpack_dao_field",
    "unpack_epoch_number_with_fraction",
]


# ---------------------------------------------------------------------------
# 1. Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainSnapshot:  # pylint: disable=too-many-instance-attributes
    """Point-in-time multi-RPC snapshot of canonical chain state."""

    tip_number: int
    tip_header: Dict[str, Any]
    tip_hash_by_num: str
    current_epoch: Dict[str, Any]
    blockchain_info: Dict[str, Any]
    deployments_info: Dict[str, Any]
    consensus: Dict[str, Any]
    tip_median_time: Optional[int]
    tip_filter: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class ChainReconcileOptions:
    """Controls optional checks in `ChainAsserter.assert_all` (keeps <= 5 args)."""

    check_filter_chain: bool = True
    check_molecule_v0: bool = True
    check_epoch_linear: bool = True
    check_median_window: bool = True
    sample_heights: Tuple[int, ...] = ()


@dataclass(frozen=True)
class EconomicOracleInputs:
    """Independent inputs to recompute `INV-CHAIN-08` `get_block_economic_state`."""

    block_number: int
    block_tx_fees: Tuple[int, ...]
    earliest_proposed_tx_fees: Tuple[int, ...]
    parent_dao: DaoFieldStats
    epoch_primary_reward: int
    epoch_secondary_issuance: int
    proposer_ratio: Tuple[int, int] = (4, 10)


# ---------------------------------------------------------------------------
# 2. Pure Wire Validators & Math Oracles
# ---------------------------------------------------------------------------


def assert_wire_uint128(value: Any, field_name: str) -> int:
    """Validate strict CKB `Uint128` wire encoding."""
    return assert_wire_hex_uint(value, field_name, max_bits=128)


def assert_wire_u256(value: Any, field_name: str) -> int:
    """Validate strict CKB `U256` wire encoding."""
    return assert_wire_hex_uint(value, field_name, max_bits=256)


def assert_wire_proposal_short_id(value: Any, field_name: str) -> str:
    """Validate strict 10-byte lowercase `ProposalShortId` (`\\A0x[0-9a-f]{20}\\Z`)."""
    assert isinstance(value, str) and _WIRE_PROPOSAL_SHORT_ID_RE.fullmatch(
        value
    ), f"{field_name}: invalid ProposalShortId: {value!r}"
    return value


def assert_wire_bool(value: Any, field_name: str) -> bool:
    """Validate strict JSON boolean."""
    assert isinstance(value, bool), f"{field_name}: expected bool, got {value!r}"
    return value


def assert_wire_int(
    value: Any, field_name: str, min_val: int = 0, max_val: Optional[int] = None
) -> int:
    """Validate strict bare JSON integer (rejecting `bool`)."""
    assert isinstance(value, int) and not isinstance(
        value, bool
    ), f"{field_name}: expected int, got {value!r}"
    assert value >= min_val, f"{field_name}: {value} < {min_val}"
    if max_val is not None:
        assert value <= max_val, f"{field_name}: {value} > {max_val}"
    return value


def compact_to_difficulty(compact_target: int) -> int:
    """Independent CKB `compact_to_difficulty` (`INV-CHAIN-11`)."""
    exponent = compact_target >> 24
    mantissa = compact_target & 0x00FFFFFF
    if exponent <= 3:
        target = mantissa >> (8 * (3 - exponent))
    else:
        target = mantissa << (8 * (exponent - 3))
    if target <= 1:
        return U256_MAX
    return (1 << 256) // target


def difficulty_to_compact(difficulty: int) -> int:
    """Independent CKB `difficulty_to_compact` inverse oracle."""
    if difficulty <= 0:
        raise ValueError(f"difficulty must be > 0, got {difficulty}")
    target = (1 << 256) // difficulty
    if target == 0:
        return 0
    bits = target.bit_length()
    exponent = (bits + 7) // 8
    if exponent <= 3:
        mantissa = target << (8 * (3 - exponent))
    else:
        mantissa = target >> (8 * (exponent - 3))
    return (exponent << 24) | (mantissa & 0x00FFFFFF)


def calc_median_timestamp(timestamps: Sequence[int]) -> int:
    """Independent `INV-CHAIN-12` median = `sorted(ts)[len >> 1]` (upper-middle)."""
    assert timestamps, "timestamps must be non-empty"
    ordered = sorted(timestamps)
    return ordered[len(ordered) >> 1]


def calc_epoch_block_primary_reward(
    initial_primary_epoch_reward: int,
    halving_interval: int,
    epoch_info: Tuple[int, int, int],
) -> int:
    """Compute exact `epoch_ext.block_reward(N)` (`epoch_num, length, idx_in_epoch`)."""
    epoch_num, epoch_len, idx_in_epoch = epoch_info
    assert epoch_len > 0, f"epoch_len must be > 0, got {epoch_len}"
    assert idx_in_epoch >= 0, f"idx_in_epoch must be >= 0, got {idx_in_epoch}"
    halvings = epoch_num // halving_interval if halving_interval > 0 else 0
    epoch_reward = 0 if halvings >= 64 else (initial_primary_epoch_reward >> halvings)
    base, rem = divmod(epoch_reward, epoch_len)
    return base + (1 if idx_in_epoch < rem else 0)


def calc_epoch_block_secondary_issuance(
    secondary_epoch_reward: int, epoch_len: int, idx_in_epoch: int
) -> int:
    """Compute exact `epoch_ext.secondary_block_issuance(N, secondary_epoch_reward)`."""
    assert epoch_len > 0, f"epoch_len must be > 0, got {epoch_len}"
    assert idx_in_epoch >= 0, f"idx_in_epoch must be >= 0, got {idx_in_epoch}"
    base, rem = divmod(secondary_epoch_reward, epoch_len)
    return base + (1 if idx_in_epoch < rem else 0)


def calc_economic_state_oracle(inp: EconomicOracleInputs) -> Dict[str, int]:
    """Independent `INV-CHAIN-08` per-tx 40/60 rounding & secondary reward oracle."""
    numer, denom = inp.proposer_ratio
    assert denom > 0, f"proposer_ratio.denom must be > 0, got {denom}"
    assert (
        inp.parent_dao.c_total > 0
    ), f"parent_dao.c_total must be > 0, got {inp.parent_dao.c_total}"
    committed = sum(fee - (fee * numer) // denom for fee in inp.block_tx_fees)
    proposal = sum((fee * numer) // denom for fee in inp.earliest_proposed_tx_fees)
    secondary_miner = (
        inp.epoch_secondary_issuance * inp.parent_dao.u_occupied
    ) // inp.parent_dao.c_total
    return {
        "primary": inp.epoch_primary_reward,
        "secondary": secondary_miner,
        "committed": committed,
        "proposal": proposal,
        "txs_fee": sum(inp.block_tx_fees),
        "total_cellbase": (
            inp.epoch_primary_reward + secondary_miner + committed + proposal
        ),
    }


# ---------------------------------------------------------------------------
# 3. Strict Schema Validators (All errors raise AssertionError)
# ---------------------------------------------------------------------------


def _assert_script_schema(script: Any, label: str) -> Dict[str, str]:
    assert isinstance(script, dict), f"{label} must be dict: {script!r}"
    assert (
        set(script.keys()) == SCRIPT_KEYS
    ), f"{label} keys mismatch: {sorted(script.keys())}"
    assert_wire_h256(script["code_hash"], f"{label}.code_hash")
    hash_type = script["hash_type"]
    assert isinstance(hash_type, str) and hash_type in (
        "data",
        "type",
        "data1",
        "data2",
    ), f"{label}.hash_type invalid: {hash_type!r}"
    assert_wire_hex_bytes(script["args"], f"{label}.args")
    return script


def _assert_rational_schema(obj: Any, label: str) -> Tuple[int, int]:
    assert isinstance(obj, dict) and set(obj.keys()) == {
        "numer",
        "denom",
    }, f"{label} must be Rational {{numer, denom}}: {obj!r}"
    numer = assert_wire_u256(obj["numer"], f"{label}.numer")
    denom = assert_wire_u256(obj["denom"], f"{label}.denom")
    assert denom > 0, f"{label}.denom must be > 0"
    return numer, denom


def _assert_out_point_schema(obj: Any, label: str) -> Tuple[str, int]:
    assert isinstance(obj, dict), f"{label} must be dict: {obj!r}"
    assert (
        set(obj.keys()) == OUT_POINT_KEYS
    ), f"{label} keys mismatch: {sorted(obj.keys())}"
    tx_h = assert_wire_h256(obj["tx_hash"], f"{label}.tx_hash")
    idx = assert_wire_hex_uint(obj["index"], f"{label}.index", max_bits=32)
    return tx_h, idx


def _assert_cell_output_schema(output: Any, label: str) -> Dict[str, Any]:
    assert isinstance(output, dict), f"{label} must be dict: {output!r}"
    assert (
        set(output.keys()) == CELL_OUTPUT_KEYS
    ), f"{label} keys mismatch: {sorted(output.keys())}"
    assert_wire_hex_uint(output["capacity"], f"{label}.capacity")
    _assert_script_schema(output["lock"], f"{label}.lock")
    if output["type"] is not None:
        _assert_script_schema(output["type"], f"{label}.type")
    return output


def assert_transaction_deep_schema(
    tx_obj: Any,
    require_hash: bool = True,
    label: str = "tx",
) -> Dict[str, Any]:
    """Recursively validate every nested field of CKB `Transaction`/`TransactionView`."""
    assert isinstance(tx_obj, dict), f"{label} must be dict: {tx_obj!r}"
    expected_keys = TX_VIEW_KEYS if require_hash else TX_RAW_KEYS
    assert (
        set(tx_obj.keys()) == expected_keys
    ), f"{label} keys mismatch: {sorted(tx_obj.keys())}"
    if require_hash:
        assert_transaction_view_schema(tx_obj)
    else:
        assert_wire_hex_uint(tx_obj["version"], f"{label}.version", max_bits=32)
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
            ), f"{label}.{list_key} must be list: {tx_obj[list_key]!r}"
        assert len(tx_obj["outputs"]) == len(
            tx_obj["outputs_data"]
        ), f"{label}: outputs/outputs_data length mismatch"

    for idx, dep in enumerate(tx_obj["cell_deps"]):
        assert (
            isinstance(dep, dict) and set(dep.keys()) == CELL_DEP_KEYS
        ), f"{label}.cell_deps[{idx}] invalid: {dep!r}"
        _assert_out_point_schema(
            dep["out_point"], f"{label}.cell_deps[{idx}].out_point"
        )
        dep_type = dep["dep_type"]
        assert (
            isinstance(dep_type, str) and dep_type in VALID_DEP_TYPES
        ), f"{label}.cell_deps[{idx}].dep_type invalid: {dep_type!r}"
    for idx, hdr_dep in enumerate(tx_obj["header_deps"]):
        assert_wire_h256(hdr_dep, f"{label}.header_deps[{idx}]")
    for idx, inp in enumerate(tx_obj["inputs"]):
        assert (
            isinstance(inp, dict) and set(inp.keys()) == CELL_INPUT_KEYS
        ), f"{label}.inputs[{idx}] invalid: {inp!r}"
        _assert_out_point_schema(
            inp["previous_output"], f"{label}.inputs[{idx}].previous_output"
        )
        assert_wire_hex_uint(inp["since"], f"{label}.inputs[{idx}].since")
    for idx, out in enumerate(tx_obj["outputs"]):
        _assert_cell_output_schema(out, f"{label}.outputs[{idx}]")
    for idx, data_hex in enumerate(tx_obj["outputs_data"]):
        assert_wire_hex_bytes(data_hex, f"{label}.outputs_data[{idx}]")
    for idx, wit_hex in enumerate(tx_obj["witnesses"]):
        assert_wire_hex_bytes(wit_hex, f"{label}.witnesses[{idx}]")
    return tx_obj


def assert_header_schema(
    header: Any,
    require_hash: bool = True,
    expected_hash: Optional[str] = None,
    verify_hash: bool = False,
) -> Dict[str, Any]:
    """Validate CKB `Header` (11 keys) or `HeaderView` (12 keys) strictly."""
    assert isinstance(header, dict), f"Header must be dict: {header!r}"
    expected_keys = HEADER_VIEW_KEYS if require_hash else HEADER_RAW_KEYS
    assert (
        set(header.keys()) == expected_keys
    ), f"HeaderView keys mismatch: {sorted(header.keys())}"
    assert_wire_hex_uint(header["version"], "header.version", max_bits=32)
    assert_wire_hex_uint(header["compact_target"], "header.compact_target", max_bits=32)
    assert_wire_hex_uint(header["timestamp"], "header.timestamp")
    assert_wire_hex_uint(header["number"], "header.number")
    assert_wire_hex_uint(header["epoch"], "header.epoch")
    h_fields = (
        "parent_hash",
        "transactions_root",
        "proposals_hash",
        "extra_hash",
        "dao",
    )
    if require_hash:
        h_fields = (*h_fields, "hash")
    for h_field in h_fields:
        assert_wire_h256(header[h_field], f"header.{h_field}")
    assert_wire_uint128(header["nonce"], "header.nonce")
    if verify_hash:
        assert require_hash, "verify_hash requires require_hash=True"
        recomputed = calc_header_hash(header)
        assert header["hash"] == recomputed, (
            f"HeaderView Molecule Blake2b digest mismatch: "
            f"reported={header['hash']} != recomputed={recomputed}"
        )
    if expected_hash is not None:
        assert require_hash, "expected_hash requires require_hash=True"
        assert (
            header["hash"] == expected_hash.lower()
        ), f"HeaderView hash mismatch: {header['hash']} != {expected_hash.lower()}"
    return header


def assert_header_view_schema(
    header: Any,
    expected_hash: Optional[str] = None,
    verify_hash: bool = False,
) -> Dict[str, Any]:
    """Validate CKB `HeaderView` exact 12 keys and strict wire encodings."""
    return assert_header_schema(
        header,
        require_hash=True,
        expected_hash=expected_hash,
        verify_hash=verify_hash,
    )


def assert_uncle_block_view_schema(uncle: Any) -> Dict[str, Any]:
    """Validate `UncleBlockView` exact 2 keys (`header`, `proposals`)."""
    assert isinstance(uncle, dict), f"UncleBlockView must be dict: {uncle!r}"
    assert (
        set(uncle.keys()) == UNCLE_BLOCK_VIEW_KEYS
    ), f"UncleBlockView keys mismatch: {sorted(uncle.keys())}"
    assert_header_view_schema(uncle["header"])
    props = uncle["proposals"]
    assert isinstance(props, list), f"uncle.proposals must be list: {props!r}"
    for pid in props:
        assert_wire_proposal_short_id(pid, "uncle.proposals[]")
    return uncle


def assert_block_view_schema(
    block: Any,
    expected_hash: Optional[str] = None,
    verify_header_hash: bool = True,
) -> Dict[str, Any]:
    """Validate `BlockView` (4 keys without extension, or 5 keys with extension)."""
    assert isinstance(block, dict), f"BlockView must be dict: {block!r}"
    keys = set(block.keys())
    assert keys in (
        BLOCK_VIEW_BASE_KEYS,
        BLOCK_VIEW_V1_KEYS,
    ), f"BlockView keys mismatch: {sorted(keys)}"
    assert_header_view_schema(
        block["header"],
        expected_hash=expected_hash,
        verify_hash=verify_header_hash,
    )
    assert isinstance(block["uncles"], list), "block.uncles must be list"
    for uncle in block["uncles"]:
        assert_uncle_block_view_schema(uncle)
    txs = block["transactions"]
    assert isinstance(txs, list) and txs, "block.transactions must be non-empty list"
    for tx_idx, tx_obj in enumerate(txs):
        assert_transaction_deep_schema(
            tx_obj, require_hash=True, label=f"block.transactions[{tx_idx}]"
        )
    props = block["proposals"]
    assert isinstance(props, list), "block.proposals must be list"
    for pid in props:
        assert_wire_proposal_short_id(pid, "block.proposals[]")
    if "extension" in block:
        assert_wire_hex_bytes(block["extension"], "block.extension")
    return block


def assert_block_with_cycles_schema(resp: Any) -> Dict[str, Any]:
    """Validate `BlockWithCyclesResponse` exact 2 keys (`block`, `cycles`)."""
    assert isinstance(resp, dict), f"BlockWithCycles must be dict: {resp!r}"
    assert (
        set(resp.keys()) == BLOCK_WITH_CYCLES_KEYS
    ), f"BlockWithCycles keys mismatch: {sorted(resp.keys())}"
    blk = resp["block"]
    if isinstance(blk, dict):
        assert_block_view_schema(blk)
    elif isinstance(blk, str):
        assert_wire_hex_bytes(blk, "block_with_cycles.block")
    else:
        raise AssertionError(f"Invalid block_with_cycles.block type: {blk!r}")
    cycles = resp["cycles"]
    if cycles is not None:
        assert isinstance(cycles, list), f"cycles must be list or None: {cycles!r}"
        for cyc in cycles:
            assert_wire_hex_uint(cyc, "block_with_cycles.cycles[]")
    return resp


def assert_block_filter_schema(flt: Any) -> Dict[str, Any]:
    """Validate `BlockFilter` exact 2 keys (`data`, `hash`)."""
    assert isinstance(flt, dict), f"BlockFilter must be dict: {flt!r}"
    assert (
        set(flt.keys()) == BLOCK_FILTER_KEYS
    ), f"BlockFilter keys mismatch: {sorted(flt.keys())}"
    assert_wire_hex_bytes(flt["data"], "block_filter.data")
    assert_wire_h256(flt["hash"], "block_filter.hash")
    return flt


def assert_live_cell_schema(resp: Any) -> Dict[str, Any]:
    """Validate `CellWithStatus` exact 3 keys (`status`, `cell`, `block_hash`)."""
    assert isinstance(resp, dict), f"CellWithStatus must be dict: {resp!r}"
    assert (
        set(resp.keys()) == LIVE_CELL_KEYS
    ), f"CellWithStatus keys mismatch: {sorted(resp.keys())}"
    status = resp["status"]
    assert (
        isinstance(status, str) and status in VALID_LIVE_CELL_STATUSES
    ), f"Invalid CellWithStatus.status (must be live/unknown): {status!r}"
    if status == "unknown":
        assert resp["cell"] is None, f"unknown cell must be None: {resp!r}"
        assert resp["block_hash"] is None, f"unknown block_hash must be None: {resp!r}"
        return resp
    if resp["block_hash"] is not None:
        assert_wire_h256(resp["block_hash"], "live_cell.block_hash")
    cell = resp["cell"]
    assert (
        isinstance(cell, dict) and set(cell.keys()) == CELL_INFO_KEYS
    ), f"live_cell.cell invalid: {cell!r}"
    output = cell["output"]
    assert (
        isinstance(output, dict) and set(output.keys()) == CELL_OUTPUT_KEYS
    ), f"live_cell.cell.output invalid: {output!r}"
    assert_wire_hex_uint(output["capacity"], "live_cell.output.capacity")
    _assert_script_schema(output["lock"], "live_cell.output.lock")
    if output["type"] is not None:
        _assert_script_schema(output["type"], "live_cell.output.type")
    data = cell["data"]
    if data is not None:
        assert (
            isinstance(data, dict) and set(data.keys()) == CELL_DATA_KEYS
        ), f"live_cell.cell.data invalid: {data!r}"
        assert_wire_hex_bytes(data["content"], "live_cell.data.content")
        assert_wire_h256(data["hash"], "live_cell.data.hash")
    return resp


def assert_merkle_proof_schema(proof: Any, label: str = "proof") -> Dict[str, Any]:
    """Validate `MerkleProof` exact 2 keys (`indices`, `lemmas`)."""
    assert isinstance(proof, dict), f"{label} must be dict: {proof!r}"
    assert (
        set(proof.keys()) == MERKLE_PROOF_KEYS
    ), f"{label} keys mismatch: {sorted(proof.keys())}"
    assert isinstance(proof["indices"], list), f"{label}.indices must be list"
    assert isinstance(proof["lemmas"], list), f"{label}.lemmas must be list"
    for idx in proof["indices"]:
        assert_wire_hex_uint(idx, f"{label}.indices[]", max_bits=32)
    for lemma in proof["lemmas"]:
        assert_wire_h256(lemma, f"{label}.lemmas[]")
    return proof


def assert_transaction_proof_schema(resp: Any) -> Dict[str, Any]:
    """Validate `TransactionProof` exact 3 keys (`block_hash`, `witnesses_root`, `proof`)."""
    assert isinstance(resp, dict), f"TransactionProof must be dict: {resp!r}"
    assert (
        set(resp.keys()) == TX_PROOF_KEYS
    ), f"TransactionProof keys mismatch: {sorted(resp.keys())}"
    assert_wire_h256(resp["block_hash"], "tx_proof.block_hash")
    assert_wire_h256(resp["witnesses_root"], "tx_proof.witnesses_root")
    assert_merkle_proof_schema(resp["proof"], "tx_proof.proof")
    return resp


def assert_tx_and_witness_proof_schema(resp: Any) -> Dict[str, Any]:
    """Validate `TransactionAndWitnessProof` exact 3 keys."""
    assert isinstance(resp, dict), f"TransactionAndWitnessProof must be dict: {resp!r}"
    assert (
        set(resp.keys()) == TX_AND_WITNESS_PROOF_KEYS
    ), f"TransactionAndWitnessProof keys mismatch: {sorted(resp.keys())}"
    assert_wire_h256(resp["block_hash"], "tx_w_proof.block_hash")
    assert_merkle_proof_schema(
        resp["transactions_proof"], "tx_w_proof.transactions_proof"
    )
    assert_merkle_proof_schema(resp["witnesses_proof"], "tx_w_proof.witnesses_proof")
    return resp


def assert_economic_state_schema(resp: Any) -> Dict[str, Any]:
    """Validate `BlockEconomicState` exact 4 top keys and nested objects."""
    assert isinstance(resp, dict), f"BlockEconomicState must be dict: {resp!r}"
    assert (
        set(resp.keys()) == ECONOMIC_STATE_KEYS
    ), f"BlockEconomicState keys mismatch: {sorted(resp.keys())}"
    issuance = resp["issuance"]
    assert (
        isinstance(issuance, dict) and set(issuance.keys()) == BLOCK_ISSUANCE_KEYS
    ), f"economic_state.issuance invalid: {issuance!r}"
    for key in BLOCK_ISSUANCE_KEYS:
        assert_wire_hex_uint(issuance[key], f"issuance.{key}")
    reward = resp["miner_reward"]
    assert (
        isinstance(reward, dict) and set(reward.keys()) == MINER_REWARD_KEYS
    ), f"economic_state.miner_reward invalid: {reward!r}"
    for key in MINER_REWARD_KEYS:
        assert_wire_hex_uint(reward[key], f"miner_reward.{key}")
    assert_wire_hex_uint(resp["txs_fee"], "economic_state.txs_fee")
    assert_wire_h256(resp["finalized_at"], "economic_state.finalized_at")
    return resp


def assert_epoch_view_schema(resp: Any) -> Dict[str, Any]:
    """Validate `EpochView` exact 4 keys."""
    assert isinstance(resp, dict), f"EpochView must be dict: {resp!r}"
    assert (
        set(resp.keys()) == EPOCH_VIEW_KEYS
    ), f"EpochView keys mismatch: {sorted(resp.keys())}"
    assert_wire_hex_uint(resp["number"], "epoch.number")
    assert_wire_hex_uint(resp["start_number"], "epoch.start_number")
    assert_wire_hex_uint(resp["length"], "epoch.length")
    assert_wire_hex_uint(resp["compact_target"], "epoch.compact_target", max_bits=32)
    return resp


def assert_blockchain_info_schema(resp: Any) -> Dict[str, Any]:
    """Validate `ChainInfo` (`get_blockchain_info`) exact 6 keys."""
    assert isinstance(resp, dict), f"ChainInfo must be dict: {resp!r}"
    assert (
        set(resp.keys()) == BLOCKCHAIN_INFO_KEYS
    ), f"ChainInfo keys mismatch: {sorted(resp.keys())}"
    assert (
        isinstance(resp["chain"], str) and resp["chain"]
    ), "chain must be non-empty str"
    assert_wire_hex_uint(resp["median_time"], "blockchain_info.median_time")
    assert_wire_hex_uint(resp["epoch"], "blockchain_info.epoch")
    assert_wire_u256(resp["difficulty"], "blockchain_info.difficulty")
    assert_wire_bool(
        resp["is_initial_block_download"], "blockchain_info.is_initial_block_download"
    )
    assert isinstance(resp["alerts"], list), "blockchain_info.alerts must be list"
    return resp


def _assert_softfork_entry(name: str, entry: Any) -> None:
    assert isinstance(entry, dict), f"softforks[{name}] must be dict: {entry!r}"
    status = entry.get("status")
    assert isinstance(status, str) and status in (
        "buried",
        "rfc0043",
    ), f"softforks[{name}].status invalid: {status!r}"
    if status == "buried":
        assert set(entry.keys()) == {"status", "active", "epoch"}
        assert_wire_bool(entry["active"], f"softforks[{name}].active")
        assert_wire_hex_uint(entry["epoch"], f"softforks[{name}].epoch")
        return
    assert set(entry.keys()) == {"status", "rfc0043"}
    rfc = entry["rfc0043"]
    assert (
        isinstance(rfc, dict) and set(rfc.keys()) == RFC0043_FIELDS
    ), f"softforks[{name}].rfc0043 invalid: {rfc!r}"
    assert_wire_int(rfc["bit"], f"softforks[{name}].bit", 0, 28)
    for k in ("start", "timeout", "min_activation_epoch", "period"):
        assert_wire_hex_uint(rfc[k], f"softforks[{name}].{k}")
    _assert_rational_schema(rfc["threshold"], f"softforks[{name}].threshold")


def assert_consensus_schema(resp: Any) -> Dict[str, Any]:
    """Validate `Consensus` (`get_consensus`) exact 24 keys and nested types."""
    assert isinstance(resp, dict), f"Consensus must be dict: {resp!r}"
    assert (
        set(resp.keys()) == CONSENSUS_KEYS
    ), f"Consensus keys mismatch: {sorted(resp.keys())}"
    assert isinstance(resp["id"], str) and resp["id"], "consensus.id must be non-empty"
    for h_key in ("genesis_hash", "dao_type_hash", "type_id_code_hash"):
        assert_wire_h256(resp[h_key], f"consensus.{h_key}")
    for opt_h in (
        "secp256k1_blake160_sighash_all_type_hash",
        "secp256k1_blake160_multisig_all_type_hash",
    ):
        if resp[opt_h] is not None:
            assert_wire_h256(resp[opt_h], f"consensus.{opt_h}")
    for u64_key in (
        "initial_primary_epoch_reward",
        "secondary_epoch_reward",
        "max_uncles_num",
        "epoch_duration_target",
        "cellbase_maturity",
        "median_time_block_count",
        "max_block_cycles",
        "max_block_bytes",
        "max_block_proposals_limit",
        "primary_epoch_reward_halving_interval",
    ):
        assert_wire_hex_uint(resp[u64_key], f"consensus.{u64_key}")
    assert_wire_hex_uint(resp["block_version"], "consensus.block_version", max_bits=32)
    assert_wire_hex_uint(resp["tx_version"], "consensus.tx_version", max_bits=32)
    _assert_rational_schema(resp["orphan_rate_target"], "consensus.orphan_rate_target")
    _assert_rational_schema(
        resp["proposer_reward_ratio"], "consensus.proposer_reward_ratio"
    )
    win = resp["tx_proposal_window"]
    assert isinstance(win, dict) and set(win.keys()) == {
        "closest",
        "farthest",
    }, f"tx_proposal_window invalid: {win!r}"
    assert_wire_hex_uint(win["closest"], "tx_proposal_window.closest")
    assert_wire_hex_uint(win["farthest"], "tx_proposal_window.farthest")
    assert_wire_bool(
        resp["permanent_difficulty_in_dummy"], "consensus.permanent_difficulty_in_dummy"
    )
    hfs = resp["hardfork_features"]
    assert (
        isinstance(hfs, list) and len(hfs) == 9
    ), f"hardfork_features must be 9-item list: {hfs!r}"
    for item in hfs:
        assert isinstance(item, dict) and set(item.keys()) == {"rfc", "epoch_number"}
        assert isinstance(item["rfc"], str) and item["rfc"]
        if item["epoch_number"] is not None:
            assert_wire_hex_uint(item["epoch_number"], "hardfork.epoch_number")
    softforks = resp["softforks"]
    assert isinstance(softforks, dict), f"softforks must be dict: {softforks!r}"
    for name, entry in softforks.items():
        assert isinstance(name, str)
        _assert_softfork_entry(name, entry)
    return resp


def assert_deployments_info_schema(resp: Any) -> Dict[str, Any]:
    """Validate `DeploymentsInfo` exact 3 keys and each 8-key `DeploymentInfo`."""
    assert isinstance(resp, dict), f"DeploymentsInfo must be dict: {resp!r}"
    assert (
        set(resp.keys()) == DEPLOYMENTS_INFO_KEYS
    ), f"DeploymentsInfo keys mismatch: {sorted(resp.keys())}"
    assert_wire_h256(resp["hash"], "deployments_info.hash")
    assert_wire_hex_uint(resp["epoch"], "deployments_info.epoch")
    depls = resp["deployments"]
    assert isinstance(depls, dict), f"deployments must be dict: {depls!r}"
    for name, item in depls.items():
        assert isinstance(name, str)
        assert (
            isinstance(item, dict) and set(item.keys()) == DEPLOYMENT_ENTRY_KEYS
        ), f"deployments[{name}] keys mismatch: {item!r}"
        assert_wire_int(item["bit"], f"deployments[{name}].bit", 0, 28)
        for u_key in ("start", "timeout", "min_activation_epoch", "period", "since"):
            assert_wire_hex_uint(item[u_key], f"deployments[{name}].{u_key}")
        _assert_rational_schema(item["threshold"], f"deployments[{name}].threshold")
        state = item["state"]
        assert (
            isinstance(state, str) and state in VALID_DEPLOYMENT_STATES
        ), f"deployments[{name}].state invalid: {state!r}"
    return resp


def _assert_template_entries_schema(resp: Dict[str, Any]) -> None:
    cellbase = resp["cellbase"]
    assert (
        isinstance(cellbase, dict) and set(cellbase.keys()) == CELLBASE_TEMPLATE_KEYS
    ), f"template.cellbase keys mismatch: {cellbase!r}"
    assert_wire_h256(cellbase["hash"], "template.cellbase.hash")
    if cellbase["cycles"] is not None:
        assert_wire_hex_uint(cellbase["cycles"], "template.cellbase.cycles")
    assert_transaction_deep_schema(
        cellbase["data"], require_hash=False, label="template.cellbase.data"
    )
    for tx_idx, entry in enumerate(resp["transactions"]):
        assert (
            isinstance(entry, dict) and set(entry.keys()) == TX_TEMPLATE_KEYS
        ), f"template.transactions[{tx_idx}] keys mismatch: {entry!r}"
        assert_wire_h256(entry["hash"], f"template.transactions[{tx_idx}].hash")
        assert_wire_bool(entry["required"], f"template.transactions[{tx_idx}].required")
        assert_wire_hex_uint(entry["cycles"], f"template.transactions[{tx_idx}].cycles")
        deps = entry["depends"]
        if deps is not None:
            assert isinstance(deps, list), f"template.tx[{tx_idx}].depends must be list"
            for dep_i, dep_val in enumerate(deps):
                assert_wire_hex_uint(dep_val, f"template.tx[{tx_idx}].depends[{dep_i}]")
        assert_transaction_deep_schema(
            entry["data"],
            require_hash=False,
            label=f"template.transactions[{tx_idx}].data",
        )
    for u_idx, uncle in enumerate(resp["uncles"]):
        assert (
            isinstance(uncle, dict) and set(uncle.keys()) == UNCLE_TEMPLATE_KEYS
        ), f"template.uncles[{u_idx}] keys mismatch: {uncle!r}"
        assert_wire_h256(uncle["hash"], f"template.uncles[{u_idx}].hash")
        assert_wire_bool(uncle["required"], f"template.uncles[{u_idx}].required")
        assert isinstance(
            uncle["proposals"], list
        ), "template.uncle.proposals must be list"
        for pid in uncle["proposals"]:
            assert_wire_proposal_short_id(pid, f"template.uncles[{u_idx}].proposals[]")
        assert_header_schema(uncle["header"], require_hash=False)


def assert_block_template_schema(resp: Any) -> Dict[str, Any]:
    """Validate `BlockTemplate` exact 16 keys and all nested entries."""
    assert isinstance(resp, dict), f"BlockTemplate must be dict: {resp!r}"
    assert (
        set(resp.keys()) == BLOCK_TEMPLATE_KEYS
    ), f"BlockTemplate keys mismatch: {sorted(resp.keys())}"
    assert_wire_hex_uint(resp["version"], "template.version", max_bits=32)
    assert_wire_hex_uint(resp["compact_target"], "template.compact_target", max_bits=32)
    for key in (
        "current_time",
        "number",
        "epoch",
        "cycles_limit",
        "bytes_limit",
        "uncles_count_limit",
        "work_id",
    ):
        assert_wire_hex_uint(resp[key], f"template.{key}")
    assert_wire_h256(resp["parent_hash"], "template.parent_hash")
    assert_wire_h256(resp["dao"], "template.dao")
    if resp["extension"] is not None:
        assert_wire_hex_bytes(resp["extension"], "template.extension")
    for list_key in ("uncles", "transactions", "proposals"):
        assert isinstance(resp[list_key], list), f"template.{list_key} must be list"
    for pid in resp["proposals"]:
        assert_wire_proposal_short_id(pid, "template.proposals[]")
    _assert_template_entries_schema(resp)
    return resp


# ---------------------------------------------------------------------------
# 4. Molecule Cross-Check Helpers
# ---------------------------------------------------------------------------


def _assert_header_v0_matches_v1(
    v0_hex: Any, v1_header: Dict[str, Any], label: str
) -> bytes:
    raw = assert_wire_hex_bytes(v0_hex, f"{label}.v0")
    assert (
        len(raw) == HEADER_MOLECULE_BYTES
    ), f"{label}: expected 208B struct Header, got {len(raw)}B"
    try:
        decoded = unpack_header_208b(raw, include_hash=True)
        repacked = pack_header(decoded)
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(f"{label}: invalid 208B Header molecule: {exc}") from exc
    assert repacked == raw, f"{label}: 208B Header round-trip mismatch"
    assert decoded == v1_header, f"{label}: decoded 208B Header != v1 HeaderView"
    assert (
        ckb_blake2b_hex(raw) == v1_header["hash"]
    ), f"{label}: blake2b_256(208B) != header.hash"
    return raw


def _assert_block_v0_matches_v2(
    v0_hex: Any, v2_block: Dict[str, Any], label: str
) -> bytes:
    raw = assert_wire_hex_bytes(v0_hex, f"{label}.v0")
    assert raw, f"{label}: empty Block v=0 bytes"
    try:
        decoded = unpack_block(raw, include_hashes=True)
        repacked = pack_block(decoded)
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(f"{label}: invalid Block/BlockV1 molecule: {exc}") from exc
    assert repacked == raw, f"{label}: Block/BlockV1 round-trip mismatch"
    assert decoded == v2_block, f"{label}: decoded Block v=0 != v=2 BlockView"
    return raw


def _assert_block_header_commitments(block_v2: Dict[str, Any], label: str) -> None:
    hdr = block_v2["header"]
    try:
        calc_hash = calc_header_hash(hdr)
        calc_tx_root = calc_transactions_root(block_v2["transactions"])
        calc_prop_hash = calc_proposals_hash(block_v2["proposals"])
        calc_ext_hash = calc_extra_hash(block_v2["uncles"], block_v2.get("extension"))
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(
            f"{label}: failed computing independent header commitments: {exc}"
        ) from exc
    assert calc_hash == hdr["hash"], f"{label}: header.hash mismatch"
    assert (
        calc_tx_root == hdr["transactions_root"]
    ), f"{label}: header.transactions_root mismatch"
    assert (
        calc_prop_hash == hdr["proposals_hash"]
    ), f"{label}: header.proposals_hash mismatch"
    assert calc_ext_hash == hdr["extra_hash"], f"{label}: header.extra_hash mismatch"


# ---------------------------------------------------------------------------
# 5. Domain 1 Multi-View Reconciler (`ChainAsserter`)
# ---------------------------------------------------------------------------


def _is_dao_p2_cell(
    prev_out: Dict[str, Any], prev_data: str, dao_type_hash: str
) -> bool:
    out_type = prev_out["type"]
    if (
        out_type is None
        or out_type["code_hash"] != dao_type_hash
        or out_type["hash_type"] != "type"
        or out_type["args"] != "0x"
    ):
        return False
    data_bytes = assert_wire_hex_bytes(prev_data, "dao_prev_data")
    return len(data_bytes) == 8 and data_bytes != b"\x00" * 8


def _calc_next_dao_hex(
    parent_dao: DaoFieldStats,
    issuance: Tuple[int, int],
    deltas: Tuple[int, int],
) -> str:
    prim, sec = issuance
    u_delta, interest_paid = deltas
    c_i = parent_dao.c_total + prim + sec
    ar_i = (
        parent_dao.ar_accumulated
        + (parent_dao.ar_accumulated * sec) // parent_dao.c_total
    )
    s_i = (
        parent_dao.s_secondary
        + sec
        - (sec * parent_dao.u_occupied) // parent_dao.c_total
        - interest_paid
    )
    u_i = parent_dao.u_occupied + u_delta
    assert (
        all(0 <= val <= U64_MAX for val in (c_i, ar_i, s_i, u_i)) and u_i <= c_i
    ), f"Computed header.dao out of u64 bounds: {(c_i, ar_i, s_i, u_i)}"
    return pack_dao_field(DaoFieldStats(c_i, ar_i, s_i, u_i))


def _fetch_strict_tip_block_number(rpc: Any) -> int:
    payload = {
        "id": 42,
        "jsonrpc": "2.0",
        "method": "get_tip_block_number",
        "params": [],
    }
    try:
        raw_resp = rpc.call_raw(payload)
        body = raw_resp.json()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise AssertionError(
            f"Failed raw get_tip_block_number wire check: {exc}"
        ) from exc
    assert isinstance(body, dict), f"get_tip_block_number body must be dict: {body!r}"
    assert (
        "error" not in body and "result" in body
    ), f"get_tip_block_number raw error/missing result: {body!r}"
    return assert_wire_hex_uint(body["result"], "get_tip_block_number")


class ChainAsserter:  # pylint: disable=too-many-public-methods
    """Domain 1 multi-view reconciler verifying `INV-CHAIN-01` .. `INV-CHAIN-14`."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client
        self._observed_ibd_false = False

    def reset_ibd_latch(self) -> None:
        """Reset IBD one-way latch after an explicit CKB node process restart."""
        self._observed_ibd_false = False

    def capture(self) -> ChainSnapshot:
        """Capture canonical chain snapshot across Chain & Stats RPCs."""
        tip_num = _fetch_strict_tip_block_number(self.rpc)
        tip_header = assert_header_view_schema(self.rpc.get_tip_header("0x1"))
        tip_hash_by_num = assert_wire_h256(
            self.rpc.get_block_hash(hex(tip_num)), "tip_hash_by_num"
        )
        current_epoch = assert_epoch_view_schema(self.rpc.get_current_epoch())
        blockchain_info = assert_blockchain_info_schema(self.rpc.get_blockchain_info())
        deployments_info = assert_deployments_info_schema(
            self.rpc.get_deployments_info()
        )
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        raw_median = self.rpc.get_block_median_time(tip_header["hash"])
        tip_median = (
            assert_wire_hex_uint(raw_median, "tip_median_time")
            if raw_median is not None
            else None
        )
        tip_filter = self.rpc.get_block_filter(tip_header["hash"])
        if tip_filter is not None:
            assert_block_filter_schema(tip_filter)
        return ChainSnapshot(
            tip_number=tip_num,
            tip_header=tip_header,
            tip_hash_by_num=tip_hash_by_num,
            current_epoch=current_epoch,
            blockchain_info=blockchain_info,
            deployments_info=deployments_info,
            consensus=consensus,
            tip_median_time=tip_median,
            tip_filter=tip_filter,
        )

    def assert_all(
        self,
        snap: ChainSnapshot,
        options: Optional[ChainReconcileOptions] = None,
    ) -> None:
        """Verify `INV-CHAIN-01`, `04`, `05`, `10`, `11`, `12`, `13` at quiescent state."""
        opts = options or ChainReconcileOptions()
        heights = (
            list(opts.sample_heights)
            if opts.sample_heights
            else sorted({0, snap.tip_number})
        )
        self.assert_inv_chain_01_05_headers_and_blocks(
            snap, heights, check_molecule_v0=opts.check_molecule_v0
        )
        if opts.check_filter_chain:
            assert snap.tip_filter is not None, (
                "check_filter_chain=True but snap.tip_filter is None "
                "(set check_filter_chain=False if Filter protocol is disabled)"
            )
            filters = self.assert_inv_chain_04_filter_chain(heights)
            live_tip_flt = (
                filters[snap.tip_number]
                if snap.tip_number in filters
                else assert_block_filter_schema(
                    self.rpc.get_block_filter(snap.tip_header["hash"])
                )
            )
            assert live_tip_flt == snap.tip_filter, (
                f"Snapshot tip_filter disagrees with live query: "
                f"{snap.tip_filter!r} != {live_tip_flt!r}"
            )
        self.assert_inv_chain_10_epochs(snap, linear_only=opts.check_epoch_linear)
        self.assert_inv_chain_11_blockchain_info(snap)
        if opts.check_median_window:
            live_median = self.assert_inv_chain_12_median_time(snap.tip_header["hash"])
            assert snap.tip_median_time == live_median, (
                f"Snapshot tip_median_time ({snap.tip_median_time}) "
                f"!= live median ({live_median})"
            )
        self.assert_inv_chain_13_consensus_and_deployments(snap)

    def _assert_height_headers_and_blocks(
        self,
        height: int,
        tip_info: Tuple[int, Dict[str, Any], Optional[str]],
        check_molecule_v0: bool,
    ) -> None:
        tip_num, tip_hdr, tip_v0 = tip_info
        h_hex = hex(height)
        blk_hash = assert_wire_h256(
            self.rpc.get_block_hash(h_hex), f"block_hash[{height}]"
        )
        hdr_by_hash = assert_header_view_schema(
            self.rpc.get_header(blk_hash, "0x1"), blk_hash
        )
        hdr_by_num = assert_header_view_schema(
            self.rpc.get_header_by_number(h_hex, "0x1"), blk_hash
        )
        blk_by_hash = assert_block_view_schema(
            self.rpc.get_block(blk_hash, "0x2", False), blk_hash
        )
        blk_by_num = assert_block_view_schema(
            self.rpc.get_block_by_number(h_hex, "0x2", False), blk_hash
        )
        assert (
            int(hdr_by_hash["number"], 16) == height
        ), f"get_header({blk_hash}) number != requested height {height}"
        assert (
            int(hdr_by_num["number"], 16) == height
        ), f"get_header_by_number({h_hex}) number != requested height {height}"
        assert hdr_by_hash == hdr_by_num == blk_by_hash["header"]
        assert blk_by_hash == blk_by_num
        if height == tip_num:
            assert hdr_by_hash == tip_hdr
        _assert_block_header_commitments(blk_by_hash, f"block[{height}]")
        if not check_molecule_v0:
            return
        hdr_v0 = self.rpc.get_header(blk_hash, "0x0")
        assert hdr_v0 == self.rpc.get_header_by_number(h_hex, "0x0")
        if height == tip_num:
            assert hdr_v0 == tip_v0
        _assert_header_v0_matches_v1(hdr_v0, hdr_by_hash, f"hdr[{height}]")
        blk_v0 = self.rpc.get_block(blk_hash, "0x0", False)
        assert blk_v0 == self.rpc.get_block_by_number(h_hex, "0x0", False)
        _assert_block_v0_matches_v2(blk_v0, blk_by_hash, f"blk[{height}]")

    def assert_inv_chain_01_05_headers_and_blocks(
        self,
        snap: ChainSnapshot,
        heights: Sequence[int],
        check_molecule_v0: bool = True,
    ) -> None:
        """Verify `INV-CHAIN-01` & `INV-CHAIN-05` across headers, blocks & `v=0`."""
        tip_hdr = assert_header_view_schema(snap.tip_header)
        assert int(tip_hdr["number"], 16) == snap.tip_number
        assert tip_hdr["hash"] == snap.tip_hash_by_num
        assert (
            self.rpc.get_block_hash(hex(snap.tip_number + 1)) is None
        ), "get_block_hash(tip + 1) must be None"
        assert isinstance(snap.consensus, dict), "snap.consensus must be dict"
        exp_genesis = assert_wire_h256(
            snap.consensus.get("genesis_hash"), "consensus.genesis_hash"
        )
        gen_hash = assert_wire_h256(self.rpc.get_block_hash("0x0"), "genesis_hash")
        assert gen_hash == exp_genesis

        tip_v0: Optional[str] = None
        if check_molecule_v0:
            tip_v0 = self.rpc.get_tip_header("0x0")
            assert tip_v0 is not None, "get_tip_header('0x0') must not be None"
            _assert_header_v0_matches_v1(tip_v0, tip_hdr, "tip_header")
        tip_info = (snap.tip_number, tip_hdr, tip_v0)
        for height in heights:
            self._assert_height_headers_and_blocks(height, tip_info, check_molecule_v0)

    def _calc_block_dao_tx_deltas(
        self, block: Dict[str, Any], dao_type_hash: str
    ) -> Tuple[int, int]:
        u_delta = 0
        interest_paid = 0
        for tx_idx, tx_obj in enumerate(block["transactions"]):
            for out, data in zip(tx_obj["outputs"], tx_obj["outputs_data"]):
                u_delta += occupied_capacity(out, data)
            if tx_idx == 0:
                continue
            for inp in tx_obj["inputs"]:
                prev_out, prev_data, prev_blk = self._fetch_prev_output_and_block(inp)
                u_delta -= occupied_capacity(prev_out, prev_data)
                if _is_dao_p2_cell(prev_out, prev_data, dao_type_hash):
                    cap = assert_wire_hex_uint(
                        prev_out["capacity"], "prev_output.capacity"
                    )
                    max_w = self._calc_dao_p2_input_capacity(
                        prev_out, prev_data, prev_blk
                    )
                    assert max_w >= cap, f"DAO Phase-2 max_w ({max_w}) < cap ({cap})"
                    interest_paid += max_w - cap
        return u_delta, interest_paid

    def _calc_expected_block_dao(self, block: Dict[str, Any]) -> str:
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        parent_hdr = assert_header_view_schema(
            self.rpc.get_header(block["header"]["parent_hash"], "0x1"),
            block["header"]["parent_hash"],
        )
        parent_dao = unpack_dao_field(parent_hdr["dao"])
        assert (
            parent_dao.c_total > 0 and parent_dao.ar_accumulated > 0
        ), f"Invalid parent header.dao stats: {parent_dao}"
        ep_num, idx_in_ep, ep_len = unpack_epoch_number_with_fraction(
            int(block["header"]["epoch"], 16)
        )
        assert (
            ep_len > 0 and 0 <= idx_in_ep < ep_len
        ), f"Invalid block header.epoch ({ep_num}, {idx_in_ep}, {ep_len})"
        prim = calc_epoch_block_primary_reward(
            int(consensus["initial_primary_epoch_reward"], 16),
            int(consensus["primary_epoch_reward_halving_interval"], 16),
            (ep_num, ep_len, idx_in_ep),
        )
        sec = calc_epoch_block_secondary_issuance(
            int(consensus["secondary_epoch_reward"], 16), ep_len, idx_in_ep
        )
        deltas = self._calc_block_dao_tx_deltas(block, consensus["dao_type_hash"])
        return _calc_next_dao_hex(parent_dao, (prim, sec), deltas)

    def _assert_dao_field_matches(
        self, block: Dict[str, Any], expected_dao: Optional[str] = None
    ) -> None:
        dao_hex = block["header"]["dao"]
        try:
            dao_stats = unpack_dao_field(dao_hex)
        except ValueError as exc:
            raise AssertionError(f"Invalid header.dao: {exc}") from exc
        assert (
            dao_stats.c_total > 0 and dao_stats.ar_accumulated > 0
        ), f"Invalid header.dao stats: {dao_stats}"
        assert (
            dao_stats.u_occupied <= dao_stats.c_total
        ), f"header.dao u_occupied > c_total: {dao_stats}"
        if expected_dao is not None:
            norm_dao = assert_wire_h256(expected_dao, "expected_dao")
            assert dao_hex == norm_dao, f"header.dao mismatch: {dao_hex} != {norm_dao}"
        elif int(block["header"]["number"], 16) > 0:
            computed_dao = self._calc_expected_block_dao(block)
            assert dao_hex == computed_dao, (
                f"header.dao oracle mismatch: actual={dao_stats} "
                f"!= expected={unpack_dao_field(computed_dao)}"
            )

    def _assert_block_tx_cycles(
        self,
        block: Dict[str, Any],
        cycles: Optional[List[str]],
        expect_no_verify: bool,
    ) -> None:
        block_hash = block["header"]["hash"]
        blk_num_hex = block["header"]["number"]
        blk_num = int(blk_num_hex, 16)
        txs = block["transactions"]
        if expect_no_verify:
            assert cycles is None, f"no-verify block must have cycles=None: {cycles!r}"
        elif blk_num == 0:
            assert cycles == [], f"genesis block cycles must be []: {cycles!r}"
        else:
            assert (
                isinstance(cycles, list) and len(cycles) == len(txs) - 1
            ), f"cycles length mismatch: {cycles!r} vs {len(txs) - 1}"
        for tx_idx, tx_obj in enumerate(txs):
            resp = assert_tx_schema(
                self.rpc.get_transaction(tx_obj["hash"], "0x2", False)
            )
            assert resp["tx_status"]["status"] == "committed"
            assert resp["tx_status"]["block_hash"] == block_hash
            assert resp["tx_status"]["block_number"] == blk_num_hex
            assert int(resp["tx_status"]["tx_index"], 16) == tx_idx
            assert resp["transaction"] == tx_obj
            if expect_no_verify or tx_idx == 0 or blk_num == 0:
                assert resp["cycles"] is None, f"tx[{tx_idx}] cycles must be None"
            else:
                assert cycles is not None and resp["cycles"] == cycles[tx_idx - 1]

    def assert_inv_chain_02_cycles_and_dao(
        self,
        block_hash: str,
        expect_no_verify: bool = False,
        expected_dao: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-02`: `with_cycles=True` (v0/v2) & exact `header.dao`."""
        bwc = assert_block_with_cycles_schema(
            self.rpc.get_block(block_hash, "0x2", True)
        )
        block = assert_block_view_schema(bwc["block"], block_hash)
        blk_num_hex = block["header"]["number"]
        blk_num = int(blk_num_hex, 16)
        assert (
            assert_block_with_cycles_schema(
                self.rpc.get_block_by_number(blk_num_hex, "0x2", True)
            )
            == bwc
        ), "get_block vs get_block_by_number with_cycles mismatch"
        bwc_v0 = assert_block_with_cycles_schema(
            self.rpc.get_block(block_hash, "0x0", True)
        )
        assert (
            assert_block_with_cycles_schema(
                self.rpc.get_block_by_number(blk_num_hex, "0x0", True)
            )
            == bwc_v0
        ), "get_block(v0, with_cycles) vs get_block_by_number(v0, with_cycles) mismatch"
        assert bwc_v0["cycles"] == bwc["cycles"], "v=0 vs v=2 cycles mismatch"
        _assert_block_v0_matches_v2(bwc_v0["block"], block, f"blk_cycles[{blk_num}]")
        self._assert_dao_field_matches(block, expected_dao)
        self._assert_block_tx_cycles(block, bwc["cycles"], expect_no_verify)
        return block

    def assert_inv_chain_03_fork_isolation(
        self, fork_hash: str, fork_only_txs: Sequence[str] = ()
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-03`: fork block isolated from all canonical RPCs."""
        fork_v2 = assert_block_view_schema(
            self.rpc.get_fork_block(fork_hash, "0x2"), fork_hash
        )
        fork_v0 = self.rpc.get_fork_block(fork_hash, "0x0")
        _assert_block_v0_matches_v2(fork_v0, fork_v2, f"fork_block[{fork_hash}]")
        assert self.rpc.get_block(fork_hash, "0x2", False) is None
        assert self.rpc.get_header(fork_hash, "0x1") is None
        assert self.rpc.get_block_filter(fork_hash) is None
        assert self.rpc.get_block_median_time(fork_hash) is None

        tx_by_hash = {tx["hash"]: tx for tx in fork_v2["transactions"]}
        for raw_tx_h in fork_only_txs:
            tx_h = assert_wire_h256(raw_tx_h, "fork_only_txs[]")
            assert (
                tx_h in tx_by_hash
            ), f"fork_only_tx {tx_h} does not belong to fork block {fork_hash}"
            resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
            assert (
                resp["tx_status"]["status"] == "unknown"
            ), f"fork-only tx {tx_h} leaked into canonical/pool: {resp['tx_status']}"
            for out_idx in range(len(tx_by_hash[tx_h]["outputs"])):
                live = assert_live_cell_schema(
                    self.rpc.get_live_cell_with_include_tx_pool(
                        hex(out_idx), tx_h, True, True
                    )
                )
                assert live["status"] == "unknown"
        return fork_v2

    def assert_inv_chain_04_filter_chain(
        self, heights: Sequence[int], check_gcs_members: bool = True
    ) -> Dict[int, Dict[str, Any]]:
        """Verify `INV-CHAIN-04`: chained `filter_hash` & GCS zero false-negatives."""
        filters_by_height: Dict[int, Dict[str, Any]] = {}
        for height in heights:
            blk_hash = assert_wire_h256(
                self.rpc.get_block_hash(hex(height)), f"block_hash[{height}]"
            )
            flt = assert_block_filter_schema(self.rpc.get_block_filter(blk_hash))
            filters_by_height[height] = flt
            if height == 0:
                parent_flt_hash = ZERO_H256
            else:
                parent_blk_h = assert_wire_h256(
                    self.rpc.get_block_hash(hex(height - 1)),
                    f"block_hash[{height - 1}]",
                )
                parent_flt = assert_block_filter_schema(
                    self.rpc.get_block_filter(parent_blk_h)
                )
                parent_flt_hash = parent_flt["hash"]
            expected_hash = calc_block_filter_hash(parent_flt_hash, flt["data"])
            assert flt["hash"] == expected_hash, (
                f"BlockFilter hash mismatch at height {height}: "
                f"{flt['hash']} != {expected_hash}"
            )
            try:
                decode_gcs_filter(flt["data"])
            except ValueError as exc:
                raise AssertionError(
                    f"Malformed GCS BlockFilter data at height {height}: {exc}"
                ) from exc
            if check_gcs_members:
                block = assert_block_view_schema(
                    self.rpc.get_block(blk_hash, "0x2", False), blk_hash
                )
                try:
                    expected_items = collect_block_filter_script_hashes(self.rpc, block)
                except (ValueError, KeyError, TypeError, IndexError) as exc:
                    raise AssertionError(
                        f"Failed collecting filter script hashes at height {height}: {exc}"
                    ) from exc
                for script_hash in expected_items:
                    assert gcs_contains(
                        flt["data"], script_hash
                    ), f"GCS false negative at height {height}: missing {script_hash}"
        return filters_by_height

    def _assert_live_cell_matches_tx(
        self,
        cell_pair: Tuple[Dict[str, Any], Dict[str, Any]],
        tx_ref: Tuple[str, int],
        expected_in_pool: bool,
    ) -> None:
        with_data_resp, no_data_resp = cell_pair
        tx_h, idx = tx_ref
        tx_resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
        tx_obj = assert_transaction_deep_schema(
            tx_resp["transaction"], require_hash=True, label=f"live_cell.tx[{tx_h}]"
        )
        assert tx_obj["hash"] == tx_h.lower()
        assert 0 <= idx < len(tx_obj["outputs"]), (
            f"out_point index {idx} out of range for tx {tx_h} "
            f"(outputs={len(tx_obj['outputs'])})"
        )
        exp_out = tx_obj["outputs"][idx]
        exp_content = tx_obj["outputs_data"][idx]
        exp_bytes = assert_wire_hex_bytes(
            exp_content, f"tx[{tx_h}].outputs_data[{idx}]"
        )
        exp_data_hash = ZERO_H256 if not exp_bytes else ckb_blake2b_hex(exp_bytes)
        assert with_data_resp["cell"]["output"] == exp_out
        assert no_data_resp["cell"]["output"] == exp_out
        assert with_data_resp["cell"]["data"] == {
            "content": exp_content,
            "hash": exp_data_hash,
        }
        if expected_in_pool:
            assert with_data_resp["block_hash"] is None
            assert no_data_resp["block_hash"] is None
            # FIND-CH-09: in-pool cell ignores with_data=false and returns full data
            assert no_data_resp["cell"]["data"] == with_data_resp["cell"]["data"]
            assert (
                assert_live_cell_schema(
                    self.rpc.get_live_cell_with_include_tx_pool(
                        hex(idx), tx_h, True, False
                    )
                )["status"]
                == "unknown"
            )
        else:
            assert with_data_resp["block_hash"] == tx_resp["tx_status"]["block_hash"]
            assert no_data_resp["block_hash"] == tx_resp["tx_status"]["block_hash"]
            assert no_data_resp["cell"]["data"] is None

    def assert_inv_chain_06_live_cell(
        self,
        out_point: Dict[str, Any],
        expect_live: bool,
        include_tx_pool: bool = False,
        expected_in_pool: bool = False,
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-06`: LiveCell four-view & pool `with_data` boundary."""
        tx_h, idx = _assert_out_point_schema(out_point, "out_point")
        with_data_resp = assert_live_cell_schema(
            self.rpc.get_live_cell_with_include_tx_pool(
                hex(idx), tx_h, True, include_tx_pool
            )
        )
        no_data_resp = assert_live_cell_schema(
            self.rpc.get_live_cell_with_include_tx_pool(
                hex(idx), tx_h, False, include_tx_pool
            )
        )
        if not expect_live:
            assert with_data_resp["status"] == "unknown"
            assert no_data_resp["status"] == "unknown"
            return with_data_resp
        assert with_data_resp["status"] == "live"
        assert no_data_resp["status"] == "live"
        self._assert_live_cell_matches_tx(
            (with_data_resp, no_data_resp), (tx_h, idx), expected_in_pool
        )
        return with_data_resp

    def assert_tx_live_cells_full(
        self, tx_obj: Dict[str, Any], committed: bool = True
    ) -> None:
        """Verify ALL inputs & outputs of `tx_obj` via `get_live_cell` (no truncation)."""
        valid_tx = assert_transaction_deep_schema(
            tx_obj, require_hash=True, label="live_cells_full.tx"
        )
        tx_h = valid_tx["hash"]
        for inp in valid_tx["inputs"]:
            prev = inp["previous_output"]
            if prev["tx_hash"] == ZERO_H256 and int(prev["index"], 16) == U32_MAX:
                continue
            self.assert_inv_chain_06_live_cell(
                prev, expect_live=False, include_tx_pool=True
            )
            if committed:
                self.assert_inv_chain_06_live_cell(
                    prev, expect_live=False, include_tx_pool=False
                )
        for idx in range(len(valid_tx["outputs"])):
            out_point = {"tx_hash": tx_h, "index": hex(idx)}
            self.assert_inv_chain_06_live_cell(
                out_point,
                expect_live=True,
                include_tx_pool=not committed,
                expected_in_pool=not committed,
            )

    @staticmethod
    def _assert_cbmt_proof_rebuild(
        block: Dict[str, Any],
        norm_targets: List[str],
        tx_proof: Dict[str, Any],
        tx_w_proof: Dict[str, Any],
    ) -> List[str]:
        txs = block["transactions"]
        tx_pos = {tx["hash"]: i for i, tx in enumerate(txs)}
        assert all(
            h in tx_pos for h in norm_targets
        ), f"Target tx not found in block {block['header']['hash']}: {norm_targets}"
        try:
            exp_wit_root = (
                "0x"
                + calc_cbmt_root(
                    [bytes.fromhex(calc_witness_hash(tx)[2:]) for tx in txs]
                ).hex()
            )
            sorted_txs = sorted(norm_targets)
            got_tx_idx = [int(i, 16) for i in tx_proof["proof"]["indices"]]
            wit_pairs = sorted(
                (calc_witness_hash(txs[tx_pos[h]]), len(txs) - 1 + tx_pos[h])
                for h in norm_targets
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise AssertionError(f"Malformed tx during CBMT check: {exc}") from exc

        assert tx_proof["witnesses_root"] == exp_wit_root
        assert got_tx_idx == [len(txs) - 1 + tx_pos[h] for h in sorted_txs]
        got_wit_idx = [int(i, 16) for i in tx_w_proof["witnesses_proof"]["indices"]]
        assert got_wit_idx == [pair[1] for pair in wit_pairs]

        try:
            tx_root = reconstruct_cbmt_root(
                got_tx_idx,
                [bytes.fromhex(h[2:]) for h in sorted_txs],
                [bytes.fromhex(l[2:]) for l in tx_proof["proof"]["lemmas"]],
            )
            wit_root = reconstruct_cbmt_root(
                got_wit_idx,
                [bytes.fromhex(p[0][2:]) for p in wit_pairs],
                [bytes.fromhex(l[2:]) for l in tx_w_proof["witnesses_proof"]["lemmas"]],
            )
        except ValueError as exc:
            raise AssertionError(f"Offline CBMT reconstruction failed: {exc}") from exc
        assert "0x" + wit_root.hex() == exp_wit_root
        assert (
            ckb_blake2b_hex(tx_root + wit_root) == block["header"]["transactions_root"]
        ), "Reconstructed transactions_root != header.transactions_root"
        return sorted_txs

    def assert_inv_chain_07_merkle_proofs(
        self, block_hash: str, tx_hashes: Sequence[str]
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Verify `INV-CHAIN-07`: offline CBMT rebuild, lex order & dual verify."""
        assert tx_hashes, "tx_hashes must be non-empty"
        block = assert_block_view_schema(
            self.rpc.get_block(block_hash, "0x2", False), block_hash
        )
        norm_targets = [assert_wire_h256(h, "tx_hashes[]") for h in tx_hashes]
        tx_proof = assert_transaction_proof_schema(
            self.rpc.get_transaction_proof(norm_targets, block_hash)
        )
        assert tx_proof == assert_transaction_proof_schema(
            self.rpc.get_transaction_proof(norm_targets, None)
        )
        tx_w_proof = assert_tx_and_witness_proof_schema(
            self.rpc.get_transaction_and_witness_proof(norm_targets, block_hash)
        )
        assert tx_w_proof == assert_tx_and_witness_proof_schema(
            self.rpc.get_transaction_and_witness_proof(norm_targets, None)
        )
        assert tx_proof["block_hash"] == block_hash == tx_w_proof["block_hash"]
        assert tx_proof["proof"] == tx_w_proof["transactions_proof"]

        sorted_txs = self._assert_cbmt_proof_rebuild(
            block, norm_targets, tx_proof, tx_w_proof
        )
        assert self.rpc.verify_transaction_proof(tx_proof) == sorted_txs
        assert self.rpc.verify_transaction_and_witness_proof(tx_w_proof) == sorted_txs
        return tx_proof, tx_w_proof

    def _calc_dao_p2_input_capacity(
        self,
        prev_out: Dict[str, Any],
        prev_data: str,
        withdraw_blk_hash: Any,
    ) -> int:
        data_bytes = assert_wire_hex_bytes(prev_data, "dao_prev_data")
        dep_blk_num = struct.unpack("<Q", data_bytes)[0]
        dep_blk_h = assert_wire_h256(
            self.rpc.get_block_hash(hex(dep_blk_num)), "dao_deposit_block_hash"
        )
        dep_hdr = assert_header_view_schema(
            self.rpc.get_header(dep_blk_h, "0x1"), dep_blk_h
        )
        w_blk_h = assert_wire_h256(withdraw_blk_hash, "dao_withdraw_block_hash")
        w_hdr = assert_header_view_schema(self.rpc.get_header(w_blk_h, "0x1"), w_blk_h)
        try:
            return calc_dao_maximum_withdraw_oracle(
                assert_wire_hex_uint(prev_out["capacity"], "prev_output.capacity"),
                occupied_capacity(prev_out, prev_data),
                unpack_dao_field(dep_hdr["dao"]).ar_accumulated,
                unpack_dao_field(w_hdr["dao"]).ar_accumulated,
            )
        except ValueError as exc:
            raise AssertionError(
                f"DAO Phase-2 input capacity calculation failed: {exc}"
            ) from exc

    def _fetch_prev_output_and_block(
        self, inp: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], str, Any]:
        prev_h, prev_idx = _assert_out_point_schema(
            inp.get("previous_output"), "input.previous_output"
        )
        prev_resp = assert_tx_schema(self.rpc.get_transaction(prev_h, "0x2", False))
        prev_tx = assert_transaction_deep_schema(
            prev_resp["transaction"], require_hash=True, label=f"prev_tx[{prev_h}]"
        )
        assert (
            0 <= prev_idx < len(prev_tx["outputs"])
        ), f"prev_output index {prev_idx} out of range for {prev_h}"
        return (
            prev_tx["outputs"][prev_idx],
            prev_tx["outputs_data"][prev_idx],
            prev_resp["tx_status"]["block_hash"],
        )

    def _resolve_input_effective_capacity(
        self, inp: Dict[str, Any], dao_type_hash: str
    ) -> int:
        prev_out, prev_data, prev_blk = self._fetch_prev_output_and_block(inp)
        if _is_dao_p2_cell(prev_out, prev_data, dao_type_hash):
            return self._calc_dao_p2_input_capacity(prev_out, prev_data, prev_blk)
        return assert_wire_hex_uint(prev_out["capacity"], "prev_output.capacity")

    def _calc_tx_fee(self, tx_obj: Dict[str, Any], dao_type_hash: str) -> int:
        in_cap = sum(
            self._resolve_input_effective_capacity(inp, dao_type_hash)
            for inp in tx_obj["inputs"]
        )
        out_cap = sum(
            assert_wire_hex_uint(out["capacity"], "output.capacity")
            for out in tx_obj["outputs"]
        )
        assert (
            in_cap >= out_cap
        ), f"Negative tx fee computed ({in_cap} < {out_cap}) for {tx_obj.get('hash')}"
        return in_cap - out_cap

    def _block_proposal_ids(self, block: Dict[str, Any]) -> Set[str]:
        pids = set(block["proposals"])
        for uncle in block["uncles"]:
            pids.update(uncle["proposals"])
        return pids

    def _was_proposed_before(
        self,
        pid: str,
        start_h: int,
        end_h: int,
        early_cache: Dict[int, Set[str]],
    ) -> bool:
        for prev_h in range(start_h, end_h):
            if prev_h not in early_cache:
                p_blk = assert_block_view_schema(
                    self.rpc.get_block_by_number(hex(prev_h), "0x2", False)
                )
                early_cache[prev_h] = self._block_proposal_ids(p_blk)
            if pid in early_cache[prev_h]:
                return True
        return False

    def _calc_block_proposal_reward(
        self, consensus: Dict[str, Any], block: Dict[str, Any]
    ) -> int:
        target_pids = self._block_proposal_ids(block)
        if not target_pids:
            return 0
        blk_num = int(block["header"]["number"], 16)
        farthest = int(consensus["tx_proposal_window"]["farthest"], 16)
        r_num = int(consensus["proposer_reward_ratio"]["numer"], 16)
        r_den = int(consensus["proposer_reward_ratio"]["denom"], 16)
        early_cache: Dict[int, Set[str]] = {}
        total_prop_reward = 0
        for commit_h in range(
            blk_num + int(consensus["tx_proposal_window"]["closest"], 16),
            blk_num + farthest + 1,
        ):
            c_blk = assert_block_view_schema(
                self.rpc.get_block_by_number(hex(commit_h), "0x2", False)
            )
            for tx_obj in c_blk["transactions"][1:]:
                pid = proposal_short_id(tx_obj["hash"])
                if pid not in target_pids:
                    continue
                if not self._was_proposed_before(
                    pid, max(1, commit_h - farthest), blk_num, early_cache
                ):
                    total_prop_reward += (
                        self._calc_tx_fee(tx_obj, consensus["dao_type_hash"]) * r_num
                    ) // r_den
        return total_prop_reward

    def _assert_econ_default_fees(
        self,
        consensus: Dict[str, Any],
        block: Dict[str, Any],
        econ: Dict[str, Any],
    ) -> None:
        r_num = int(consensus["proposer_reward_ratio"]["numer"], 16)
        r_den = int(consensus["proposer_reward_ratio"]["denom"], 16)
        fees = [
            self._calc_tx_fee(tx, consensus["dao_type_hash"])
            for tx in block["transactions"][1:]
        ]
        assert int(econ["txs_fee"], 16) == sum(fees)
        assert int(econ["miner_reward"]["committed"], 16) == sum(
            fee - (fee * r_num) // r_den for fee in fees
        )
        exp_prop = self._calc_block_proposal_reward(consensus, block)
        assert int(econ["miner_reward"]["proposal"], 16) == exp_prop, (
            f"miner_reward.proposal mismatch: "
            f"{int(econ['miner_reward']['proposal'], 16)} != {exp_prop}"
        )

    def _assert_econ_issuance_and_fees(
        self,
        consensus: Dict[str, Any],
        block: Dict[str, Any],
        econ: Dict[str, Any],
        econ_inputs: Optional[EconomicOracleInputs],
    ) -> None:
        ep_num = unpack_epoch_number_with_fraction(int(block["header"]["epoch"], 16))[0]
        epoch = assert_epoch_view_schema(self.rpc.get_epoch_by_number(hex(ep_num)))
        ep_len = int(epoch["length"], 16)
        assert ep_len > 0, f"epoch.length must be > 0, got {ep_len}"
        idx_in_ep = int(block["header"]["number"], 16) - int(epoch["start_number"], 16)
        assert idx_in_ep >= 0, f"block number before epoch start: {idx_in_ep}"
        exp_prim = calc_epoch_block_primary_reward(
            int(consensus["initial_primary_epoch_reward"], 16),
            int(consensus["primary_epoch_reward_halving_interval"], 16),
            (ep_num, ep_len, idx_in_ep),
        )
        exp_sec = calc_epoch_block_secondary_issuance(
            int(consensus["secondary_epoch_reward"], 16), ep_len, idx_in_ep
        )
        assert int(econ["issuance"]["primary"], 16) == exp_prim
        assert int(econ["issuance"]["secondary"], 16) == exp_sec

        parent_dao = unpack_dao_field(
            assert_header_view_schema(
                self.rpc.get_header(block["header"]["parent_hash"], "0x1")
            )["dao"]
        )
        assert parent_dao.c_total > 0, f"parent_dao.c_total must be > 0: {parent_dao}"
        assert (
            int(econ["miner_reward"]["secondary"], 16)
            == (exp_sec * parent_dao.u_occupied) // parent_dao.c_total
        )
        if econ_inputs is not None:
            oracle = calc_economic_state_oracle(econ_inputs)
            assert int(econ["miner_reward"]["committed"], 16) == oracle["committed"]
            assert int(econ["miner_reward"]["proposal"], 16) == oracle["proposal"]
            assert int(econ["txs_fee"], 16) == oracle["txs_fee"]
        else:
            self._assert_econ_default_fees(consensus, block, econ)

    def assert_inv_chain_08_economic_state(
        self,
        block_hash: str,
        econ_inputs: Optional[EconomicOracleInputs] = None,
    ) -> Optional[Dict[str, Any]]:
        """Verify `INV-CHAIN-08`: economic state & cellbase per-Shannon conservation."""
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        tip_num = _fetch_strict_tip_block_number(self.rpc)
        block = assert_block_view_schema(
            self.rpc.get_block(block_hash, "0x2", False), block_hash
        )
        blk_num = int(block["header"]["number"], 16)
        delay = int(consensus["tx_proposal_window"]["farthest"], 16) + 1
        raw_econ = self.rpc.get_block_economic_state(block_hash)
        if blk_num == 0 or tip_num < blk_num + delay:
            assert (
                raw_econ is None
            ), f"Expected None economic state at N={blk_num}, tip={tip_num}: {raw_econ!r}"
            return None

        econ = assert_economic_state_schema(raw_econ)
        exp_finalized = assert_wire_h256(
            self.rpc.get_block_hash(hex(blk_num + delay)), "finalized_at"
        )
        assert econ["finalized_at"] == exp_finalized
        assert econ["miner_reward"]["primary"] == econ["issuance"]["primary"]
        self._assert_econ_issuance_and_fees(consensus, block, econ, econ_inputs)

        fin_block = assert_block_view_schema(
            self.rpc.get_block(exp_finalized, "0x2", False), exp_finalized
        )
        cb_outs = fin_block["transactions"][0]["outputs"]
        assert len(cb_outs) == 1, f"Expected 1 finalized cellbase output: {cb_outs!r}"
        total_reward = sum(int(econ["miner_reward"][k], 16) for k in MINER_REWARD_KEYS)
        assert int(cb_outs[0]["capacity"], 16) == total_reward
        return econ

    def _resolve_dao_withdraw_target(
        self,
        dep_idx: int,
        dep_tx_resp: Dict[str, Any],
        kind: Any,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
        if isinstance(kind, str):
            kind_hash = assert_wire_h256(kind, "dao_kind.header_hash")
            w_hdr = self.rpc.get_header(kind_hash, "0x1")
            if w_hdr is None:
                w_hdr = assert_block_view_schema(
                    self.rpc.get_fork_block(kind_hash, "0x2"), kind_hash
                )["header"]
            else:
                assert_header_view_schema(w_hdr, kind_hash)
            target_tx = assert_transaction_deep_schema(
                dep_tx_resp["transaction"], require_hash=True, label="dao.deposit_tx"
            )
            assert (
                0 <= dep_idx < len(target_tx["outputs"])
            ), f"deposit_out_point.index {dep_idx} out of range"
            return (
                w_hdr,
                target_tx["outputs"][dep_idx],
                target_tx["outputs_data"][dep_idx],
            )
        if isinstance(kind, dict):
            w_tx_h, w_idx = _assert_out_point_schema(kind, "dao_kind.out_point")
            w_tx_resp = assert_tx_schema(self.rpc.get_transaction(w_tx_h, "0x2", False))
            assert (
                w_tx_resp["tx_status"]["status"] == "committed"
            ), f"DAO withdrawing tx {w_tx_h} is not committed: {w_tx_resp['tx_status']}"
            w_hdr = assert_header_view_schema(
                self.rpc.get_header(w_tx_resp["tx_status"]["block_hash"], "0x1")
            )
            target_tx = assert_transaction_deep_schema(
                w_tx_resp["transaction"], require_hash=True, label="dao.withdraw_tx"
            )
            assert (
                0 <= w_idx < len(target_tx["outputs"])
            ), f"withdrawing out_point.index {w_idx} out of range"
            return w_hdr, target_tx["outputs"][w_idx], target_tx["outputs_data"][w_idx]
        raise AssertionError(f"Unsupported DAO kind: {kind!r}")

    def assert_inv_chain_09_dao_withdraw(
        self,
        deposit_out_point: Dict[str, Any],
        kind: Any,
        expected_withdraw: Optional[int] = None,
    ) -> int:
        """Verify `INV-CHAIN-09`: `calculate_dao_maximum_withdraw` independent AR oracle."""
        dep_tx_h, dep_idx = _assert_out_point_schema(
            deposit_out_point, "deposit_out_point"
        )
        actual = assert_wire_hex_uint(
            self.rpc.calculate_dao_maximum_withdraw(deposit_out_point, kind),
            "calculate_dao_maximum_withdraw",
        )
        dep_tx_resp = assert_tx_schema(self.rpc.get_transaction(dep_tx_h, "0x2", False))
        assert (
            dep_tx_resp["tx_status"]["status"] == "committed"
        ), f"DAO deposit tx {dep_tx_h} is not committed: {dep_tx_resp['tx_status']}"
        dep_hdr = assert_header_view_schema(
            self.rpc.get_header(dep_tx_resp["tx_status"]["block_hash"], "0x1")
        )
        w_hdr, target_out, target_data = self._resolve_dao_withdraw_target(
            dep_idx, dep_tx_resp, kind
        )
        try:
            oracle_val = calc_dao_maximum_withdraw_oracle(
                int(target_out["capacity"], 16),
                occupied_capacity(target_out, target_data),
                unpack_dao_field(dep_hdr["dao"]).ar_accumulated,
                unpack_dao_field(w_hdr["dao"]).ar_accumulated,
            )
        except ValueError as exc:
            raise AssertionError(f"DAO withdraw oracle invalid input: {exc}") from exc
        assert (
            actual == oracle_val
        ), f"DAO max withdraw mismatch: rpc={actual} != oracle={oracle_val}"
        if expected_withdraw is not None:
            assert actual == expected_withdraw
        return actual

    def _assert_epoch_history(
        self, cur: Dict[str, Any], cur_num: int, sample_only: bool = False
    ) -> None:
        prev_ep_idx: Optional[int] = None
        prev_end = 0
        check_nums = (
            [0, 1, cur_num - 1, cur_num]
            if (sample_only and cur_num > 20)
            else list(range(cur_num + 1))
        )
        for ep_idx in check_nums:
            epoch_view = assert_epoch_view_schema(
                self.rpc.get_epoch_by_number(hex(ep_idx))
            )
            assert int(epoch_view["number"], 16) == ep_idx
            start_v = int(epoch_view["start_number"], 16)
            len_v = int(epoch_view["length"], 16)
            assert len_v > 0
            if ep_idx == 0:
                assert start_v == 0
            elif prev_ep_idx is not None:
                if ep_idx == prev_ep_idx + 1:
                    assert start_v == prev_end, (
                        f"Epoch {ep_idx} start_number ({start_v}) != "
                        f"epoch {prev_ep_idx} end ({prev_end})"
                    )
                else:
                    min_start = prev_end + (ep_idx - prev_ep_idx - 1)
                    assert (
                        start_v >= min_start
                    ), f"Epoch {ep_idx} start_number ({start_v}) < min ({min_start})"
            prev_ep_idx = ep_idx
            prev_end = start_v + len_v
            if ep_idx == cur_num:
                assert epoch_view == cur

    def assert_inv_chain_10_epochs(
        self,
        snap: ChainSnapshot,
        linear_only: bool = True,
        sample_only: bool = False,
    ) -> None:
        """Verify `INV-CHAIN-10`: epoch continuity, tip bitfield & future boundary."""
        cur = assert_epoch_view_schema(snap.current_epoch)
        cur_num = int(cur["number"], 16)
        cur_start = int(cur["start_number"], 16)
        cur_len = int(cur["length"], 16)
        tip = assert_header_view_schema(snap.tip_header)
        tip_num = int(tip["number"], 16)

        assert cur_start <= tip_num < cur_start + cur_len
        assert tip["compact_target"] == cur["compact_target"]
        if tip_num > 0:
            ep_tuple = unpack_epoch_number_with_fraction(int(tip["epoch"], 16))
            assert ep_tuple == (cur_num, tip_num - cur_start, cur_len)

        self._assert_epoch_history(cur, cur_num, sample_only=sample_only)
        if linear_only:
            assert (
                self.rpc.get_epoch_by_number(hex(cur_num + 1)) is None
            ), f"Future epoch {cur_num + 1} must be None on linear chain"

    def assert_inv_chain_11_blockchain_info(
        self, snap: ChainSnapshot, allow_ibd_reset: bool = False
    ) -> None:
        """Verify `INV-CHAIN-11`: `get_blockchain_info` 6-field & IBD latch."""
        info = assert_blockchain_info_schema(snap.blockchain_info)
        consensus = assert_consensus_schema(snap.consensus)
        tip = assert_header_view_schema(snap.tip_header)
        cur = assert_epoch_view_schema(snap.current_epoch)
        assert info["chain"] == consensus["id"]
        assert info["alerts"] == []
        exp_epoch = (
            int(cur["length"], 16) << 40
            if snap.tip_number == 0
            else int(tip["epoch"], 16)
        )
        assert (
            int(info["epoch"], 16) == exp_epoch
        ), f"blockchain_info.epoch mismatch: {info['epoch']} != {hex(exp_epoch)}"
        exp_diff = compact_to_difficulty(int(tip["compact_target"], 16))
        assert int(info["difficulty"], 16) == exp_diff
        assert snap.tip_median_time is not None
        assert int(info["median_time"], 16) == snap.tip_median_time
        ibd = info["is_initial_block_download"]
        if self._observed_ibd_false and not allow_ibd_reset:
            assert ibd is False, (
                "INV-CHAIN-11 violated: is_initial_block_download reverted to True "
                "after latching False in the same process"
            )
        if ibd is False:
            self._observed_ibd_false = True

    def assert_inv_chain_12_median_time(self, block_hash: str) -> int:
        """Verify `INV-CHAIN-12`: sliding-window upper-middle median timestamp."""
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        window = int(consensus["median_time_block_count"], 16)
        assert window > 0, f"median_time_block_count must be > 0, got {window}"
        raw_med = self.rpc.get_block_median_time(block_hash)
        actual = assert_wire_hex_uint(raw_med, "get_block_median_time")

        timestamps: List[int] = []
        cursor = block_hash
        for _ in range(window):
            hdr = assert_header_view_schema(self.rpc.get_header(cursor, "0x1"), cursor)
            timestamps.append(int(hdr["timestamp"], 16))
            if int(hdr["number"], 16) == 0:
                break
            cursor = hdr["parent_hash"]
        expected = calc_median_timestamp(timestamps)
        assert actual == expected, f"median_time mismatch: {actual} != {expected}"
        return actual

    @staticmethod
    def _assert_rfc0043_deployments_match_consensus(
        consensus: Dict[str, Any], depl_info: Dict[str, Any]
    ) -> None:
        softforks = consensus["softforks"]
        deployments = depl_info["deployments"]
        for name, sf_obj in softforks.items():
            if sf_obj["status"] == "rfc0043":
                assert (
                    name in deployments
                ), f"consensus rfc0043 softfork {name!r} missing from deployments_info"
        for name, dep in deployments.items():
            assert (
                name in softforks
            ), f"deployments_info entry {name!r} missing from consensus.softforks"
            sf_obj = softforks[name]
            assert (
                sf_obj["status"] == "rfc0043"
            ), f"deployment {name!r} softfork must be rfc0043, got {sf_obj!r}"
            for key in RFC0043_FIELDS:
                assert (
                    dep[key] == sf_obj["rfc0043"][key]
                ), f"{name}.{key} mismatch between consensus & deployments"

    def assert_inv_chain_13_consensus_and_deployments(
        self,
        snap: ChainSnapshot,
        expected_deployments: Optional[Dict[str, Tuple[str, str]]] = None,
    ) -> None:
        """Verify `INV-CHAIN-13`: consensus & deployments_info cross-consistency."""
        consensus = assert_consensus_schema(snap.consensus)
        depl_info = assert_deployments_info_schema(snap.deployments_info)
        tip = assert_header_view_schema(snap.tip_header)
        cur = assert_epoch_view_schema(snap.current_epoch)

        assert consensus["genesis_hash"] == self.rpc.get_block_hash("0x0")
        assert depl_info["hash"] == tip["hash"]
        assert depl_info["epoch"] == cur["number"]

        if expected_deployments is not None:
            for name, (exp_state, exp_since) in expected_deployments.items():
                assert (
                    name in depl_info["deployments"]
                ), f"Missing expected deployment {name!r}"
                dep = depl_info["deployments"][name]
                assert (dep["state"], dep["since"]) == (exp_state, exp_since), (
                    f"deployment[{name}] state/since mismatch: "
                    f"{(dep['state'], dep['since'])} != {(exp_state, exp_since)}"
                )
            self._assert_rfc0043_deployments_match_consensus(consensus, depl_info)
            return

        if consensus["id"] in ("ckb", "ckb_testnet"):
            lc_sf = consensus["softforks"].get("light_client")
            assert lc_sf is not None and lc_sf["status"] == "buried"
            assert depl_info["deployments"] == {}
            self._assert_rfc0043_deployments_match_consensus(consensus, depl_info)
            return

        lc_sf = consensus["softforks"].get("light_client")
        assert isinstance(lc_sf, dict) and lc_sf.get("status") == "rfc0043", (
            f"Dev/custom chain {consensus['id']!r} missing rfc0043 "
            f"consensus.softforks.light_client: {lc_sf!r}"
        )
        self._assert_rfc0043_deployments_match_consensus(consensus, depl_info)
        assert (
            "light_client" in depl_info["deployments"]
        ), f"Dev/custom chain {consensus['id']!r} missing deployments.light_client"
        lc_dep = depl_info["deployments"]["light_client"]
        assert (
            lc_dep["state"] == "active"
        ), f"Expected dev light_client state='active', got {lc_dep['state']!r}"
        assert (
            lc_dep["since"] == "0x0"
        ), f"Expected dev light_client since='0x0', got {lc_dep['since']!r}"

    def _assert_template_dao_matches_rpc(self, tpl: Dict[str, Any]) -> None:
        dao_resp = self.rpc.call_full("calculate_dao_field", [tpl])
        assert isinstance(
            dao_resp, dict
        ), f"Invalid calculate_dao_field resp: {dao_resp!r}"
        if "error" in dao_resp:
            err_code = (
                dao_resp["error"].get("code")
                if isinstance(dao_resp["error"], dict)
                else None
            )
            assert err_code == -4, f"Unexpected calculate_dao_field error: {dao_resp!r}"
        else:
            calc_dao = assert_wire_h256(
                dao_resp.get("result"), "calculate_dao_field.result"
            )
            assert (
                tpl["dao"] == calc_dao
            ), f"Post-commit template.dao mismatch: {tpl['dao']} != {calc_dao}"

    def _assert_committed_txs_cleared(
        self,
        block_hash: str,
        tx_hashes: Sequence[str],
        tpl: Dict[str, Any],
    ) -> None:
        raw_ids = assert_raw_tx_pool_schema(
            self.rpc.get_raw_tx_pool(False), verbose=False
        )
        in_pool: Set[str] = set(raw_ids["pending"]) | set(raw_ids["proposed"])
        tpl_tx_hashes = {entry["hash"] for entry in tpl["transactions"]}
        tpl_props = set(tpl["proposals"])
        for tx_h in tx_hashes:
            assert tx_h not in in_pool, f"committed tx {tx_h} still in raw_tx_pool"
            assert (
                tx_h not in tpl_tx_hashes
            ), f"committed tx {tx_h} still in post-commit template.transactions"
            assert (
                proposal_short_id(tx_h) not in tpl_props
            ), f"committed tx {tx_h} still in post-commit template.proposals"
            resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
            assert resp["tx_status"]["status"] == "committed"
            assert resp["tx_status"]["block_hash"] == block_hash

    def assert_inv_chain_14_template_and_post_commit(
        self,
        block_hash: str,
        committed_tx_hashes: Optional[Sequence[str]] = None,
        pre_template: Optional[Dict[str, Any]] = None,
        expected_dao: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-14`: post-commit block/pool/template freshness & DAO."""
        pre_tpl = (
            assert_block_template_schema(pre_template)
            if pre_template is not None
            else None
        )
        block = self.assert_inv_chain_02_cycles_and_dao(
            block_hash, expected_dao=expected_dao
        )
        if pre_tpl is not None:
            assert block["header"]["dao"] == pre_tpl["dao"], (
                f"Committed block header.dao ({block['header']['dao']}) != "
                f"pre_template.dao ({pre_tpl['dao']})"
            )
        tip = assert_header_view_schema(self.rpc.get_tip_header("0x1"))
        tpl = assert_block_template_schema(self.rpc.get_block_template())
        assert tpl["parent_hash"] == tip["hash"]
        assert int(tpl["number"], 16) == int(tip["number"], 16) + 1
        if pre_tpl is not None:
            assert int(tpl["work_id"], 16) > int(pre_tpl["work_id"], 16), (
                f"BlockTemplate work_id did not advance: "
                f"{pre_tpl['work_id']} -> {tpl['work_id']}"
            )
        tx_hashes = list(
            dict.fromkeys(
                [
                    *(tx["hash"] for tx in block["transactions"][1:]),
                    *(
                        []
                        if committed_tx_hashes is None
                        else [
                            assert_wire_h256(h, "committed_tx_hashes[]")
                            for h in committed_tx_hashes
                        ]
                    ),
                ]
            )
        )
        self._assert_committed_txs_cleared(block_hash, tx_hashes, tpl)
        self._assert_template_dao_matches_rpc(tpl)
        return tpl
