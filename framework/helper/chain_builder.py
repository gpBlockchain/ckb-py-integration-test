# pylint: disable=too-many-lines
"""Pure-Python CKB Header/Block/DAO/Filter/Fork builders for Domain 1 (CHAIN).

Directly reuses cryptographic, Molecule Transaction, and UTXO primitives from
`framework.helper.tx_pool_builder` without duplicating secp256k1 or Transaction
codecs. All functions are pure/side-effect-free unless explicitly performing RPC
submission, and adhere to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import struct
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_sized_tx,
    build_transfer_tx,
    calc_script_hash,
    calc_tx_hash,
    calc_witness_hash,
    ckb_blake2b,
    ckb_blake2b_hex,
    discover_dev_context,
    make_output_cell_input,
    make_secp_lock,
    mine_block,
    mine_empty_blocks,
    mine_tx_to_state,
    occupied_capacity,
    pack_mol_bytes,
    pack_script,
    pack_transaction,
    pack_witness_args,
    proposal_short_id,
    serialized_size_in_block,
    sign_secp256k1_tx,
    unpack_mol_bytes,
    unpack_script,
    unpack_transaction,
    unpack_witness_args,
    wait_tx_pool_synced,
    wait_until,
)

HEADER_MOLECULE_BYTES = 208
RAW_HEADER_BYTES = 192
PROPOSAL_SHORT_ID_BYTES = 10
DAO_AR_SCALE = 10**16
DAO_LOCK_PERIOD_EPOCHS = 180
SINCE_EPOCH_FLAG = 1 << 61
GCS_P = 19
GCS_M = 784_931
ZERO_H256 = "0x" + "0" * 64

__all__ = [
    "BlockBuildOptions",
    "DAO_AR_SCALE",
    "DAO_LOCK_PERIOD_EPOCHS",
    "DaoFieldStats",
    "DaoGenesisContext",
    "DaoWithdrawP1Params",
    "DaoWithdrawP2Params",
    "DevGenesisContext",
    "DualNodeForkResult",
    "DualNodeForkSpec",
    "GCS_M",
    "GCS_P",
    "HEADER_MOLECULE_BYTES",
    "InputCell",
    "OutputSpec",
    "PROPOSAL_SHORT_ID_BYTES",
    "PureBlockBuildOptions",
    "RAW_HEADER_BYTES",
    "SHANNON_PER_CKB",
    "SINCE_EPOCH_FLAG",
    "SideChainBlockOptions",
    "TxBuildParams",
    "ZERO_H256",
    "build_block_from_template_pure",
    "build_dao_deposit_tx",
    "build_dao_withdraw_p1_tx",
    "build_dao_withdraw_p2_tx",
    "build_side_chain_block",
    "build_sized_tx",
    "build_transfer_tx",
    "build_uncle_from_block",
    "build_versionbits_message",
    "calc_block_filter_hash",
    "calc_cbmt_root",
    "calc_dao_maximum_withdraw_oracle",
    "calc_dao_withdraw_since",
    "calc_extra_hash",
    "calc_header_hash",
    "calc_proposals_hash",
    "calc_script_hash",
    "calc_transactions_root",
    "calc_tx_hash",
    "calc_uncles_hash",
    "calc_witness_hash",
    "ckb_blake2b",
    "ckb_blake2b_hex",
    "collect_block_filter_script_hashes",
    "connect_nodes",
    "create_dual_node_fork",
    "decode_gcs_filter",
    "disconnect_nodes",
    "discover_dao_context",
    "discover_dev_context",
    "gcs_contains",
    "gcs_hash_to_range",
    "gcs_match_any",
    "generate_block_with_template_pure",
    "make_output_cell_input",
    "make_secp_lock",
    "mine_block",
    "mine_block_pure",
    "mine_empty_blocks",
    "mine_tx_to_state",
    "occupied_capacity",
    "pack_block",
    "pack_cellbase_witness",
    "pack_dao_field",
    "pack_epoch_number_with_fraction",
    "pack_header",
    "pack_mol_bytes",
    "pack_raw_header",
    "pack_script",
    "pack_transaction",
    "pack_uncle_block",
    "pack_witness_args",
    "proposal_short_id",
    "reconstruct_cbmt_root",
    "serialized_size_in_block",
    "serialized_size_without_uncle_proposals",
    "sign_secp256k1_tx",
    "siphash24",
    "submit_block_without_verify",
    "unpack_block",
    "unpack_cellbase_witness",
    "unpack_dao_field",
    "unpack_epoch_number_with_fraction",
    "unpack_header_208b",
    "unpack_mol_bytes",
    "unpack_script",
    "unpack_transaction",
    "unpack_uncle_block",
    "unpack_witness_args",
    "wait_tx_pool_synced",
    "wait_until",
    "write_custom_chain_spec",
]


# ---------------------------------------------------------------------------
# 1. Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DaoFieldStats:
    """Decoded 32-byte little-endian `header.dao = (c_i, ar_i, s_i, u_i)`."""

    c_total: int
    ar_accumulated: int
    s_secondary: int
    u_occupied: int


@dataclass(frozen=True)
class DaoGenesisContext:
    """Discovered dev-chain NervosDAO system dep and type script context."""

    dev_ctx: DevGenesisContext
    dao_type_hash: str
    dao_cell_dep: Dict[str, Any]
    dao_type_script: Dict[str, str]


@dataclass(frozen=True)
class DaoWithdrawP1Params:  # pylint: disable=too-many-instance-attributes
    """Parameters for constructing a NervosDAO Phase 1 withdrawal transaction."""

    dao_ctx: DaoGenesisContext
    deposit_cell: InputCell
    deposit_block_hash: str
    deposit_block_number: int
    fee: int = 5_000
    extra_inputs: Sequence[InputCell] = ()
    private_key: Optional[str] = None
    output_lock: Optional[Dict[str, str]] = None


@dataclass(frozen=True)
class DaoWithdrawP2Params:  # pylint: disable=too-many-instance-attributes
    """Parameters for constructing a NervosDAO Phase 2 withdrawal transaction."""

    dao_ctx: DaoGenesisContext
    phase1_cell: InputCell
    deposit_block_hash: str
    withdraw_block_hash: str
    deposit_epoch: int
    withdraw_epoch: int
    withdraw_capacity: int
    private_key: Optional[str] = None
    output_lock: Optional[Dict[str, str]] = None


@dataclass(frozen=True)
class PureBlockBuildOptions:  # pylint: disable=too-many-instance-attributes
    """Options for pure-function `build_block_from_template_pure`."""

    include_transactions: bool = True
    include_proposals: bool = True
    include_uncles: bool = True
    extra_transactions: Sequence[Dict[str, Any]] = ()
    extra_proposals: Sequence[str] = ()
    extra_uncles: Sequence[Dict[str, Any]] = ()
    version: Optional[str] = None
    timestamp_ms: Optional[int] = None
    nonce: str = "0x0"
    dao: Optional[str] = None
    extension: Optional[str] = None
    keep_template_extension: bool = True
    use_zero_roots: bool = False
    cellbase_witness_message: Optional[bytes] = None
    cellbase_lock: Optional[Dict[str, str]] = None


@dataclass(frozen=True)
class SideChainBlockOptions:  # pylint: disable=too-many-instance-attributes
    """Options for constructing a competing side-chain block on `parent_hash`."""

    nonce: Optional[str] = None
    timestamp_ms: Optional[int] = None
    dao: Optional[str] = None
    extra_transactions: Sequence[Dict[str, Any]] = ()
    extra_proposals: Sequence[str] = ()
    extra_uncles: Sequence[Dict[str, Any]] = ()
    extension: Optional[str] = None
    recalc_dao: bool = True


@dataclass(frozen=True)
class DualNodeForkSpec:
    """Parameters for creating a controlled fork between two CKB nodes."""

    blocks_a: int = 1
    blocks_b: int = 2
    nonce_a: str = "0x11"
    nonce_b: str = "0x22"
    reconnect: bool = False
    timeout: float = 20.0


@dataclass(frozen=True)
class DualNodeForkResult:
    """Result summary of a controlled dual-node fork."""

    fork_point_height: int
    fork_point_hash: str
    branch_a_hashes: Tuple[str, ...]
    branch_b_hashes: Tuple[str, ...]


# ---------------------------------------------------------------------------
# 2. Internal Hex / Molecule Table Helpers
# ---------------------------------------------------------------------------


_STRICT_HEX_BYTES_RE = re.compile(r"\A0x(?:[0-9a-fA-F]{2})*\Z")
_STRICT_HEX_UINT_RE = re.compile(r"\A0x[0-9a-fA-F]+\Z")
_WIRE_H256_RE = re.compile(r"\A0x[0-9a-f]{64}\Z")
_WIRE_HEX_BYTES_RE = re.compile(r"\A0x(?:[0-9a-f]{2})*\Z")
_WIRE_HEX_UINT_RE = re.compile(r"\A0x(?:0|[1-9a-f][0-9a-f]*)\Z")
_VALID_HASH_TYPES = frozenset(("data", "type", "data1", "data2"))
_SCRIPT_KEYS = frozenset(("code_hash", "hash_type", "args"))
_CELL_OUTPUT_KEYS = frozenset(("capacity", "lock", "type"))
_OUT_POINT_KEYS = frozenset(("tx_hash", "index"))


def _hex_bytes(value: str, expected_len: Optional[int] = None) -> bytes:
    if not isinstance(value, str) or not _STRICT_HEX_BYTES_RE.fullmatch(value):
        raise ValueError(f"Invalid 0x even-length hex string: {value!r}")
    raw = bytes.fromhex(value[2:])
    if expected_len is not None and len(raw) != expected_len:
        raise ValueError(f"Expected {expected_len} bytes, got {len(raw)}")
    return raw


def _parse_uint(value: Any, max_bits: int = 64) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Expected uint, got bool: {value!r}")
    if isinstance(value, int) and value >= 0:
        parsed = value
    elif isinstance(value, str) and _STRICT_HEX_UINT_RE.fullmatch(value):
        parsed = int(value, 16)
    else:
        raise ValueError(f"Invalid uint value: {value!r}")
    if parsed >= (1 << max_bits):
        raise ValueError(f"Value {parsed} exceeds u{max_bits}::MAX")
    return parsed


def _pack_mol_table(fields: Sequence[bytes]) -> bytes:
    pos = 4 * (1 + len(fields))
    offsets: List[int] = []
    for item in fields:
        offsets.append(pos)
        pos += len(item)
    return struct.pack(f"<{1 + len(fields)}I", pos, *offsets) + b"".join(fields)


def _unpack_mol_table(raw: bytes, expected_fields: Optional[int] = None) -> List[bytes]:
    total = len(raw)
    if total < 4 or struct.unpack_from("<I", raw, 0)[0] != total:
        raise ValueError(f"Invalid Molecule table header (len={total})")
    if total == 4:
        if expected_fields not in (None, 0):
            raise ValueError(f"Expected {expected_fields} fields in empty table")
        return []
    first = struct.unpack_from("<I", raw, 4)[0] if total >= 8 else 0
    if first < 8 or first % 4 != 0 or first > total:
        raise ValueError(f"Invalid Molecule table first offset: {first}")
    count = (first // 4) - 1
    if expected_fields is not None and count != expected_fields:
        raise ValueError(
            f"Molecule table field count mismatch: {count} != {expected_fields}"
        )
    offsets = list(struct.unpack_from(f"<{count}I", raw, 4))
    if offsets[0] != first or offsets != sorted(offsets) or offsets[-1] > total:
        raise ValueError(f"Invalid Molecule table offsets: {offsets}")
    return [raw[start:end] for start, end in zip(offsets, offsets[1:] + [total])]


def _pack_mol_fixvec(items: Sequence[bytes]) -> bytes:
    return struct.pack("<I", len(items)) + b"".join(items)


def _unpack_mol_fixvec(raw: bytes, item_size: int) -> List[bytes]:
    if len(raw) < 4:
        raise ValueError(f"Molecule FixVec too short: {len(raw)}")
    count = struct.unpack_from("<I", raw, 0)[0]
    if 4 + count * item_size != len(raw):
        raise ValueError(
            f"Molecule FixVec size mismatch: count={count}, item={item_size}, len={len(raw)}"
        )
    return [raw[4 + i * item_size : 4 + (i + 1) * item_size] for i in range(count)]


def _strip_tx_hash(tx_dict: Dict[str, Any]) -> Dict[str, Any]:
    return {k: deepcopy(v) for k, v in tx_dict.items() if k != "hash"}


def _strip_header_hash(header_dict: Dict[str, Any]) -> Dict[str, Any]:
    return {k: header_dict[k] for k in header_dict if k != "hash"}


# ---------------------------------------------------------------------------
# 3. Fixed 208B Molecule `struct Header`, `UncleBlock`, `Block` / `BlockV1`
# ---------------------------------------------------------------------------


def pack_raw_header(header: Dict[str, Any]) -> bytes:
    """Pack Molecule `struct RawHeader` (192 bytes, `blockchain.mol:71-82`)."""
    raw = (
        struct.pack(
            "<IIQQQ",
            _parse_uint(header["version"], 32),
            _parse_uint(header["compact_target"], 32),
            _parse_uint(header["timestamp"], 64),
            _parse_uint(header["number"], 64),
            _parse_uint(header["epoch"], 64),
        )
        + _hex_bytes(header["parent_hash"], 32)
        + _hex_bytes(header["transactions_root"], 32)
        + _hex_bytes(header["proposals_hash"], 32)
        + _hex_bytes(header["extra_hash"], 32)
        + _hex_bytes(header["dao"], 32)
    )
    if len(raw) != RAW_HEADER_BYTES:
        raise AssertionError(f"RawHeader length {len(raw)} != {RAW_HEADER_BYTES}")
    return raw


def pack_header(header: Dict[str, Any]) -> bytes:
    """Pack Molecule `struct Header` (fixed 208 bytes, `blockchain.mol:84-87`)."""
    nonce_int = _parse_uint(header["nonce"], 128)
    raw = pack_raw_header(header) + nonce_int.to_bytes(16, "little")
    if len(raw) != HEADER_MOLECULE_BYTES:
        raise AssertionError(f"Header length {len(raw)} != {HEADER_MOLECULE_BYTES}")
    return raw


def unpack_header_208b(raw: bytes, include_hash: bool = False) -> Dict[str, str]:
    """Decode fixed 208-byte Molecule `struct Header` into JSON-RPC dict."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != HEADER_MOLECULE_BYTES:
        raise ValueError(
            f"Molecule struct Header must be exactly {HEADER_MOLECULE_BYTES} bytes, "
            f"got {len(raw) if isinstance(raw, (bytes, bytearray)) else type(raw).__name__}"
        )
    version, compact_target, timestamp, number, epoch = struct.unpack_from(
        "<IIQQQ", raw, 0
    )
    nonce = int.from_bytes(raw[192:208], "little")
    decoded = {
        "version": hex(version),
        "compact_target": hex(compact_target),
        "timestamp": hex(timestamp),
        "number": hex(number),
        "epoch": hex(epoch),
        "parent_hash": "0x" + raw[32:64].hex(),
        "transactions_root": "0x" + raw[64:96].hex(),
        "proposals_hash": "0x" + raw[96:128].hex(),
        "extra_hash": "0x" + raw[128:160].hex(),
        "dao": "0x" + raw[160:192].hex(),
        "nonce": hex(nonce),
    }
    if include_hash:
        decoded["hash"] = ckb_blake2b_hex(bytes(raw))
    return decoded


