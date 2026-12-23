"""Reusable boundary-case pools for CKB JSON-RPC black-box testing.

Each pool exposes `(case_id, value)` tuples (or `(case_id, payload, expected_code)`
for JSON-RPC framing cases) so callers can feed them directly into
`@pytest.mark.parametrize` with stable, readable test IDs even for oversized
or non-UTF-8 payloads.

`RUST_PLUS_SIGN_UINT_CASES` is intentionally separated because Rust's
`from_str_radix` accepts a leading `+` sign in certain hex integer parsers,
allowing individual RPC tests to assert the exact contract explicitly.
"""

from typing import Any, Iterable, List, Tuple, Union

# ---------------------------------------------------------------------------
# 1. JSON-RPC 2.0 protocol framing boundary cases
# ---------------------------------------------------------------------------


def make_jsonrpc_frame_cases(
    method: str = "get_tip_block_number",
) -> List[Tuple[str, Any, int]]:
    """Build JSON-RPC framing error cases for a given RPC method name.

    Returns `(case_id, raw_payload, expected_jsonrpc_error_code)` tuples.
    """
    return [
        (
            "malformed_json",
            f'{{"jsonrpc": "2.0", "id": 1, "method": "{method}"',
            -32700,
        ),
        (
            "empty_body",
            "",
            -32700,
        ),
        (
            "invalid_utf8_bytes",
            b"\x80\x81\xfe\xff",
            -32700,
        ),
        (
            "non_object_request",
            123,
            -32700,
        ),
        (
            "wrong_jsonrpc_version",
            {"jsonrpc": "1.0", "id": 1, "method": method, "params": []},
            -32600,
        ),
        (
            "missing_method",
            {"jsonrpc": "2.0", "id": 1, "params": []},
            -32600,
        ),
        (
            "params_map",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"unexpected": 1}},
            -32602,
        ),
        (
            "params_scalar_int",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": 123},
            -32600,
        ),
        (
            "params_scalar_str",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": "invalid"},
            -32600,
        ),
        (
            "params_scalar_bool",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": True},
            -32600,
        ),
    ]


JSONRPC_FRAME_CASES: List[Tuple[str, Any, int]] = make_jsonrpc_frame_cases()


# ---------------------------------------------------------------------------
# 2. H256 boundary cases
# ---------------------------------------------------------------------------

VALID_H256_EDGE_CASES: List[Tuple[str, str]] = [
    ("all_zeros", "0x" + "0" * 64),
    ("all_ff_lower", "0x" + "f" * 64),
    ("all_ff_upper", "0x" + "F" * 64),
    ("mixed_case", "0x" + "aAbBcCdDeEfF0123" * 4),
]

INVALID_H256_CASES: List[Tuple[str, Any]] = [
    ("len_62_hex", "0x" + "a" * 62),
    ("len_63_hex", "0x" + "a" * 63),
    ("len_65_hex", "0x" + "a" * 65),
    ("len_66_hex", "0x" + "a" * 66),
    ("missing_0x_prefix", "a" * 64),
    ("uppercase_0X_prefix", "0X" + "a" * 64),
    ("only_0x", "0x"),
    ("empty_string", ""),
    ("leading_whitespace", " 0x" + "a" * 64),
    ("trailing_whitespace", "0x" + "a" * 64 + " "),
    ("oversized_10kb", "0x" + "a" * 10240),
    ("non_hex_char", "0x" + "g" + "a" * 63),
    ("non_ascii_char", "0x" + "\u4e2d" + "a" * 63),
    ("wrong_type_int", 0),
    ("wrong_type_bool", True),
    ("wrong_type_list", []),
    ("wrong_type_dict", {}),
    ("wrong_type_null", None),
]


# ---------------------------------------------------------------------------
# 3. Uint32 / Uint64 boundary cases
# ---------------------------------------------------------------------------

_COMMON_INVALID_UINT_CASES: List[Tuple[str, Any]] = [
    ("leading_zero_00", "0x00"),
    ("leading_zero_01", "0x01"),
    ("missing_0x_prefix", "1"),
    ("uppercase_0X_prefix", "0X1"),
    ("only_0x", "0x"),
    ("empty_string", ""),
    ("negative_after_0x", "0x-1"),
    ("negative_before_0x", "-0x1"),
    ("non_hex_char", "0x1g"),
    ("whitespace_padded", " 0x1 "),
    ("bare_int_zero", 0),
    ("bare_int_one", 1),
    ("wrong_type_bool", True),
    ("wrong_type_list", []),
    ("wrong_type_dict", {}),
]

INVALID_UINT32_CASES: List[Tuple[str, Any]] = [
    *_COMMON_INVALID_UINT_CASES,
    ("overflow_u32_max_plus_1", "0x100000000"),
    ("overflow_u64_max", "0xffffffffffffffff"),
]

INVALID_UINT64_CASES: List[Tuple[str, Any]] = [
    *_COMMON_INVALID_UINT_CASES,
    ("overflow_u64_max_plus_1", "0x10000000000000000"),
]

