# pylint: disable=too-many-lines
"""Pure-Python CKB transaction, Molecule, secp256k1, and block builder for Domain 2.

Zero external crypto dependencies (Python stdlib only) and zero `ckb-cli` /
`/tmp/tmp.data` subprocess coupling; thread-safe and byte-exact against real CKB.
"""

from dataclasses import dataclass, replace
import hashlib
import hmac
import struct
import threading
import time
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Union,
)

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2, MINER_PRIVATE_1

T = TypeVar("T")

CKB_HASH_PERSONALIZATION = b"ckb-default-hash"
SECP256K1_CODE_HASH = (
    "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
)
SHANNON_PER_CKB = 100_000_000
MIN_SECP_CELL_CAPACITY = 61 * SHANNON_PER_CKB
MOLECULE_HEADER_SIZE = 4
SECP256K1_SIG_LEN = 65
SECP256K1_MAX_WITNESS_BYTES = 32_768

_SECP_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_SECP_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_SECP_HALF_N = _SECP_N // 2
_SECP_GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
_SECP_GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8

_HASH_TYPE_TO_BYTE = {"data": 0, "type": 1, "data1": 2, "data2": 4}
_BYTE_TO_HASH_TYPE = {val: key for key, val in _HASH_TYPE_TO_BYTE.items()}
_DEP_TYPE_TO_BYTE = {"code": 0, "dep_group": 1}
_BYTE_TO_DEP_TYPE = {0: "code", 1: "dep_group"}


def wait_until(
    predicate: Callable[[], T],
    timeout: float = 15.0,
    interval: float = 0.05,
    desc: str = "condition",
) -> T:
    """Poll `predicate` until it returns a truthy value or `timeout` elapses."""
    deadline, waiter = time.monotonic() + timeout, threading.Event()
    while True:
        last_value = predicate()
        if last_value:
            return last_value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out ({timeout:.2f}s) for {desc}: {last_value!r}")
        waiter.wait(min(interval, remaining))


def ckb_blake2b(data: bytes) -> bytes:
    """Compute 32-byte CKB default blake2b digest (`ckb-default-hash`)."""
    return hashlib.blake2b(
        data, digest_size=32, person=CKB_HASH_PERSONALIZATION
    ).digest()


def ckb_blake2b_hex(data: bytes) -> str:
    """Compute 0x-prefixed lowercase hex CKB blake2b-256 digest."""
    return "0x" + ckb_blake2b(data).hex()


def blake160(data: bytes) -> bytes:
    """Compute 20-byte CKB blake160 digest (first 20 bytes of CKB blake2b)."""
    return ckb_blake2b(data)[:20]


def proposal_short_id(tx_hash: str) -> str:
    """Return 10-byte 0x-prefixed ProposalShortId derived from `tx_hash`."""
    return "0x" + _hex_to_bytes(tx_hash, expected_len=32)[:10].hex()


def _hex_to_bytes(value: str, expected_len: Optional[int] = None) -> bytes:
    if not isinstance(value, str) or not value.startswith("0x") or len(value) % 2 != 0:
        raise ValueError(f"Invalid 0x even-length hex string: {value!r}")
    raw = bytes.fromhex(value[2:])
    if expected_len is not None and len(raw) != expected_len:
        raise ValueError(f"Expected {expected_len} bytes, got {len(raw)}")
    return raw