def calc_header_hash(header: Dict[str, Any]) -> str:
    """Compute exact CKB block header hash (`blake2b_256(pack_header(header))`)."""
    return ckb_blake2b_hex(pack_header(header))


def pack_uncle_block(uncle: Dict[str, Any]) -> bytes:
    """Pack Molecule `table UncleBlock` (`header` + `ProposalShortIdVec`)."""
    proposals = [_hex_bytes(pid, PROPOSAL_SHORT_ID_BYTES) for pid in uncle["proposals"]]
    return _pack_mol_table([pack_header(uncle["header"]), _pack_mol_fixvec(proposals)])


def unpack_uncle_block(raw: bytes, include_hash: bool = True) -> Dict[str, Any]:
    """Unpack Molecule `table UncleBlock` into JSON-RPC dict."""
    header_raw, props_raw = _unpack_mol_table(raw, 2)
    return {
        "header": unpack_header_208b(header_raw, include_hash=include_hash),
        "proposals": [
            "0x" + item.hex()
            for item in _unpack_mol_fixvec(props_raw, PROPOSAL_SHORT_ID_BYTES)
        ],
    }


def pack_block(block: Dict[str, Any]) -> bytes:
    """Pack Molecule `table Block` (4 fields) or `table BlockV1` (5 fields w/ extension)."""
    header_raw = pack_header(block["header"])
    uncles_raw = _pack_mol_table([pack_uncle_block(u) for u in block["uncles"]])
    txs_raw = _pack_mol_table([pack_transaction(t) for t in block["transactions"]])
    props_raw = _pack_mol_fixvec(
        [_hex_bytes(pid, PROPOSAL_SHORT_ID_BYTES) for pid in block["proposals"]]
    )
    fields = [header_raw, uncles_raw, txs_raw, props_raw]
    extension = block.get("extension")
    if extension is not None:
        fields.append(pack_mol_bytes(_hex_bytes(extension)))
    return _pack_mol_table(fields)