# Separated so each RPC suite can assert Rust's `+` sign parsing behavior explicitly.
RUST_PLUS_SIGN_UINT_CASES: List[str] = ["0x+1"]


# ---------------------------------------------------------------------------
# 4. JsonBytes boundary cases
# ---------------------------------------------------------------------------

INVALID_JSON_BYTES_CASES: List[Tuple[str, Any]] = [
    ("odd_length_1", "0x1"),
    ("odd_length_3", "0xabc"),
    ("missing_0x_prefix", "abcd"),
    ("uppercase_0X_prefix", "0Xabcd"),
    ("empty_string", ""),
    ("non_hex_char", "0xzz"),
    ("whitespace_padded", " 0xaa "),
    ("wrong_type_int", 123),
    ("wrong_type_bool", False),
    ("wrong_type_list", []),
    ("wrong_type_dict", {}),
]


# ---------------------------------------------------------------------------
# 5. Bool boundary cases
# ---------------------------------------------------------------------------

INVALID_BOOL_CASES: List[Tuple[str, Any]] = [
    ("str_true", "true"),
    ("str_false", "false"),
    ("int_zero", 0),
    ("int_one", 1),
    ("empty_list", []),
    ("empty_dict", {}),
    ("empty_string", ""),
]


# ---------------------------------------------------------------------------
# 6. Range ([Uint64; 2]) boundary factory
# ---------------------------------------------------------------------------


def _parse_non_negative_int(value: Union[int, str]) -> int:
    if isinstance(value, bool):
        raise ValueError("Range bound must be an int or hex string, not bool")
    if isinstance(value, str):
        parsed = int(value, 16) if value.startswith("0x") else int(value)
    else:
        parsed = int(value)
    if parsed < 0:
        raise ValueError(f"Range bound must be non-negative, got {parsed}")
    return parsed


def make_range_boundary_cases(
    low: Union[int, str], high: Union[int, str]
) -> List[Tuple[str, Any]]:
    """Build boundary cases for CKB 2-element hex range fields `[start, end]`.

    Covers `[0, 0]`, `[x, x]`, `[x, x+1]`, `[x+1, x]`, inverted bounds,
    missing/extra elements, null elements, and wrong container types.
    """
    low_int = _parse_non_negative_int(low)
    high_int = _parse_non_negative_int(high)
    low_hex = hex(low_int)
    low_plus_one_hex = hex(low_int + 1)
    high_hex = hex(high_int)
    high_plus_one_hex = hex(high_int + 1)

    cases: List[Tuple[str, Any]] = [
        ("zero_zero", ["0x0", "0x0"]),
        ("equal_bounds", [low_hex, low_hex]),
        ("single_step", [low_hex, low_plus_one_hex]),
        ("normal_range", [low_hex, high_hex]),
        ("inverted_single_step", [low_plus_one_hex, low_hex]),
    ]
    if high_int > low_int + 1:
        cases.append(("inverted_bounds", [high_hex, low_hex]))

    cases.extend(
        [
            ("empty_array", []),
            ("missing_second_element", [low_hex]),
            ("extra_third_element", [low_hex, high_hex, high_plus_one_hex]),
            ("null_first_element", [None, high_hex]),
            ("null_second_element", [low_hex, None]),
            ("both_null", [None, None]),
            ("wrong_type_scalar", low_hex),
            ("wrong_type_dict", {"start": low_hex, "end": high_hex}),
        ]
    )
    return cases


# ---------------------------------------------------------------------------
# 7. Enum boundary factory
# ---------------------------------------------------------------------------


def INVALID_ENUM_CASES(  # pylint: disable=invalid-name
    valid_values: Iterable[str],
    include_none: bool = False,
) -> List[Tuple[str, Any]]:
    """Build invalid enum cases for a set of valid string enum values.

    Generates case variants (upper/title/swapcase), whitespace-padded values,
    empty string, unknown value, and wrong JSON types. Excludes `None` by
    default because many CKB RPC enum parameters are `Option<Enum>`.
    """
    valid_list = list(valid_values)
    valid_set = set(valid_list)
    cases: List[Tuple[str, Any]] = []
    seen_values = set()

    def _add(case_id: str, candidate: Any) -> None:
        key = (type(candidate), repr(candidate))
        if key in seen_values:
            return
        if isinstance(candidate, str) and candidate in valid_set:
            return
        seen_values.add(key)
        cases.append((case_id, candidate))

    for val in valid_list:
        _add(f"upper_{val}", val.upper())
        _add(f"title_{val}", val.title())
        _add(f"swapcase_{val}", val.swapcase())
        _add(f"leading_space_{val}", f" {val}")
        _add(f"trailing_space_{val}", f"{val} ")

    _add("empty_string", "")
    _add("unknown_value", "__invalid_enum_value__")
    _add("wrong_type_int_zero", 0)
    _add("wrong_type_int_one", 1)
    _add("wrong_type_bool", True)
    _add("wrong_type_list", [])
    _add("wrong_type_dict", {})
    if include_none:
        _add("wrong_type_null", None)

    return cases