def _parse_uint(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Expected int or hex uint, got bool: {value!r}")
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.startswith("0x"):
        return int(value, 16)
    raise ValueError(f"Invalid uint value: {value!r}")


def _jac_double(point: Tuple[int, int, int]) -> Tuple[int, int, int]:
    x_val, y_val, z_val = point
    if y_val == 0 or z_val == 0:
        return (0, 1, 0)
    y_sq = (y_val * y_val) % _SECP_P
    s_val, m_val = (4 * x_val * y_sq) % _SECP_P, (3 * x_val * x_val) % _SECP_P
    x_new = (m_val * m_val - 2 * s_val) % _SECP_P
    y_new = (m_val * (s_val - x_new) - 8 * y_sq * y_sq) % _SECP_P
    return (x_new, y_new, (2 * y_val * z_val) % _SECP_P)


def _jac_add(
    pt1: Tuple[int, int, int], pt2: Tuple[int, int, int]
) -> Tuple[int, int, int]:
    if pt1[2] == 0:
        return pt2
    if pt2[2] == 0:
        return pt1
    z1_sq, z2_sq = (pt1[2] * pt1[2]) % _SECP_P, (pt2[2] * pt2[2]) % _SECP_P
    u_one, u_two = (pt1[0] * z2_sq) % _SECP_P, (pt2[0] * z1_sq) % _SECP_P
    s_one = (pt1[1] * pt2[2] * z2_sq) % _SECP_P
    s_two = (pt2[1] * pt1[2] * z1_sq) % _SECP_P
    if u_one == u_two:
        return (0, 1, 0) if s_one != s_two else _jac_double(pt1)
    h_val, r_val = (u_two - u_one) % _SECP_P, (s_two - s_one) % _SECP_P
    h_sq = (h_val * h_val) % _SECP_P
    h_cu, u1_h2 = (h_sq * h_val) % _SECP_P, (u_one * h_sq) % _SECP_P
    x_res = (r_val * r_val - h_cu - 2 * u1_h2) % _SECP_P
    y_res = (r_val * (u1_h2 - x_res) - s_one * h_cu) % _SECP_P
    return (x_res, y_res, (h_val * pt1[2] * pt2[2]) % _SECP_P)


def _scalar_mult_g(scalar: int) -> Tuple[int, int]:
    if not 1 <= scalar < _SECP_N:
        raise ValueError("Scalar out of secp256k1 range")
    result, addend, bits = (0, 1, 0), (_SECP_GX, _SECP_GY, 1), scalar
    while bits:
        if bits & 1:
            result = _jac_add(result, addend)
        addend = _jac_double(addend)
        bits >>= 1
    z_inv = pow(result[2], -1, _SECP_P)
    z_inv2 = (z_inv * z_inv) % _SECP_P
    return ((result[0] * z_inv2) % _SECP_P, (result[1] * z_inv2 * z_inv) % _SECP_P)


def private_key_to_pubkey(private_key_hex: str) -> bytes:
    """Derive 33-byte compressed secp256k1 public key from a 32-byte hex privkey."""
    pub_x, pub_y = _scalar_mult_g(
        int.from_bytes(_hex_to_bytes(private_key_hex, 32), "big")
    )
    return (b"\x02" if pub_y % 2 == 0 else b"\x03") + pub_x.to_bytes(32, "big")


def private_key_to_lock_arg(private_key_hex: str) -> str:
    """Derive 20-byte 0x-prefixed CKB sighash lock args from a secp256k1 privkey."""
    return "0x" + blake160(private_key_to_pubkey(private_key_hex)).hex()


def make_secp_lock(lock_args: str) -> Dict[str, str]:
    """Build standard dev/mainnet `secp256k1_blake160_sighash_all` lock script."""
    return {"code_hash": SECP256K1_CODE_HASH, "hash_type": "type", "args": lock_args}


def _hmac_sha256(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def _rfc6979_k_candidates(privkey_int: int, msg_hash: bytes):
    x_h1 = privkey_int.to_bytes(32, "big") + (
        int.from_bytes(msg_hash, "big") % _SECP_N
    ).to_bytes(32, "big")
    v_val = b"\x01" * 32
    k_val = _hmac_sha256(b"\x00" * 32, v_val + b"\x00" + x_h1)
    v_val = _hmac_sha256(k_val, v_val)
    k_val = _hmac_sha256(k_val, v_val + b"\x01" + x_h1)
    v_val = _hmac_sha256(k_val, v_val)
    while True:
        v_val = _hmac_sha256(k_val, v_val)
        if 1 <= (cand := int.from_bytes(v_val, "big")) < _SECP_N:
            yield cand
        k_val = _hmac_sha256(k_val, v_val + b"\x00")
        v_val = _hmac_sha256(k_val, v_val)


def secp256k1_sign_recoverable(private_key_hex: str, msg_hash: bytes) -> bytes:
    """Sign 32-byte `msg_hash` and return 65-byte CKB recoverable sig (r||s||recid)."""
    if len(msg_hash) != 32:
        raise ValueError(f"Expected 32-byte message hash, got {len(msg_hash)}")
    priv_int = int.from_bytes(_hex_to_bytes(private_key_hex, 32), "big")
    z_int = int.from_bytes(msg_hash, "big")
    for k_nonce in _rfc6979_k_candidates(priv_int, msg_hash):
        rx_val, ry_val = _scalar_mult_g(k_nonce)
        r_val = rx_val % _SECP_N
        if r_val == 0:
            continue
        s_val = (pow(k_nonce, -1, _SECP_N) * (z_int + r_val * priv_int)) % _SECP_N
        if s_val == 0:
            continue
        recid = (ry_val & 1) | (2 if rx_val >= _SECP_N else 0)
        if s_val > _SECP_HALF_N:
            s_val, recid = _SECP_N - s_val, recid ^ 1
        return r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big") + bytes([recid])
    raise RuntimeError("Failed to generate secp256k1 signature")


def _pack_table(fields: Sequence[bytes]) -> bytes:
    pos, offsets = 4 * (1 + len(fields)), []
    for item in fields:
        offsets.append(pos)
        pos += len(item)
    return struct.pack(f"<{1 + len(fields)}I", pos, *offsets) + b"".join(fields)


def _unpack_table(raw: bytes, expected_fields: Optional[int] = None) -> List[bytes]:
    total = len(raw)
    if total < 4 or struct.unpack_from("<I", raw, 0)[0] != total:
        raise ValueError(f"Invalid Molecule table header (len={total})")
    if total == 4:
        if expected_fields not in (None, 0):
            raise ValueError(f"Expected {expected_fields} fields in empty table")
        return []
    first = struct.unpack_from("<I", raw, 4)[0] if total >= 8 else 0
    if first < 8 or first % 4 != 0 or first > total:
        raise ValueError(f"Invalid Molecule first offset: {first}")
    count = (first // 4) - 1
    if expected_fields is not None and count != expected_fields:
        raise ValueError(f"Molecule field count mismatch: {count} != {expected_fields}")
    offsets = list(struct.unpack_from(f"<{count}I", raw, 4))
    if offsets[0] != first or offsets != sorted(offsets) or offsets[-1] > total:
        raise ValueError(f"Invalid Molecule offsets: {offsets}")
    return [raw[start:end] for start, end in zip(offsets, offsets[1:] + [total])]


def pack_mol_bytes(data: bytes) -> bytes:
    """Pack Molecule `Bytes` (`vector Bytes <byte>`)."""
    return struct.pack("<I", len(data)) + data


def unpack_mol_bytes(raw: bytes) -> bytes:
    """Unpack Molecule `Bytes` (`vector Bytes <byte>`) strictly."""
    if len(raw) < 4 or struct.unpack_from("<I", raw, 0)[0] + 4 != len(raw):
        raise ValueError(f"Invalid Molecule Bytes (len={len(raw)})")
    return raw[4:]


def _encode_hash_type(hash_type: str) -> bytes:
    if hash_type in _HASH_TYPE_TO_BYTE:
        return bytes([_HASH_TYPE_TO_BYTE[hash_type]])
    suffix = hash_type[4:]
    if hash_type.startswith("data") and suffix.isdigit() and 1 <= int(suffix) <= 127:
        return bytes([int(suffix) * 2])
    raise ValueError(f"Unsupported Script hash_type: {hash_type!r}")


def _decode_hash_type(byte_val: int) -> str:
    if byte_val in _BYTE_TO_HASH_TYPE:
        return _BYTE_TO_HASH_TYPE[byte_val]
    if byte_val % 2 == 0 and 2 <= byte_val <= 254:
        return f"data{byte_val // 2}"
    raise ValueError(f"Unknown Script hash_type byte: {byte_val}")


def pack_script(script: Dict[str, Any]) -> bytes:
    """Pack Molecule `Script` table."""
    return _pack_table(
        [
            _hex_to_bytes(script["code_hash"], 32),
            _encode_hash_type(script["hash_type"]),
            pack_mol_bytes(_hex_to_bytes(script["args"])),
        ]
    )


def unpack_script(raw: bytes) -> Dict[str, str]:
    """Unpack Molecule `Script` table into JSON-RPC dict."""
    code_hash, hash_type, args_raw = _unpack_table(raw, 3)
    if len(code_hash) != 32 or len(hash_type) != 1:
        raise ValueError("Invalid Script fixed field length")
    return {
        "code_hash": "0x" + code_hash.hex(),
        "hash_type": _decode_hash_type(hash_type[0]),
        "args": "0x" + unpack_mol_bytes(args_raw).hex(),
    }


def calc_script_hash(script: Dict[str, Any]) -> str:
    """Compute CKB script hash (`ckb_blake2b_hex(pack_script(script))`)."""
    return ckb_blake2b_hex(pack_script(script))


def pack_out_point(out_point: Dict[str, Any]) -> bytes:
    """Pack Molecule `OutPoint` struct (36 bytes)."""
    return _hex_to_bytes(out_point["tx_hash"], 32) + struct.pack(
        "<I", _parse_uint(out_point["index"])
    )


def unpack_out_point(raw: bytes) -> Dict[str, str]:
    """Unpack 36-byte Molecule `OutPoint` struct."""
    if len(raw) != 36:
        raise ValueError(f"Invalid OutPoint length: {len(raw)}")
    return {
        "tx_hash": "0x" + raw[:32].hex(),
        "index": hex(struct.unpack_from("<I", raw, 32)[0]),
    }


def pack_cell_dep(cell_dep: Dict[str, Any]) -> bytes:
    """Pack Molecule `CellDep` struct (37 bytes)."""
    dep_type = cell_dep["dep_type"]
    if dep_type not in _DEP_TYPE_TO_BYTE:
        raise ValueError(f"Invalid dep_type: {dep_type!r}")
    return pack_out_point(cell_dep["out_point"]) + bytes([_DEP_TYPE_TO_BYTE[dep_type]])


def unpack_cell_dep(raw: bytes) -> Dict[str, Any]:
    """Unpack 37-byte Molecule `CellDep` struct."""
    if len(raw) != 37 or raw[36] not in _BYTE_TO_DEP_TYPE:
        raise ValueError(f"Invalid CellDep bytes (len={len(raw)})")
    return {
        "out_point": unpack_out_point(raw[:36]),
        "dep_type": _BYTE_TO_DEP_TYPE[raw[36]],
    }


def pack_cell_input(cell_input: Dict[str, Any]) -> bytes:
    """Pack Molecule `CellInput` struct (44 bytes: `since` then `previous_output`)."""
    return struct.pack("<Q", _parse_uint(cell_input["since"])) + pack_out_point(
        cell_input["previous_output"]
    )


def unpack_cell_input(raw: bytes) -> Dict[str, Any]:
    """Unpack 44-byte Molecule `CellInput` struct."""
    if len(raw) != 44:
        raise ValueError(f"Invalid CellInput length: {len(raw)}")
    return {
        "previous_output": unpack_out_point(raw[8:44]),
        "since": hex(struct.unpack_from("<Q", raw, 0)[0]),
    }


def pack_cell_output(cell_output: Dict[str, Any]) -> bytes:
    """Pack Molecule `CellOutput` table."""
    type_s = cell_output.get("type")
    cap = struct.pack("<Q", _parse_uint(cell_output["capacity"]))
    return _pack_table(
        [
            cap,
            pack_script(cell_output["lock"]),
            b"" if type_s is None else pack_script(type_s),
        ]
    )


def unpack_cell_output(raw: bytes) -> Dict[str, Any]:
    """Unpack Molecule `CellOutput` table into JSON-RPC dict."""
    cap_raw, lock_raw, type_raw = _unpack_table(raw, 3)
    if len(cap_raw) != 8:
        raise ValueError(f"Invalid CellOutput capacity length: {len(cap_raw)}")
    return {
        "capacity": hex(struct.unpack_from("<Q", cap_raw, 0)[0]),
        "lock": unpack_script(lock_raw),
        "type": None if not type_raw else unpack_script(type_raw),
    }


def pack_witness_args(
    lock: Optional[bytes] = None,
    input_type: Optional[bytes] = None,
    output_type: Optional[bytes] = None,
) -> bytes:
    """Pack Molecule `WitnessArgs` table."""
    return _pack_table(
        [
            b"" if v is None else pack_mol_bytes(v)
            for v in (lock, input_type, output_type)
        ]
    )


def unpack_witness_args(
    raw: bytes,
) -> Tuple[Optional[bytes], Optional[bytes], Optional[bytes]]:
    """Unpack Molecule `WitnessArgs` table into `(lock, input_type, output_type)`."""
    if not raw:
        return (None, None, None)
    lock_b, inp_b, out_b = (
        None if not x else unpack_mol_bytes(x) for x in _unpack_table(raw, 3)
    )
    return lock_b, inp_b, out_b


def _pack_fixvec(items: Sequence[bytes]) -> bytes:
    return struct.pack("<I", len(items)) + b"".join(items)


def _unpack_fixvec(raw: bytes, item_size: int) -> List[bytes]:
    if len(raw) < 4:
        raise ValueError(f"FixVec too short: {len(raw)}")
    count = struct.unpack_from("<I", raw, 0)[0]
    if 4 + count * item_size != len(raw):
        raise ValueError(f"FixVec size mismatch: count={count}, len={len(raw)}")
    return [raw[4 + i * item_size : 4 + (i + 1) * item_size] for i in range(count)]


def pack_raw_transaction(tx_dict: Dict[str, Any]) -> bytes:
    """Pack Molecule `RawTransaction` table (used for `calc_tx_hash`)."""
    return _pack_table(
        [
            struct.pack("<I", _parse_uint(tx_dict["version"])),
            _pack_fixvec([pack_cell_dep(d) for d in tx_dict["cell_deps"]]),
            _pack_fixvec([_hex_to_bytes(d, 32) for d in tx_dict["header_deps"]]),
            _pack_fixvec([pack_cell_input(i) for i in tx_dict["inputs"]]),
            _pack_table([pack_cell_output(o) for o in tx_dict["outputs"]]),
            _pack_table(
                [pack_mol_bytes(_hex_to_bytes(x)) for x in tx_dict["outputs_data"]]
            ),
        ]
    )


def pack_transaction(tx_dict: Dict[str, Any]) -> bytes:
    """Pack Molecule `Transaction` table (matches `get_transaction(..., "0x0")`)."""
    wits = _pack_table([pack_mol_bytes(_hex_to_bytes(x)) for x in tx_dict["witnesses"]])
    return _pack_table([pack_raw_transaction(tx_dict), wits])


def unpack_transaction(raw: bytes) -> Dict[str, Any]:
    """Unpack Molecule `Transaction` bytes into canonical CKB JSON-RPC tx dict."""
    raw_tx_bytes, witnesses_bytes = _unpack_table(raw, 2)
    ver_r, deps_r, hdeps_r, inps_r, outs_r, data_r = _unpack_table(raw_tx_bytes, 6)
    if len(ver_r) != 4:
        raise ValueError(f"Invalid version length: {len(ver_r)}")
    return {
        "version": hex(struct.unpack_from("<I", ver_r, 0)[0]),
        "cell_deps": [unpack_cell_dep(x) for x in _unpack_fixvec(deps_r, 37)],
        "header_deps": ["0x" + x.hex() for x in _unpack_fixvec(hdeps_r, 32)],
        "inputs": [unpack_cell_input(x) for x in _unpack_fixvec(inps_r, 44)],
        "outputs": [unpack_cell_output(x) for x in _unpack_table(outs_r)],
        "outputs_data": [
            "0x" + unpack_mol_bytes(x).hex() for x in _unpack_table(data_r)
        ],
        "witnesses": [
            "0x" + unpack_mol_bytes(x).hex() for x in _unpack_table(witnesses_bytes)
        ],
    }


def calc_tx_hash(tx_dict: Dict[str, Any]) -> str:
    """Compute exact CKB transaction hash (`blake2b(pack_raw_transaction(tx_dict))`)."""
    return ckb_blake2b_hex(pack_raw_transaction(tx_dict))


def calc_witness_hash(tx_dict: Dict[str, Any]) -> str:
    """Compute exact CKB witness hash (`blake2b(pack_transaction(tx_dict))`)."""
    return ckb_blake2b_hex(pack_transaction(tx_dict))


def serialized_size_in_block(tx_dict: Dict[str, Any]) -> int:
    """Compute exact `Transaction::serialized_size_in_block()` (`len(packed) + 4`)."""
    return len(pack_transaction(tx_dict)) + MOLECULE_HEADER_SIZE


def occupied_capacity(output: Dict[str, Any], data: Union[str, bytes] = b"") -> int:
    """Compute exact CKB minimum occupied capacity (Shannons) for an output + data."""
    lock = output["lock"]
    total_bytes = 8 + 32 + 1 + len(_hex_to_bytes(lock["args"]))
    type_script = output.get("type")
    if type_script is not None:
        total_bytes += 32 + 1 + len(_hex_to_bytes(type_script["args"]))
    data_len = len(_hex_to_bytes(data)) if isinstance(data, str) else len(data)
    return (total_bytes + data_len) * SHANNON_PER_CKB


def _validate_outputs_capacity(
    outputs: Sequence[Dict[str, Any]], outputs_data: Sequence[str]
) -> None:
    if len(outputs) != len(outputs_data):
        raise ValueError(
            f"outputs len ({len(outputs)}) != outputs_data len ({len(outputs_data)})"
        )
    for idx, (out, data_hex) in enumerate(zip(outputs, outputs_data)):
        cap = _parse_uint(out["capacity"])
        min_cap = occupied_capacity(out, data_hex)
        if cap < min_cap:
            raise ValueError(
                f"Output[{idx}] capacity {cap} < occupied_capacity {min_cap}"
            )


@dataclass(frozen=True)
class InputCell:
    """UTXO cell descriptor used as a transaction input."""

    tx_hash: str
    index: int
    capacity: int
    lock: Dict[str, str]
    since: int = 0
    type_script: Optional[Dict[str, str]] = None
    data: str = "0x"


@dataclass(frozen=True)
class OutputSpec:
    """Desired output cell specification."""

    capacity: int
    lock: Dict[str, str]
    type_script: Optional[Dict[str, str]] = None
    data: str = "0x"


@dataclass(frozen=True)
class TxBuildParams:  # pylint: disable=too-many-instance-attributes
    """Configuration bundle for pure-Python transaction construction."""

    inputs: Sequence[InputCell]
    fee: int = 5_000
    outputs: Optional[Sequence[OutputSpec]] = None
    outputs_data: Optional[Sequence[str]] = None
    witnesses: Optional[Sequence[str]] = None
    cell_deps: Sequence[Dict[str, Any]] = ()
    header_deps: Sequence[str] = ()
    version: int = 0
    change_lock: Optional[Dict[str, str]] = None
    private_key: Optional[str] = None
    private_keys: Optional[Dict[str, str]] = None
    sign: bool = True
    validate_capacity: bool = True


@dataclass(frozen=True)
class AncestorChainSpec:
    """Configuration bundle for N-step ancestor chain construction."""

    length: int
    fee_per_tx: int = 5_000
    dep_mode: str = "input"
    cell_deps: Sequence[Dict[str, Any]] = ()
    private_key: Optional[str] = None
    extra_inputs: Sequence[InputCell] = ()


@dataclass(frozen=True)
class DevGenesisContext:
    """Discovered dev-chain genesis system deps and funded pre-issued cells."""

    genesis_hash: str
    secp256k1_dep_group: Dict[str, Any]
    multisig_dep_group: Dict[str, Any]
    account1_cell: InputCell
    account2_cell: InputCell


def _cell_from_output(
    tx_hash: str, idx: int, output: Dict[str, Any], data: str
) -> InputCell:
    return InputCell(
        tx_hash=tx_hash,
        index=idx,
        capacity=int(output["capacity"], 16),
        lock=dict(output["lock"]),
        type_script=output.get("type"),
        data=data,
    )


def discover_dev_context(client: Any) -> DevGenesisContext:
    """Inspect block 0 of a running dev node to discover genesis deps and cells."""
    genesis = client.get_block_by_number("0x0")
    cellbase, dep_tx = genesis["transactions"][0], genesis["transactions"][1]
    arg1 = private_key_to_lock_arg(ACCOUNT_PRIVATE_1)
    arg2 = private_key_to_lock_arg(ACCOUNT_PRIVATE_2)
    found = {
        out["lock"]["args"]: _cell_from_output(
            cellbase["hash"], idx, out, cellbase["outputs_data"][idx]
        )
        for idx, out in enumerate(cellbase["outputs"])
        if out["lock"]["code_hash"] == SECP256K1_CODE_HASH
        and out["lock"]["args"] in (arg1, arg2)
    }
    if arg1 not in found or arg2 not in found:
        raise RuntimeError("Failed to discover dev genesis issued account cells")
    dep_hash = dep_tx["hash"]
    return DevGenesisContext(
        genesis_hash=genesis["header"]["hash"],
        secp256k1_dep_group={
            "out_point": {"tx_hash": dep_hash, "index": "0x0"},
            "dep_type": "dep_group",
        },
        multisig_dep_group={
            "out_point": {"tx_hash": dep_hash, "index": "0x1"},
            "dep_type": "dep_group",
        },
        account1_cell=found[arg1],
        account2_cell=found[arg2],
    )


def find_miner_live_cells(
    client: Any, limit: int = 10, min_block: int = 1
) -> List[InputCell]:
    """Find live coinbase cells belonging to `MINER_PRIVATE_1` via blocks."""
    miner_arg = private_key_to_lock_arg(MINER_PRIVATE_1)
    found: List[InputCell] = []
    for height in range(min_block, client.get_tip_block_number() + 1):
        cb_tx = client.get_block_by_number(hex(height))["transactions"][0]
        if not cb_tx["outputs"] or cb_tx["outputs"][0]["lock"]["args"] != miner_arg:
            continue
        live = client.get_live_cell_with_include_tx_pool(
            "0x0", cb_tx["hash"], False, True
        )
        if live.get("status") != "live":
            continue
        found.append(
            _cell_from_output(
                cb_tx["hash"], 0, cb_tx["outputs"][0], cb_tx["outputs_data"][0]
            )
        )
        if len(found) >= limit:
            break
    return found


def make_output_cell_input(
    tx_dict: Dict[str, Any], output_index: int = 0, since: int = 0
) -> InputCell:
    """Create an `InputCell` referencing `tx_dict`'s output at `output_index`."""
    cell = _cell_from_output(
        calc_tx_hash(tx_dict),
        output_index,
        tx_dict["outputs"][output_index],
        tx_dict["outputs_data"][output_index],
    )
    return replace(cell, since=since)


def _resolve_key_map(
    inputs: Sequence[InputCell],
    private_key: Optional[str],
    private_keys: Optional[Dict[str, str]],
) -> Dict[str, str]:
    key_map: Dict[str, str] = {}
    if private_key is not None:
        default_lock = make_secp_lock(private_key_to_lock_arg(private_key))
        key_map[calc_script_hash(default_lock)] = private_key
        for inp in inputs:
            if inp.lock.get("args") == default_lock["args"]:
                key_map[calc_script_hash(inp.lock)] = private_key
    if private_keys:
        key_map.update(private_keys)
    return key_map


def _sign_lock_group(
    tx_hash_bytes: bytes,
    witnesses: List[str],
    indices: Sequence[int],
    privkey: str,
    input_count: int,
) -> None:
    _, inp_type, out_type = unpack_witness_args(_hex_to_bytes(witnesses[indices[0]]))
    zero_w = pack_witness_args(b"\x00" * SECP256K1_SIG_LEN, inp_type, out_type)
    hasher = hashlib.blake2b(digest_size=32, person=CKB_HASH_PERSONALIZATION)
    hasher.update(tx_hash_bytes)
    hasher.update(struct.pack("<Q", len(zero_w)) + zero_w)
    for idx in list(indices[1:]) + list(range(input_count, len(witnesses))):
        w_bytes = _hex_to_bytes(witnesses[idx])
        hasher.update(struct.pack("<Q", len(w_bytes)) + w_bytes)
    sig65 = secp256k1_sign_recoverable(privkey, hasher.digest())
    witnesses[indices[0]] = "0x" + pack_witness_args(sig65, inp_type, out_type).hex()


def sign_secp256k1_tx(
    tx_dict: Dict[str, Any],
    inputs: Sequence[InputCell],
    private_key: Optional[str] = None,
    private_keys: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Sign all matching `secp256k1_blake160_sighash_all` lock groups in pure Python."""
    key_map = _resolve_key_map(inputs, private_key, private_keys)
    if not key_map:
        return tx_dict
    witnesses = list(tx_dict["witnesses"])
    witnesses.extend(["0x"] * max(0, len(inputs) - len(witnesses)))
    tx_hash_bytes = _hex_to_bytes(calc_tx_hash(tx_dict), 32)
    groups: Dict[str, List[int]] = {}
    for idx, inp in enumerate(inputs):
        groups.setdefault(calc_script_hash(inp.lock), []).append(idx)
    for lock_hash, indices in groups.items():
        if lock_hash in key_map:
            _sign_lock_group(
                tx_hash_bytes, witnesses, indices, key_map[lock_hash], len(inputs)
            )
    return {**tx_dict, "witnesses": witnesses}


def build_transfer_tx(params: TxBuildParams) -> Dict[str, Any]:
    """Build (and optionally sign) a CKB transfer transaction in pure Python."""
    if not params.inputs:
        raise ValueError("TxBuildParams.inputs must not be empty")
    if params.outputs is not None:
        out_specs = list(params.outputs)
    else:
        change_cap = sum(i.capacity for i in params.inputs) - params.fee
        if change_cap < 0:
            raise ValueError(f"Fee {params.fee} exceeds total input capacity")
        out_specs = [
            OutputSpec(change_cap, dict(params.change_lock or params.inputs[0].lock))
        ]
    raw_outputs = [
        {
            "capacity": hex(o.capacity),
            "lock": dict(o.lock),
            "type": None if o.type_script is None else dict(o.type_script),
        }
        for o in out_specs
    ]
    raw_data = (
        list(params.outputs_data)
        if params.outputs_data is not None
        else [o.data for o in out_specs]
    )
    if params.validate_capacity:
        _validate_outputs_capacity(raw_outputs, raw_data)
    tx_dict: Dict[str, Any] = {
        "version": hex(params.version),
        "cell_deps": [dict(d) for d in params.cell_deps],
        "header_deps": list(params.header_deps),
        "inputs": [
            {
                "previous_output": {"tx_hash": i.tx_hash, "index": hex(i.index)},
                "since": hex(i.since),
            }
            for i in params.inputs
        ],
        "outputs": raw_outputs,
        "outputs_data": raw_data,
        "witnesses": (
            list(params.witnesses)
            if params.witnesses is not None
            else ["0x"] * len(params.inputs)
        ),
    }
    if params.sign and (params.private_key or params.private_keys):
        return sign_secp256k1_tx(
            tx_dict, params.inputs, params.private_key, params.private_keys
        )
    return tx_dict


def _pad_via_witnesses(tx_dict: Dict[str, Any], delta: int) -> Dict[str, Any]:
    """Pad witnesses by exact `delta` bytes while keeping every witness <= 32 KiB."""
    if delta >= 8:
        max_unit = SECP256K1_MAX_WITNESS_BYTES + 8
        chunk_count = (delta + max_unit - 1) // max_unit
        total_payload = delta - 8 * chunk_count
        base_len, extra = divmod(total_payload, chunk_count)
        for idx in range(chunk_count):
            size = base_len + (1 if idx < extra else 0)
            tx_dict["witnesses"].append("0x" + ("00" * size))
    elif delta >= 4:
        lock_b, inp_b, out_b = unpack_witness_args(
            _hex_to_bytes(tx_dict["witnesses"][0])
        )
        new_out = b"\x00" * (delta - 4) if out_b is None else out_b + b"\x00" * delta
        tx_dict["witnesses"][0] = "0x" + pack_witness_args(lock_b, inp_b, new_out).hex()
    else:
        raise ValueError(f"Cannot pad witness by {delta} bytes (< 4 bytes)")
    return tx_dict


def _pad_via_outputs(tx_dict: Dict[str, Any], delta: int) -> Dict[str, Any]:
    tpl = {
        "capacity": hex(MIN_SECP_CELL_CAPACITY),
        "lock": dict(tx_dict["outputs"][0]["lock"]),
        "type": None,
    }
    extra_count, rem = divmod(delta, len(pack_cell_output(tpl)) + 12)
    if extra_count > 0:
        cap0 = int(tx_dict["outputs"][0]["capacity"], 16)
        needed = extra_count * MIN_SECP_CELL_CAPACITY
        if cap0 - needed < occupied_capacity(
            tx_dict["outputs"][0], tx_dict["outputs_data"][0]
        ):
            raise ValueError(
                f"Insufficient capacity ({cap0}) for {extra_count + 1} outputs"
            )
        tx_dict["outputs"][0]["capacity"] = hex(cap0 - needed)
        tx_dict["outputs"].extend(dict(tpl) for _ in range(extra_count))
        tx_dict["outputs_data"].extend(["0x"] * extra_count)
    if rem > 0:
        tx_dict["outputs_data"][0] = (
            "0x" + (_hex_to_bytes(tx_dict["outputs_data"][0]) + b"\x00" * rem).hex()
        )
    return tx_dict


def build_sized_tx(
    params: TxBuildParams,
    target_size_in_block: int,
    pad_via: str = "outputs_data",
) -> Dict[str, Any]:
    """Construct a valid tx whose `serialized_size_in_block` equals target byte-for-byte."""
    if pad_via not in ("outputs_data", "witnesses", "outputs"):
        raise ValueError(f"Unsupported pad_via mode: {pad_via!r}")
    tx_dict = build_transfer_tx(params)
    delta = target_size_in_block - serialized_size_in_block(tx_dict)
    if delta < 0:
        raise ValueError(
            f"target_size_in_block ({target_size_in_block}) < base tx size"
        )
    if delta > 0:
        if pad_via == "outputs_data":
            tx_dict["outputs_data"][0] = (
                "0x"
                + (_hex_to_bytes(tx_dict["outputs_data"][0]) + b"\x00" * delta).hex()
            )
        elif pad_via == "witnesses":
            tx_dict = _pad_via_witnesses(tx_dict, delta)
        else:
            tx_dict = _pad_via_outputs(tx_dict, delta)
        if params.validate_capacity:
            _validate_outputs_capacity(tx_dict["outputs"], tx_dict["outputs_data"])
        if params.sign and (params.private_key or params.private_keys):
            tx_dict = sign_secp256k1_tx(
                tx_dict, params.inputs, params.private_key, params.private_keys
            )
    actual = serialized_size_in_block(tx_dict)
    if actual != target_size_in_block:
        raise AssertionError(
            f"Sized tx mismatch: expected {target_size_in_block}, got {actual}"
        )
    return tx_dict


def build_rbf_replacement_tx(
    params: TxBuildParams, new_fee: int, change_data: Optional[str] = None
) -> Dict[str, Any]:
    """Construct a conflicting RBF transaction spending the same inputs with `new_fee`."""
    total_in = sum(inp.capacity for inp in params.inputs)
    if params.outputs is None:
        data_list = (
            [change_data]
            if change_data is not None
            else ([params.outputs_data[0]] if params.outputs_data else ["0x"])
        )
        return build_transfer_tx(
            replace(params, fee=new_fee, outputs=None, outputs_data=data_list)
        )
    out_specs = list(params.outputs)
    data_list = (
        list(params.outputs_data)
        if params.outputs_data is not None
        else [out.data for out in out_specs]
    )
    if len(out_specs) != len(data_list):
        raise ValueError("Original outputs and outputs_data lengths differ")
    old_fee = total_in - sum(out.capacity for out in out_specs)
    fee_delta = new_fee - old_fee
    if change_data is not None:
        data_list[-1] = change_data
    updated = False
    for idx in range(len(out_specs) - 1, -1, -1):
        new_cap = out_specs[idx].capacity - fee_delta
        min_cap = occupied_capacity(
            {"lock": out_specs[idx].lock, "type": out_specs[idx].type_script},
            data_list[idx],
        )
        if new_cap >= min_cap:
            out_specs[idx] = replace(
                out_specs[idx], capacity=new_cap, data=data_list[idx]
            )
            updated = True
            break
    if not updated:
        raise ValueError(f"Insufficient output capacity to absorb RBF fee={new_fee}")
    return build_transfer_tx(
        replace(params, fee=new_fee, outputs=out_specs, outputs_data=data_list)
    )


def build_ancestor_chain(
    seed_input: InputCell, spec: AncestorChainSpec
) -> List[Dict[str, Any]]:
    """Build an N-step chained transaction list (`input` or `cell_dep` edges)."""
    if spec.length < 1:
        raise ValueError("AncestorChainSpec.length must be >= 1")
    if spec.dep_mode == "input":
        return _build_input_chain(seed_input, spec)
    if spec.dep_mode == "cell_dep":
        return _build_cell_dep_chain(seed_input, spec)
    raise ValueError(f"Unsupported dep_mode: {spec.dep_mode!r}")


def _build_input_chain(
    seed_input: InputCell, spec: AncestorChainSpec
) -> List[Dict[str, Any]]:
    txs, current = [], seed_input
    for _ in range(spec.length):
        params = TxBuildParams(
            [current],
            spec.fee_per_tx,
            cell_deps=spec.cell_deps,
            private_key=spec.private_key,
            sign=spec.private_key is not None,
        )
        tx_dict = build_transfer_tx(params)
        txs.append(tx_dict)
        current = make_output_cell_input(tx_dict, 0)
    return txs


def _build_cell_dep_chain(
    seed_input: InputCell, spec: AncestorChainSpec
) -> List[Dict[str, Any]]:
    def _make_tx(
        inp: InputCell, deps: Sequence[Dict[str, Any]], outs=None
    ) -> Dict[str, Any]:
        return build_transfer_tx(
            TxBuildParams(
                inputs=[inp],
                fee=spec.fee_per_tx,
                outputs=outs,
                cell_deps=deps,
                private_key=spec.private_key,
                sign=spec.private_key is not None,
            )
        )

    if spec.extra_inputs:
        if len(spec.extra_inputs) < spec.length - 1:
            raise ValueError("Not enough extra_inputs for pure cell_dep chain")
        tx0 = _make_tx(seed_input, spec.cell_deps)
        child_inputs = list(spec.extra_inputs[: spec.length - 1])
    else:
        total_out = seed_input.capacity - spec.fee_per_tx
        per_out, rem = divmod(total_out, spec.length)
        min_cell = occupied_capacity({"lock": seed_input.lock, "type": None}, b"")
        if per_out < min_cell + spec.fee_per_tx:
            raise ValueError(
                "Seed input capacity too small to split for cell_dep chain"
            )
        outs = [
            OutputSpec(per_out + (rem if idx == 0 else 0), dict(seed_input.lock))
            for idx in range(spec.length)
        ]
        tx0 = _make_tx(seed_input, spec.cell_deps, outs=outs)
        child_inputs = [
            make_output_cell_input(tx0, idx) for idx in range(1, spec.length)
        ]
    txs = [tx0]
    for child_inp in child_inputs:
        dep = {
            "out_point": {"tx_hash": calc_tx_hash(txs[-1]), "index": "0x0"},
            "dep_type": "code",
        }
        txs.append(_make_tx(child_inp, [*spec.cell_deps, dep]))
    return txs


@dataclass(frozen=True)
class BlockBuildOptions:
    """Options controlling how `build_block_from_template` assembles a block."""

    include_transactions: bool = True
    include_proposals: bool = True
    extra_transactions: Sequence[Dict[str, Any]] = ()
    extra_proposals: Sequence[str] = ()
    version: str = "0x0"
    timestamp_ms: Optional[int] = None


def _dedupe_block_tx_entries(
    orig_txs: Sequence[Dict[str, Any]], opts: BlockBuildOptions
) -> Tuple[List[Dict[str, Any]], bool]:
    """Build deduplicated template tx entries and report whether the tx list changed."""
    mod_txs: List[Dict[str, Any]] = []
    seen_hashes: Set[str] = set()
    if opts.include_transactions:
        for entry in orig_txs:
            tx_h = (entry.get("hash") or calc_tx_hash(entry["data"])).lower()
            if tx_h not in seen_hashes:
                seen_hashes.add(tx_h)
                mod_txs.append(entry)
    added_extra = False
    for extra_tx in opts.extra_transactions:
        tx_h = calc_tx_hash(extra_tx).lower()
        if tx_h not in seen_hashes:
            seen_hashes.add(tx_h)
            added_extra = True
            mod_txs.append(
                {
                    "data": extra_tx,
                    "hash": tx_h,
                    "cycles": "0x0",
                    "depends": None,
                    "required": False,
                }
            )
    changed = (
        added_extra
        or (not opts.include_transactions and bool(orig_txs))
        or (opts.include_transactions and len(mod_txs) != len(orig_txs))
    )
    return mod_txs, changed


def build_block_from_template(
    template: Dict[str, Any], options: Optional[BlockBuildOptions] = None
) -> Dict[str, Any]:
    """Assemble a `submit_block` payload from `get_block_template`."""
    opts = options or BlockBuildOptions()
    mod_txs, _ = _dedupe_block_tx_entries(template.get("transactions", []), opts)
    txs = [template["cellbase"]["data"], *(entry["data"] for entry in mod_txs)]
    proposals = list(template.get("proposals", [])) if opts.include_proposals else []
    for pid in opts.extra_proposals:
        if pid not in proposals:
            proposals.append(pid)
    template_time = int(template.get("current_time", "0x0"), 16)
    timestamp = (
        opts.timestamp_ms
        if opts.timestamp_ms is not None
        else max(int(time.time() * 1000), template_time)
    )
    zero_h256 = "0x" + "0" * 64
    return {
        "header": {
            "compact_target": template["compact_target"],
            "dao": template["dao"],
            "epoch": template["epoch"],
            "extra_hash": zero_h256,
            "nonce": "0x0",
            "number": template["number"],
            "parent_hash": template["parent_hash"],
            "proposals_hash": zero_h256,
            "timestamp": hex(timestamp),
            "transactions_root": zero_h256,
            "version": opts.version,
        },
        "extension": template.get("extension"),
        "uncles": [],
        "transactions": txs,
        "proposals": proposals,
    }


def _recalc_template_dao(
    client: Any, template: Dict[str, Any], opts: BlockBuildOptions
) -> Dict[str, Any]:
    """Recompute `template['dao']` via `calculate_dao_field` when tx list changes."""
    mod_txs, changed = _dedupe_block_tx_entries(template.get("transactions", []), opts)
    if not changed:
        return template
    mod_tpl = {**template, "transactions": mod_txs}
    resp = client.call_full("calculate_dao_field", [mod_tpl])
    if "result" in resp and resp["result"] is not None:
        mod_tpl["dao"] = resp["result"]
    return mod_tpl


def wait_tx_pool_synced(client: Any, timeout: float = 15.0) -> int:
    """Wait until `tx_pool_info().tip_number == get_tip_block_number()` (incl. height 0)."""
    state: Dict[str, int] = {}

    def _synced() -> bool:
        tip_num = client.get_tip_block_number()
        info = client.tx_pool_info()
        if (
            int(info["tip_number"], 16) == tip_num
            and info["tip_hash"] == client.get_tip_header()["hash"]
        ):
            state["tip"] = tip_num
            return True
        return False

    wait_until(_synced, timeout=timeout, interval=0.05, desc="tx_pool tip sync")
    return state["tip"]


def mine_block(
    client: Any, options: Optional[BlockBuildOptions] = None, timeout: float = 15.0
) -> str:
    """Mine a single block from `get_block_template` (recalculating DAO if needed)."""
    opts = options or BlockBuildOptions()
    template = _recalc_template_dao(client, client.get_block_template(), opts)
    block_hash = client.submit_block(
        template["work_id"], build_block_from_template(template, opts)
    )
    target_num = int(template["number"], 16)
    wait_until(
        lambda: client.get_tip_block_number() >= target_num
        and wait_tx_pool_synced(client, timeout=timeout) >= target_num,
        timeout=timeout,
        interval=0.05,
        desc=f"block #{target_num} commit & tx_pool sync",
    )
    return block_hash


def mine_empty_blocks(client: Any, count: int, timeout: float = 15.0) -> List[str]:
    """Mine `count` empty blocks (cellbase only, recalculating DAO even with Proposed txs)."""
    opts = BlockBuildOptions(include_transactions=False, include_proposals=False)
    return [mine_block(client, options=opts, timeout=timeout) for _ in range(count)]


def mine_tx_to_state(
    client: Any, tx_hash: str, target_state: str, timeout: float = 15.0
) -> Dict[str, Any]:
    """Advance an in-pool transaction deterministically to `gap`, `proposed`, or `committed`."""
    if target_state not in ("gap", "proposed", "committed"):
        raise ValueError(f"Unsupported target_state: {target_state!r}")
    short_id = proposal_short_id(tx_hash)
    for _ in range(16):
        tx_resp = client.get_transaction(tx_hash, "0x2", False)
        status = tx_resp["tx_status"]["status"]
        entry_status = client.get_pool_tx_detail_info(tx_hash)["entry_status"]
        if (
            target_state == "committed" and status == "committed"
        ) or entry_status == target_state:
            return tx_resp
        if status in ("unknown", "rejected"):
            raise RuntimeError(
                f"Tx {tx_hash} left pool ({status}) before {target_state}"
            )
        need_prop = target_state != "proposed" or entry_status == "pending"
        extras = [short_id] if (need_prop and entry_status == "pending") else ()
        opts = BlockBuildOptions(
            target_state == "committed", need_prop, extra_proposals=extras
        )
        mine_block(client, options=opts, timeout=timeout)
    raise TimeoutError(f"Tx {tx_hash} did not reach {target_state!r} within 16 blocks")