def unpack_block(raw: bytes, include_hashes: bool = True) -> Dict[str, Any]:
    """Unpack Molecule `table Block` (4 fields) or `table BlockV1` (5 fields)."""
    fields = _unpack_mol_table(raw)
    if len(fields) not in (4, 5):
        raise ValueError(
            f"Molecule Block/BlockV1 must have 4 or 5 fields, got {len(fields)}"
        )
    header = unpack_header_208b(fields[0], include_hash=include_hashes)
    uncles = [
        unpack_uncle_block(u_raw, include_hash=include_hashes)
        for u_raw in _unpack_mol_table(fields[1])
    ]
    txs: List[Dict[str, Any]] = []
    for tx_raw in _unpack_mol_table(fields[2]):
        tx_dict = unpack_transaction(tx_raw)
        if include_hashes:
            tx_dict["hash"] = calc_tx_hash(tx_dict)
        txs.append(tx_dict)
    proposals = [
        "0x" + item.hex()
        for item in _unpack_mol_fixvec(fields[3], PROPOSAL_SHORT_ID_BYTES)
    ]
    block_dict: Dict[str, Any] = {
        "header": header,
        "uncles": uncles,
        "transactions": txs,
        "proposals": proposals,
    }
    if len(fields) == 5:
        block_dict["extension"] = "0x" + unpack_mol_bytes(fields[4]).hex()
    return block_dict


def serialized_size_without_uncle_proposals(block: Dict[str, Any]) -> int:
    """Compute exact CKB `BlockView::data().serialized_size_without_uncle_proposals()`."""
    uncles_prop_bytes = sum(
        len(uncle.get("proposals", [])) * PROPOSAL_SHORT_ID_BYTES
        for uncle in block.get("uncles", [])
    )
    return len(pack_block(block)) - uncles_prop_bytes


def pack_cellbase_witness(lock: Dict[str, Any], message: bytes = b"") -> bytes:
    """Pack Molecule `table CellbaseWitness { lock: Script, message: Bytes }`."""
    return _pack_mol_table([pack_script(lock), pack_mol_bytes(message)])


def unpack_cellbase_witness(raw: bytes) -> Tuple[Dict[str, str], bytes]:
    """Unpack Molecule `table CellbaseWitness` into `(lock_dict, message_bytes)`."""
    lock_raw, msg_raw = _unpack_mol_table(raw, 2)
    return unpack_script(lock_raw), unpack_mol_bytes(msg_raw)


def build_versionbits_message(
    signal_bits: Sequence[int], extra_message: bytes = b""
) -> bytes:
    """Build RFC0043 `CellbaseWitness.message` (4B LE bitmask + optional suffix)."""
    mask = 0
    for bit in signal_bits:
        if not 0 <= bit <= 28:
            raise ValueError(f"RFC0043 signal bit out of range 0..=28: {bit}")
        mask |= 1 << bit
    return struct.pack("<I", mask) + extra_message


# ---------------------------------------------------------------------------
# 4. CBMT Merkle Tree & Block Header Commitment Oracles
# ---------------------------------------------------------------------------


def calc_cbmt_root(hashes: Sequence[bytes]) -> bytes:
    """Compute Complete Binary Merkle Tree root matching `merkle-cbt 0.3.2`."""
    if not hashes:
        return b"\x00" * 32
    for item in hashes:
        if len(item) != 32:
            raise ValueError(f"CBMT leaf must be 32 bytes, got {len(item)}")
    nodes = [b""] * (len(hashes) - 1) + list(hashes)
    for idx in range(len(hashes) - 2, -1, -1):
        nodes[idx] = ckb_blake2b(nodes[2 * idx + 1] + nodes[2 * idx + 2])
    return nodes[0]


def _validate_cbmt_proof_inputs(
    indices: Sequence[int],
    leaves: Sequence[bytes],
    lemmas: Sequence[bytes],
) -> None:
    if not indices or len(indices) != len(leaves):
        raise ValueError("indices and leaves must be non-empty and equal length")
    if len(set(indices)) != len(indices):
        raise ValueError(f"Duplicate CBMT proof indices: {indices!r}")
    if any(len(leaf) != 32 for leaf in leaves):
        raise ValueError("All CBMT leaves must be 32 bytes")
    if any(len(lemma) != 32 for lemma in lemmas):
        raise ValueError("All CBMT lemmas must be 32 bytes")


def reconstruct_cbmt_root(
    indices: Sequence[int],
    leaves: Sequence[bytes],
    lemmas: Sequence[bytes],
) -> bytes:
    """Independently reconstruct CBMT root from `(indices, leaves, lemmas)`."""
    _validate_cbmt_proof_inputs(indices, leaves, lemmas)
    pairs = sorted(zip(indices, leaves), key=lambda item: item[0], reverse=True)
    queue: deque = deque(pairs)
    lemmas_iter = iter(lemmas)

    while queue:
        idx, node = queue.popleft()
        if idx == 0:
            if queue:
                raise ValueError("Unexpected remaining nodes after reaching CBMT root")
            if next(lemmas_iter, None) is not None:
                raise ValueError("Unused trailing lemmas in CBMT proof")
            return node
        if idx < 0:
            raise ValueError(f"Negative CBMT index: {idx}")
        if idx & 1 == 0:
            left = (
                queue.popleft()[1]
                if queue and queue[0][0] == idx - 1
                else next(lemmas_iter, None)
            )
            if left is None:
                raise ValueError(f"Missing left lemma for CBMT node {idx}")
            parent_node = ckb_blake2b(left + node)
        else:
            right = next(lemmas_iter, None)
            if right is None:
                raise ValueError(f"Missing right lemma for CBMT node {idx}")
            parent_node = ckb_blake2b(node + right)
        queue.append(((idx - 1) >> 1, parent_node))

    raise ValueError("CBMT proof reconstruction terminated without reaching root")


def calc_transactions_root(txs: Sequence[Dict[str, Any]]) -> str:
    """Compute `blake2b(cbmt_root(tx_hashes) || cbmt_root(witness_hashes))`."""
    raw_hashes = [_hex_bytes(calc_tx_hash(tx), 32) for tx in txs]
    wit_hashes = [_hex_bytes(calc_witness_hash(tx), 32) for tx in txs]
    return ckb_blake2b_hex(calc_cbmt_root(raw_hashes) + calc_cbmt_root(wit_hashes))


def calc_proposals_hash(proposals: Sequence[str]) -> str:
    """Compute `proposals_hash` (`ZERO_H256` if empty else `blake2b(concat)`)."""
    if not proposals:
        return ZERO_H256
    return ckb_blake2b_hex(
        b"".join(_hex_bytes(pid, PROPOSAL_SHORT_ID_BYTES) for pid in proposals)
    )


def calc_uncles_hash(uncles: Sequence[Dict[str, Any]]) -> str:
    """Compute `uncles_hash` (`ZERO_H256` if empty else `blake2b(concat header hashes)`)."""
    if not uncles:
        return ZERO_H256
    return ckb_blake2b_hex(
        b"".join(_hex_bytes(calc_header_hash(u["header"]), 32) for u in uncles)
    )


def calc_extra_hash(
    uncles: Sequence[Dict[str, Any]], extension: Optional[str] = None
) -> str:
    """Compute `extra_hash` (`uncles_hash` or `blake2b(uncles_hash || blake2b(ext))`)."""
    uncles_hash = calc_uncles_hash(uncles)
    if extension is None:
        return uncles_hash
    ext_bytes = _hex_bytes(extension)
    return ckb_blake2b_hex(_hex_bytes(uncles_hash, 32) + ckb_blake2b(ext_bytes))


# ---------------------------------------------------------------------------
# 5. GCS `BlockFilter` Pure-Python Oracle (`FIND-CH-12`, `INV-CHAIN-04`)
# ---------------------------------------------------------------------------


def _rotl64(val: int, bits: int) -> int:
    return ((val << bits) | (val >> (64 - bits))) & 0xFFFFFFFFFFFFFFFF


def _sipround(
    state0: int, state1: int, state2: int, state3: int
) -> Tuple[int, int, int, int]:
    state0 = (state0 + state1) & 0xFFFFFFFFFFFFFFFF
    state1 = _rotl64(state1, 13) ^ state0
    state0 = _rotl64(state0, 32)
    state2 = (state2 + state3) & 0xFFFFFFFFFFFFFFFF
    state3 = _rotl64(state3, 16) ^ state2
    state0 = (state0 + state3) & 0xFFFFFFFFFFFFFFFF
    state3 = _rotl64(state3, 21) ^ state0
    state2 = (state2 + state1) & 0xFFFFFFFFFFFFFFFF
    state1 = _rotl64(state1, 17) ^ state2
    state2 = _rotl64(state2, 32)
    return state0, state1, state2, state3


def siphash24(data: bytes, key0: int = 0, key1: int = 0) -> int:
    """Pure-Python SipHash-2-4 matching Rust `SipHasher24Builder::new(k0, k1)`."""
    state0 = 0x736F6D6570736575 ^ (key0 & 0xFFFFFFFFFFFFFFFF)
    state1 = 0x646F72616E646F6D ^ (key1 & 0xFFFFFFFFFFFFFFFF)
    state2 = 0x6C7967656E657261 ^ (key0 & 0xFFFFFFFFFFFFFFFF)
    state3 = 0x7465646279746573 ^ (key1 & 0xFFFFFFFFFFFFFFFF)
    length = len(data)
    full_end = (length // 8) * 8
    for offset in range(0, full_end, 8):
        word = struct.unpack_from("<Q", data, offset)[0]
        state3 ^= word
        state0, state1, state2, state3 = _sipround(state0, state1, state2, state3)
        state0, state1, state2, state3 = _sipround(state0, state1, state2, state3)
        state0 ^= word
    tail = (length & 0xFF) << 56
    for idx, byte_val in enumerate(data[full_end:]):
        tail |= byte_val << (8 * idx)
    state3 ^= tail
    state0, state1, state2, state3 = _sipround(state0, state1, state2, state3)
    state0, state1, state2, state3 = _sipround(state0, state1, state2, state3)
    state0 ^= tail
    state2 ^= 0xFF
    for _ in range(4):
        state0, state1, state2, state3 = _sipround(state0, state1, state2, state3)
    return state0 ^ state1 ^ state2 ^ state3


def calc_block_filter_hash(parent_filter_hash: str, filter_data_hex: str) -> str:
    """Compute `blake2b_256(parent_filter_hash || blake2b_256(filter.data))`."""
    inner = ckb_blake2b(_hex_bytes(filter_data_hex))
    parent = _hex_bytes(parent_filter_hash, 32)
    return ckb_blake2b_hex(parent + inner)


def gcs_hash_to_range(item: bytes, count: int, modulus: int = GCS_M) -> int:
    """Map `item` to `[0, count * modulus)` via SipHash-2-4(0, 0) fast-range."""
    return (siphash24(item, 0, 0) * (count * modulus)) >> 64


def decode_gcs_filter(
    filter_data: Union[str, bytes], p_bits: int = GCS_P
) -> Tuple[int, List[int]]:
    """Decode CKB Golomb-Coded Set filter (`u64` LE count + MSB-first Golomb-Rice)."""
    raw = (
        _hex_bytes(filter_data) if isinstance(filter_data, str) else bytes(filter_data)
    )
    if len(raw) < 8:
        raise ValueError(f"GCS filter too short (< 8 bytes): {len(raw)}")
    count = struct.unpack_from("<Q", raw, 0)[0]
    body = raw[8:]
    if count == 0:
        if body:
            raise ValueError(f"Empty GCS filter has trailing bytes: {len(body)}")
        return 0, []

    total_bits = len(body) * 8
    pos = 0
    values: List[int] = []
    acc = 0

    def _read_bit(bit_pos: int) -> int:
        return (body[bit_pos >> 3] >> (7 - (bit_pos & 7))) & 1

    for _ in range(count):
        quotient = 0
        while True:
            if pos >= total_bits:
                raise ValueError("Truncated GCS filter bitstream in unary quotient")
            bit = _read_bit(pos)
            pos += 1
            if bit == 0:
                break
            quotient += 1
        if pos + p_bits > total_bits:
            raise ValueError("Truncated GCS filter bitstream in remainder")
        rem = 0
        for _ in range(p_bits):
            rem = (rem << 1) | _read_bit(pos)
            pos += 1
        acc += (quotient << p_bits) | rem
        values.append(acc)

    if total_bits - pos >= 8:
        raise ValueError(
            f"Excess trailing bytes in GCS filter ({total_bits - pos} bits)"
        )
    for pad_pos in range(pos, total_bits):
        if _read_bit(pad_pos) != 0:
            raise ValueError("Non-zero padding bit in GCS filter tail")
    return count, values


def _coerce_filter_item(item: Union[str, bytes]) -> bytes:
    return _hex_bytes(item) if isinstance(item, str) else bytes(item)


def gcs_contains(filter_data: Union[str, bytes], item: Union[str, bytes]) -> bool:
    """Return True if `item` (script hash hex or bytes) matches the GCS filter."""
    count, values = decode_gcs_filter(filter_data)
    if count == 0:
        return False
    target = gcs_hash_to_range(_coerce_filter_item(item), count)
    return target in set(values)


def gcs_match_any(
    filter_data: Union[str, bytes], items: Sequence[Union[str, bytes]]
) -> bool:
    """Return True if ANY item in `items` matches the GCS filter."""
    count, values = decode_gcs_filter(filter_data)
    if count == 0 or not items:
        return False
    val_set = set(values)
    return any(
        gcs_hash_to_range(_coerce_filter_item(item), count) in val_set for item in items
    )


def _validate_script_wire(script: Any, label: str) -> Dict[str, Any]:
    if not isinstance(script, dict) or set(script.keys()) != _SCRIPT_KEYS:
        raise ValueError(f"{label}: invalid Script keys: {script!r}")
    code_hash = script["code_hash"]
    if not isinstance(code_hash, str) or not _WIRE_H256_RE.fullmatch(code_hash):
        raise ValueError(f"{label}.code_hash: invalid wire H256: {code_hash!r}")
    hash_type = script["hash_type"]
    if not isinstance(hash_type, str) or hash_type not in _VALID_HASH_TYPES:
        raise ValueError(f"{label}.hash_type: invalid hash_type: {hash_type!r}")
    args = script["args"]
    if not isinstance(args, str) or not _WIRE_HEX_BYTES_RE.fullmatch(args):
        raise ValueError(f"{label}.args: invalid wire hex bytes: {args!r}")
    return script


def _validate_cell_output_wire(out: Any, label: str) -> Dict[str, Any]:
    if not isinstance(out, dict) or set(out.keys()) != _CELL_OUTPUT_KEYS:
        raise ValueError(f"{label}: invalid CellOutput keys: {out!r}")
    cap = out["capacity"]
    if (
        not isinstance(cap, str)
        or not _WIRE_HEX_UINT_RE.fullmatch(cap)
        or int(cap, 16) >= (1 << 64)
    ):
        raise ValueError(f"{label}.capacity: invalid wire Uint64: {cap!r}")
    _validate_script_wire(out["lock"], f"{label}.lock")
    if out["type"] is not None:
        _validate_script_wire(out["type"], f"{label}.type")
    return out


def _add_output_script_hashes(out: Any, hashes: Set[str], label: str) -> None:
    valid_out = _validate_cell_output_wire(out, label)
    hashes.add(calc_script_hash(valid_out["lock"]))
    if valid_out["type"] is not None:
        hashes.add(calc_script_hash(valid_out["type"]))


def _resolve_input_prev_output(
    client: Any,
    tx_cache: Dict[str, Dict[str, Any]],
    inp: Any,
    label: str,
) -> Dict[str, Any]:
    if not isinstance(inp, dict) or not isinstance(inp.get("previous_output"), dict):
        raise ValueError(f"{label}: malformed input: {inp!r}")
    prev_op = inp["previous_output"]
    if set(prev_op.keys()) != _OUT_POINT_KEYS:
        raise ValueError(f"{label}: invalid previous_output keys: {prev_op!r}")
    prev_h = prev_op["tx_hash"]
    if not isinstance(prev_h, str) or not _WIRE_H256_RE.fullmatch(prev_h):
        raise ValueError(f"{label}: invalid previous_output.tx_hash: {prev_h!r}")
    raw_idx = prev_op["index"]
    if (
        not isinstance(raw_idx, str)
        or not _WIRE_HEX_UINT_RE.fullmatch(raw_idx)
        or int(raw_idx, 16) >= (1 << 32)
    ):
        raise ValueError(f"{label}: invalid previous_output.index: {raw_idx!r}")
    prev_idx = int(raw_idx, 16)
    if prev_h not in tx_cache:
        tx_resp = client.get_transaction(prev_h, "0x2", False)
        if not isinstance(tx_resp, dict) or not isinstance(
            tx_resp.get("transaction"), dict
        ):
            raise ValueError(
                f"{label}: missing parent transaction {prev_h}: {tx_resp!r}"
            )
        tx_cache[prev_h] = tx_resp["transaction"]
    prev_outs = tx_cache[prev_h].get("outputs")
    if not isinstance(prev_outs, list) or not 0 <= prev_idx < len(prev_outs):
        raise ValueError(
            f"{label}: previous_output index {prev_idx} out of range for {prev_h}"
        )
    return _validate_cell_output_wire(prev_outs[prev_idx], f"{label}.prev_out")


def collect_block_filter_script_hashes(client: Any, block: Dict[str, Any]) -> Set[str]:
    """Collect all script hashes guaranteed to be in `BlockFilter` (`INV-CHAIN-04`).

    Includes all output lock/type script hashes of every transaction (including
    cellbase) and all consumed input cell lock/type script hashes of non-cellbase
    transactions (resolved via `get_transaction`).
    """
    if not isinstance(block, dict) or not isinstance(block.get("transactions"), list):
        raise ValueError(
            f"Malformed block in collect_block_filter_script_hashes: {block!r}"
        )
    hashes: Set[str] = set()
    tx_cache: Dict[str, Dict[str, Any]] = {}
    for tx_idx, tx_obj in enumerate(block["transactions"]):
        if not isinstance(tx_obj, dict) or not isinstance(tx_obj.get("outputs"), list):
            raise ValueError(f"block.transactions[{tx_idx}] malformed: {tx_obj!r}")
        for out_idx, out in enumerate(tx_obj["outputs"]):
            _add_output_script_hashes(out, hashes, f"tx[{tx_idx}].outputs[{out_idx}]")
        if tx_idx == 0:
            continue
        if not isinstance(tx_obj.get("inputs"), list):
            raise ValueError(f"block.transactions[{tx_idx}].inputs must be list")
        for inp_idx, inp in enumerate(tx_obj["inputs"]):
            prev_out = _resolve_input_prev_output(
                client, tx_cache, inp, f"tx[{tx_idx}].inputs[{inp_idx}]"
            )
            _add_output_script_hashes(
                prev_out, hashes, f"tx[{tx_idx}].inputs[{inp_idx}].prev_out"
            )
    return hashes


# ---------------------------------------------------------------------------
# 6. Epoch / DAO Codec & NervosDAO Transaction Builders (`INV-CHAIN-09`)
# ---------------------------------------------------------------------------


def pack_epoch_number_with_fraction(number: int, index: int, length: int) -> int:
    """Encode `(number, index, length)` into 56-bit `EpochNumberWithFraction`."""
    return (
        (number & ((1 << 24) - 1))
        | ((index & ((1 << 16) - 1)) << 24)
        | ((length & ((1 << 16) - 1)) << 40)
    )


def unpack_epoch_number_with_fraction(packed_val: int) -> Tuple[int, int, int]:
    """Decode `EpochNumberWithFraction` -> `(number, index, length)`."""
    number = packed_val & ((1 << 24) - 1)
    index = (packed_val >> 24) & ((1 << 16) - 1)
    length = (packed_val >> 40) & ((1 << 16) - 1)
    return number, index, length


def pack_dao_field(stats: DaoFieldStats) -> str:
    """Encode `(c, ar, s, u)` into 32-byte little-endian `header.dao` hex."""
    return (
        "0x"
        + struct.pack(
            "<4Q",
            stats.c_total,
            stats.ar_accumulated,
            stats.s_secondary,
            stats.u_occupied,
        ).hex()
    )


def unpack_dao_field(dao_hex: str) -> DaoFieldStats:
    """Decode 32-byte little-endian `header.dao` into `DaoFieldStats(c, ar, s, u)`."""
    raw = _hex_bytes(dao_hex, 32)
    c_val, ar_val, s_val, u_val = struct.unpack("<4Q", raw)
    return DaoFieldStats(c_val, ar_val, s_val, u_val)


def calc_dao_maximum_withdraw_oracle(
    capacity: int,
    occupied: int,
    deposit_ar: int,
    withdraw_ar: int,
) -> int:
    """Independent `INV-CHAIN-09` exact per-Shannon DAO withdraw formula."""
    if deposit_ar <= 0:
        raise ValueError(f"deposit_ar must be > 0, got {deposit_ar}")
    if withdraw_ar < 0:
        raise ValueError(f"withdraw_ar must be >= 0, got {withdraw_ar}")
    if occupied < 0 or capacity < occupied:
        raise ValueError(f"capacity ({capacity}) must be >= occupied ({occupied}) >= 0")
    counted = capacity - occupied
    return occupied + (counted * withdraw_ar) // deposit_ar


def calc_dao_withdraw_since(
    deposit_epoch_packed: int, withdraw_epoch_packed: int
) -> int:
    """Compute exact RFC0023 NervosDAO Phase 2 `since` lock value (180-epoch cycles)."""
    d_num, d_idx, d_len = unpack_epoch_number_with_fraction(deposit_epoch_packed)
    w_num, w_idx, w_len = unpack_epoch_number_with_fraction(withdraw_epoch_packed)
    if d_len == 0:
        d_len = 1
    if w_len == 0:
        w_len = 1
    epoch_diff = w_num - d_num
    if w_idx * d_len > d_idx * w_len:
        epoch_diff += 1
    cycles = max(1, (epoch_diff + DAO_LOCK_PERIOD_EPOCHS - 1) // DAO_LOCK_PERIOD_EPOCHS)
    target_epoch = d_num + cycles * DAO_LOCK_PERIOD_EPOCHS
    return SINCE_EPOCH_FLAG | pack_epoch_number_with_fraction(
        target_epoch, d_idx, d_len
    )


def discover_dao_context(client: Any) -> DaoGenesisContext:
    """Discover genesis NervosDAO system cell_dep and type script on a dev node."""
    dev_ctx = discover_dev_context(client)
    consensus = client.get_consensus()
    dao_type_hash = consensus["dao_type_hash"]
    genesis = client.get_block_by_number("0x0")
    cellbase = genesis["transactions"][0]
    dao_idx: Optional[int] = None
    for idx, out in enumerate(cellbase["outputs"]):
        out_type = out.get("type")
        if out_type is not None and calc_script_hash(out_type) == dao_type_hash:
            dao_idx = idx
            break
    if dao_idx is None:
        raise RuntimeError(
            f"Failed to locate NervosDAO system cell with type_hash={dao_type_hash}"
        )
    return DaoGenesisContext(
        dev_ctx=dev_ctx,
        dao_type_hash=dao_type_hash,
        dao_cell_dep={
            "out_point": {"tx_hash": cellbase["hash"], "index": hex(dao_idx)},
            "dep_type": "code",
        },
        dao_type_script={
            "code_hash": dao_type_hash,
            "hash_type": "type",
            "args": "0x",
        },
    )


def build_dao_deposit_tx(
    dao_ctx: DaoGenesisContext,
    source_cell: InputCell,
    deposit_capacity: int,
    fee: int = 5_000,
    private_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct a valid NervosDAO deposit transaction (output[0] = DAO cell)."""
    change_cap = source_cell.capacity - deposit_capacity - fee
    if change_cap < 0:
        raise ValueError(
            f"Insufficient source capacity {source_cell.capacity} for deposit {deposit_capacity}"
        )
    outputs = [
        OutputSpec(
            capacity=deposit_capacity,
            lock=dict(source_cell.lock),
            type_script=dict(dao_ctx.dao_type_script),
            data="0x" + ("00" * 8),
        )
    ]
    if change_cap > 0:
        outputs.append(OutputSpec(capacity=change_cap, lock=dict(source_cell.lock)))
    return build_transfer_tx(
        TxBuildParams(
            inputs=[source_cell],
            fee=fee,
            outputs=outputs,
            cell_deps=[dao_ctx.dev_ctx.secp256k1_dep_group, dao_ctx.dao_cell_dep],
            private_key=private_key,
            sign=private_key is not None,
        )
    )


def build_dao_withdraw_p1_tx(params: DaoWithdrawP1Params) -> Dict[str, Any]:
    """Construct a NervosDAO Phase 1 withdrawal tx (locks withdrawing block height)."""
    all_inputs = [params.deposit_cell, *params.extra_inputs]
    total_in = sum(cell.capacity for cell in all_inputs)
    change_cap = total_in - params.deposit_cell.capacity - params.fee
    if change_cap < 0:
        raise ValueError(
            f"Phase 1 requires extra input capacity to cover fee={params.fee}"
        )
    out_lock = dict(params.output_lock or params.deposit_cell.lock)
    p1_data = "0x" + struct.pack("<Q", params.deposit_block_number).hex()
    outputs = [
        OutputSpec(
            capacity=params.deposit_cell.capacity,
            lock=out_lock,
            type_script=dict(params.dao_ctx.dao_type_script),
            data=p1_data,
        )
    ]
    if change_cap > 0:
        outputs.append(OutputSpec(capacity=change_cap, lock=dict(all_inputs[-1].lock)))
    return build_transfer_tx(
        TxBuildParams(
            inputs=all_inputs,
            fee=params.fee,
            outputs=outputs,
            cell_deps=[
                params.dao_ctx.dev_ctx.secp256k1_dep_group,
                params.dao_ctx.dao_cell_dep,
            ],
            header_deps=[params.deposit_block_hash],
            private_key=params.private_key,
            sign=params.private_key is not None,
        )
    )


def build_dao_withdraw_p2_tx(params: DaoWithdrawP2Params) -> Dict[str, Any]:
    """Construct a NervosDAO Phase 2 withdrawal tx paying `withdraw_capacity`."""
    since_val = calc_dao_withdraw_since(params.deposit_epoch, params.withdraw_epoch)
    p1_input = replace(params.phase1_cell, since=since_val)
    out_lock = dict(params.output_lock or params.phase1_cell.lock)
    wit0 = "0x" + pack_witness_args(input_type=struct.pack("<Q", 0)).hex()
    return build_transfer_tx(
        TxBuildParams(
            inputs=[p1_input],
            fee=0,
            outputs=[OutputSpec(capacity=params.withdraw_capacity, lock=out_lock)],
            witnesses=[wit0],
            cell_deps=[
                params.dao_ctx.dev_ctx.secp256k1_dep_group,
                params.dao_ctx.dao_cell_dep,
            ],
            header_deps=[params.deposit_block_hash, params.withdraw_block_hash],
            private_key=params.private_key,
            sign=params.private_key is not None,
        )
    )


# ---------------------------------------------------------------------------
# 7. Pure-Function Block, Uncle & Side-Chain Builders (`FIND-CH-17`)
# ---------------------------------------------------------------------------


def build_uncle_from_block(block: Dict[str, Any]) -> Dict[str, Any]:
    """Build a valid `UncleBlock` dict (`{header, proposals}`) from a block view/dict."""
    return {
        "header": _strip_header_hash(block["header"]),
        "proposals": list(block.get("proposals", [])),
    }


def _dedupe_template_txs(
    orig_txs: Sequence[Dict[str, Any]],
    opts: PureBlockBuildOptions,
    cellbase_tx: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    mod_txs: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    if cellbase_tx is not None:
        seen.add(calc_tx_hash(_strip_tx_hash(cellbase_tx)).lower())
    if opts.include_transactions:
        for entry in orig_txs:
            tx_data = _strip_tx_hash(entry["data"])
            tx_h = (entry.get("hash") or calc_tx_hash(tx_data)).lower()
            if tx_h not in seen:
                seen.add(tx_h)
                mod_txs.append({**deepcopy(entry), "data": tx_data, "hash": tx_h})
    added = False
    for extra_tx in opts.extra_transactions:
        tx_data = _strip_tx_hash(extra_tx)
        tx_h = calc_tx_hash(tx_data).lower()
        if tx_h not in seen:
            seen.add(tx_h)
            added = True
            mod_txs.append(
                {
                    "data": tx_data,
                    "hash": tx_h,
                    "cycles": "0x0",
                    "depends": None,
                    "required": False,
                }
            )
    changed = (
        added
        or (not opts.include_transactions and bool(orig_txs))
        or (opts.include_transactions and len(mod_txs) != len(orig_txs))
    )
    return mod_txs, changed


def _prepare_cellbase(
    cellbase_data: Dict[str, Any], opts: PureBlockBuildOptions
) -> Dict[str, Any]:
    cb_tx = _strip_tx_hash(cellbase_data)
    if opts.cellbase_witness_message is not None or opts.cellbase_lock is not None:
        orig_lock, orig_msg = unpack_cellbase_witness(_hex_bytes(cb_tx["witnesses"][0]))
        new_lock = dict(opts.cellbase_lock or orig_lock)
        new_msg = (
            opts.cellbase_witness_message
            if opts.cellbase_witness_message is not None
            else orig_msg
        )
        cb_tx["witnesses"][0] = "0x" + pack_cellbase_witness(new_lock, new_msg).hex()
    return cb_tx


def _collect_template_uncles(
    template: Dict[str, Any], opts: PureBlockBuildOptions
) -> List[Dict[str, Any]]:
    uncles: List[Dict[str, Any]] = []
    if opts.include_uncles:
        for u_entry in template.get("uncles", []):
            uncles.append(
                {
                    "header": _strip_header_hash(u_entry["header"]),
                    "proposals": list(u_entry.get("proposals", [])),
                }
            )
    for extra_u in opts.extra_uncles:
        uncles.append(build_uncle_from_block(extra_u))
    return uncles


def _resolve_template_extension(
    template: Dict[str, Any], opts: PureBlockBuildOptions
) -> Optional[str]:
    if opts.extension is not None:
        return opts.extension
    return template.get("extension") if opts.keep_template_extension else None


def build_block_from_template_pure(
    template: Dict[str, Any], options: Optional[PureBlockBuildOptions] = None
) -> Dict[str, Any]:
    """Assemble a `submit_block` payload without mutating `template` (`FIND-CH-17`).

    Computes genuine `transactions_root`, `proposals_hash`, and `extra_hash` by
    default, preserves `uncles`, and deduplicates `extra_transactions`/`proposals`.
    """
    opts = options or PureBlockBuildOptions()
    cellbase = _prepare_cellbase(template["cellbase"]["data"], opts)
    mod_txs, _ = _dedupe_template_txs(
        template.get("transactions", []), opts, cellbase_tx=cellbase
    )
    txs = [cellbase, *(entry["data"] for entry in mod_txs)]
    proposals: List[str] = (
        list(template.get("proposals", [])) if opts.include_proposals else []
    )
    for pid in opts.extra_proposals:
        if pid not in proposals:
            proposals.append(pid)

    uncles = _collect_template_uncles(template, opts)
    extension = _resolve_template_extension(template, opts)
    tpl_time = int(template.get("current_time", "0x0"), 16)
    timestamp = (
        opts.timestamp_ms
        if opts.timestamp_ms is not None
        else max(int(time.time() * 1000), tpl_time)
    )
    roots = (
        (ZERO_H256, ZERO_H256, ZERO_H256)
        if opts.use_zero_roots
        else (
            calc_transactions_root(txs),
            calc_proposals_hash(proposals),
            calc_extra_hash(uncles, extension),
        )
    )
    return {
        "header": {
            "version": (
                opts.version if opts.version is not None else template["version"]
            ),
            "compact_target": template["compact_target"],
            "timestamp": hex(timestamp),
            "number": template["number"],
            "epoch": template["epoch"],
            "parent_hash": template["parent_hash"],
            "transactions_root": roots[0],
            "proposals_hash": roots[1],
            "extra_hash": roots[2],
            "dao": opts.dao if opts.dao is not None else template["dao"],
            "nonce": opts.nonce,
        },
        "uncles": uncles,
        "transactions": txs,
        "proposals": proposals,
        "extension": extension,
    }


def _recalc_dao_for_pure_opts(
    client: Any, template: Dict[str, Any], opts: PureBlockBuildOptions
) -> Dict[str, Any]:
    if opts.dao is not None:
        return template
    cellbase = _prepare_cellbase(template["cellbase"]["data"], opts)
    mod_txs, changed = _dedupe_template_txs(
        template.get("transactions", []), opts, cellbase_tx=cellbase
    )
    if not changed:
        return template
    mod_tpl = {**deepcopy(template), "transactions": mod_txs}
    resp = client.call_full("calculate_dao_field", [mod_tpl])
    if "result" in resp and resp["result"] is not None:
        mod_tpl["dao"] = resp["result"]
    return mod_tpl


def mine_block_pure(
    client: Any,
    options: Optional[PureBlockBuildOptions] = None,
    timeout: float = 15.0,
) -> str:
    """Mine a single block using `build_block_from_template_pure` and wait sync."""
    opts = options or PureBlockBuildOptions()
    template = _recalc_dao_for_pure_opts(client, client.get_block_template(), opts)
    block = build_block_from_template_pure(template, opts)
    block_hash = client.submit_block(template["work_id"], block)
    target_num = int(template["number"], 16)
    wait_until(
        lambda: client.get_tip_block_number() >= target_num
        and wait_tx_pool_synced(client, timeout=timeout) >= target_num,
        timeout=timeout,
        interval=0.05,
        desc=f"pure block #{target_num} commit & tx_pool sync",
    )
    return block_hash


def generate_block_with_template_pure(
    client: Any, template: Dict[str, Any], timeout: float = 15.0
) -> str:
    """Call `generate_block_with_template` on a deep copy and wait for tip/pool sync."""
    target_num = int(template["number"], 16)
    block_hash = client.generate_block_with_template(deepcopy(template))
    wait_until(
        lambda: client.get_tip_block_number() >= target_num
        and wait_tx_pool_synced(client, timeout=timeout) >= target_num,
        timeout=timeout,
        interval=0.05,
        desc=f"generate_block_with_template #{target_num} sync",
    )
    return block_hash


def submit_block_without_verify(
    client: Any, block: Dict[str, Any], broadcast: bool = False
) -> Optional[str]:
    """Submit a block via `process_block_without_verify` without mutating `block`."""
    return client.process_block_without_verify(deepcopy(block), broadcast)


def _block_to_dao_template(block: Dict[str, Any]) -> Dict[str, Any]:
    hdr = block["header"]
    txs = block["transactions"]
    return {
        "version": hdr["version"],
        "compact_target": hdr["compact_target"],
        "current_time": hdr["timestamp"],
        "number": hdr["number"],
        "epoch": hdr["epoch"],
        "parent_hash": hdr["parent_hash"],
        "cycles_limit": "0x2540be400",
        "bytes_limit": "0x91c08",
        "uncles_count_limit": "0x2",
        "uncles": [],
        "transactions": [
            {
                "hash": calc_tx_hash(tx),
                "required": False,
                "cycles": "0x0",
                "depends": None,
                "data": tx,
            }
            for tx in txs[1:]
        ],
        "proposals": list(block["proposals"]),
        "cellbase": {"hash": calc_tx_hash(txs[0]), "cycles": None, "data": txs[0]},
        "work_id": "0x0",
        "dao": hdr["dao"],
        "extension": block.get("extension"),
    }


def _build_side_chain_from_child(
    canonical_child: Dict[str, Any],
    parent_hash: str,
    opts: SideChainBlockOptions,
) -> Dict[str, Any]:
    cellbase = _strip_tx_hash(canonical_child["transactions"][0])
    txs: List[Dict[str, Any]] = [cellbase]
    seen: Set[str] = {calc_tx_hash(cellbase).lower()}
    for extra_tx in opts.extra_transactions:
        clean_tx = _strip_tx_hash(extra_tx)
        tx_h = calc_tx_hash(clean_tx).lower()
        if tx_h not in seen:
            seen.add(tx_h)
            txs.append(clean_tx)
    proposals = list(dict.fromkeys(opts.extra_proposals))
    uncles = [build_uncle_from_block(u) for u in opts.extra_uncles]
    extension = (
        opts.extension
        if opts.extension is not None
        else canonical_child.get("extension")
    )
    orig_hdr = canonical_child["header"]
    nonce_hex = (
        opts.nonce if opts.nonce is not None else hex(int(orig_hdr["nonce"], 16) + 1)
    )
    ts_hex = (
        hex(opts.timestamp_ms)
        if opts.timestamp_ms is not None
        else hex(int(orig_hdr["timestamp"], 16) + 1)
    )
    return {
        "header": {
            "version": orig_hdr["version"],
            "compact_target": orig_hdr["compact_target"],
            "timestamp": ts_hex,
            "number": orig_hdr["number"],
            "epoch": orig_hdr["epoch"],
            "parent_hash": parent_hash.lower(),
            "transactions_root": calc_transactions_root(txs),
            "proposals_hash": calc_proposals_hash(proposals),
            "extra_hash": calc_extra_hash(uncles, extension),
            "dao": opts.dao if opts.dao is not None else orig_hdr["dao"],
            "nonce": nonce_hex,
        },
        "uncles": uncles,
        "transactions": txs,
        "proposals": proposals,
        "extension": extension,
    }


def build_side_chain_block(
    client: Any,
    parent_hash: str,
    options: Optional[SideChainBlockOptions] = None,
) -> Dict[str, Any]:
    """Build a valid competing side-chain block descending from `parent_hash`.

    Works on a single node in milliseconds: if `parent_hash` already has a
    canonical child, clones its header/cellbase with a distinct `nonce` (or
    custom transactions/proposals/uncles/extension) and recalculates DAO & roots.
    """
    opts = options or SideChainBlockOptions()
    parent_hdr = client.get_header(parent_hash)
    if parent_hdr is None:
        raise ValueError(f"Parent header not found on canonical chain: {parent_hash}")
    child_num = int(parent_hdr["number"], 16) + 1
    canonical_child = client.get_block_by_number(hex(child_num))
    if canonical_child is None:
        tpl = client.get_block_template()
        pure_opts = PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_transactions=opts.extra_transactions,
            extra_proposals=opts.extra_proposals,
            extra_uncles=opts.extra_uncles,
            timestamp_ms=opts.timestamp_ms,
            nonce=opts.nonce or "0x1",
            dao=opts.dao,
            extension=opts.extension,
        )
        if opts.recalc_dao:
            tpl = _recalc_dao_for_pure_opts(client, tpl, pure_opts)
        return build_block_from_template_pure(tpl, pure_opts)

    block = _build_side_chain_from_child(canonical_child, parent_hash, opts)
    if opts.dao is None and opts.recalc_dao:
        resp = client.call_full("calculate_dao_field", [_block_to_dao_template(block)])
        if "result" in resp and resp["result"] is not None:
            block["header"]["dao"] = resp["result"]
    return block


# ---------------------------------------------------------------------------
# 8. Dual-Node Fork/Reorg Helpers & Custom Chain Spec Writer
# ---------------------------------------------------------------------------


_RELAY3_PROTOCOL_ID = 0x65


def _peer_has_relay3(client: Any, peer_id: str) -> bool:
    return any(
        peer.get("node_id") == peer_id
        and any(
            int(proto["id"], 16) == _RELAY3_PROTOCOL_ID
            for proto in peer.get("protocols", [])
        )
        for peer in client.get_peers()
    )


def connect_nodes(
    source_node: Any,
    target_node: Any,
    wait_sync: bool = True,
    timeout: float = 20.0,
) -> None:
    """Connect `target_node` to `source_node` and optionally wait for tip & relay sync."""
    src_client, dst_client = source_node.getClient(), target_node.getClient()
    src_peer_id = source_node.get_peer_id()
    dst_peer_id = target_node.get_peer_id()
    peer_addr = source_node.get_peer_address()
    dst_client.add_node(src_peer_id, peer_addr)
    wait_until(
        lambda: any(p.get("node_id") == src_peer_id for p in dst_client.get_peers()),
        timeout=timeout,
        interval=0.05,
        desc="peer connection established",
    )
    if not wait_sync:
        return

    def _synced() -> bool:
        src_tip = src_client.get_tip_header()
        dst_tip = dst_client.get_tip_header()
        if src_tip["hash"] != dst_tip["hash"]:
            return False
        if int(src_tip["number"], 16) > 0 and dst_client.sync_state().get("ibd", True):
            return False
        return _peer_has_relay3(src_client, dst_peer_id) and _peer_has_relay3(
            dst_client, src_peer_id
        )

    wait_until(_synced, timeout=timeout, interval=0.1, desc="dual-node tip sync")


def disconnect_nodes(node_a: Any, node_b: Any, timeout: float = 10.0) -> None:
    """Disconnect `node_a` and `node_b` and poll until neither lists the other."""
    client_a, client_b = node_a.getClient(), node_b.getClient()
    id_a, id_b = node_a.get_peer_id(), node_b.get_peer_id()
    client_a.remove_node(id_b)
    client_b.remove_node(id_a)

    def _disconnected() -> bool:
        peers_a = {p.get("node_id") for p in client_a.get_peers()}
        peers_b = {p.get("node_id") for p in client_b.get_peers()}
        return id_b not in peers_a and id_a not in peers_b

    wait_until(_disconnected, timeout=timeout, interval=0.05, desc="peer disconnect")


def create_dual_node_fork(
    node_a: Any,
    node_b: Any,
    spec: Optional[DualNodeForkSpec] = None,
) -> DualNodeForkResult:
    """Disconnect two synced nodes, mine distinct forks, and optionally reconnect."""
    cfg = spec or DualNodeForkSpec()
    client_a, client_b = node_a.getClient(), node_b.getClient()
    tip_a = client_a.get_tip_header()
    tip_b = client_b.get_tip_header()
    if tip_a["hash"] != tip_b["hash"]:
        raise ValueError(
            f"Nodes must start synced before forking: {tip_a['hash']} != {tip_b['hash']}"
        )
    fork_height = int(tip_a["number"], 16)
    fork_hash = tip_a["hash"]

    disconnect_nodes(node_a, node_b, timeout=cfg.timeout)
    branch_a = [
        mine_block_pure(
            client_a,
            PureBlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                nonce=cfg.nonce_a,
            ),
            timeout=cfg.timeout,
        )
        for _ in range(cfg.blocks_a)
    ]
    branch_b = [
        mine_block_pure(
            client_b,
            PureBlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                nonce=cfg.nonce_b,
            ),
            timeout=cfg.timeout,
        )
        for _ in range(cfg.blocks_b)
    ]
    if cfg.reconnect:
        winner, follower = (
            (node_b, node_a) if cfg.blocks_b >= cfg.blocks_a else (node_a, node_b)
        )
        connect_nodes(winner, follower, wait_sync=True, timeout=cfg.timeout)
    return DualNodeForkResult(
        fork_point_height=fork_height,
        fork_point_hash=fork_hash,
        branch_a_hashes=tuple(branch_a),
        branch_b_hashes=tuple(branch_b),
    )


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(val, dict):
        inner = ", ".join(f"{k} = {_format_toml_value(v)}" for k, v in val.items())
        return "{ " + inner + " }"
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_format_toml_value(v) for v in val) + "]"
    raise ValueError(f"Unsupported TOML override value type: {type(val).__name__}")


def _normalize_spec_overrides(
    overrides: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    sections: Dict[str, Dict[str, Any]] = {}
    for key, val in overrides.items():
        if (
            isinstance(val, dict)
            and "." not in key
            and key
            not in (
                "proposer_reward_ratio",
                "orphan_rate_target",
            )
        ):
            sections.setdefault(key, {}).update(val)
        elif "." in key:
            section, field = key.rsplit(".", 1)
            sections.setdefault(section, {})[field] = val
        else:
            sections.setdefault("", {})[key] = val
    return sections


def _parse_section_header(stripped: str) -> Optional[str]:
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return None
    if stripped.startswith("[[") and stripped.endswith("]]"):
        return stripped[2:-2].strip()
    return stripped[1:-1].strip()


def _append_remaining_sections(
    out_lines: List[str], pending: Dict[str, Dict[str, Any]]
) -> None:
    for sec_name, items in pending.items():
        if not items:
            continue
        if sec_name:
            out_lines.extend(["", f"[{sec_name}]"])
        for key, val in items.items():
            out_lines.append(f"{key} = {_format_toml_value(val)}")


def _atomic_write_text(dest: Path, content: str) -> Path:
    if dest.exists() and not os.access(dest, os.W_OK):
        raise PermissionError(f"Destination file is not writable: {dest}")
    created_parent = not dest.parent.exists()
    tmp_path: Optional[Path] = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        os.close(tmp_fd)
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if created_parent and dest.parent.exists():
            try:
                dest.parent.rmdir()
            except OSError:
                pass
        raise
    return dest


def write_custom_chain_spec(
    base_spec_path: Union[str, Path],
    overrides: Dict[str, Any],
    dest_path: Union[str, Path],
) -> Path:
    """Render a custom `dev.toml` from `base_spec_path` with section-aware overrides."""
    pending = {
        sec: dict(items) for sec, items in _normalize_spec_overrides(overrides).items()
    }
    out_lines: List[str] = []
    current_section = ""

    def _flush_section(sec_name: str) -> None:
        rem = pending.pop(sec_name, None)
        if rem:
            for key, val in rem.items():
                out_lines.append(f"{key} = {_format_toml_value(val)}")

    for line in Path(base_spec_path).read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        next_sec = _parse_section_header(stripped)
        if next_sec is not None:
            _flush_section(current_section)
            current_section = next_sec
            out_lines.append(line)
            continue
        if (
            current_section in pending
            and "=" in stripped
            and not stripped.startswith("#")
        ):
            lhs = stripped.split("=", 1)[0].strip()
            if lhs in pending[current_section]:
                val = pending[current_section].pop(lhs)
                out_lines.append(f"{lhs} = {_format_toml_value(val)}")
                continue
        out_lines.append(line)

    _flush_section(current_section)
    _append_remaining_sections(out_lines, pending)
    return _atomic_write_text(Path(dest_path), "\n".join(out_lines) + "\n")
