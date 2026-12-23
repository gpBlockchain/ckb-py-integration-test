"""Reusable boundary-case pools for CKB JSON-RPC black-box testing.

Implements the 7 CKB common type boundary classes defined in
`docs/test-design/methodology.md` Section 2.1.1 plus JSON-RPC 2.0 protocol
framing cases:
1. `Uint32` / `Uint64` (`INVALID_UINT32_CASES`, `INVALID_UINT64_CASES`,
   `RUST_PLUS_SIGN_UINT_CASES`)
2. `H256` / `Byte32` (`VALID_H256_EDGE_CASES`, `INVALID_H256_CASES`)
3. `JsonBytes` (`INVALID_JSON_BYTES_CASES`)
4. `Option<T>` (`OPTION_OMIT`, `INVALID_OPTION_TYPE_CASES`,
   `make_option_boundary_cases`, `make_option_trailing_param_cases`)
5. `Enum` (`INVALID_ENUM_CASES`)
6. `Range [from, to]` (`make_range_boundary_cases`)
7. `Vec<T>` / `Struct` (`INVALID_VEC_TYPE_CASES`, `INVALID_STRUCT_TYPE_CASES`,
   `make_vec_boundary_cases`, `make_struct_boundary_cases`)
Plus `Bool` (`INVALID_BOOL_CASES`) and JSON-RPC 2.0 protocol framing
(`JSONRPC_FRAME_CASES`, `make_jsonrpc_frame_cases`).

Each pool exposes `(case_id, value)` tuples (or `(case_id, payload, expected_code)`
for JSON-RPC framing cases) so callers can feed them directly into
`@pytest.mark.parametrize` with stable, readable test IDs even for oversized
or non-UTF-8 payloads.

`RUST_PLUS_SIGN_UINT_CASES` is intentionally separated because Rust's
`from_str_radix` accepts a leading `+` sign in certain hex integer parsers,
allowing individual RPC tests to assert the exact contract explicitly.
"""

from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

# ---------------------------------------------------------------------------
# 0. JSON-RPC 2.0 protocol framing boundary cases
# ---------------------------------------------------------------------------


def make_jsonrpc_frame_cases(
    method: str = "get_tip_block_number",
) -> List[Tuple[str, Any, int]]:
    """Build JSON-RPC framing error cases for a given RPC method name.

    Returns `(case_id, raw_payload, expected_jsonrpc_error_code)` tuples.
    Note: CKB's `jsonrpc-http-server` returns `[]` (HTTP 200) for an empty
    batch `[]` rather than a JSON-RPC error object, so `non_object_request`
    (`123` -> `-32700`) is tested here instead.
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
# 1. Uint32 / Uint64 boundary cases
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
# 2. H256 / Byte32 boundary cases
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
# 3. JsonBytes boundary cases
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
# 4. Option<T> boundary cases & factories
# ---------------------------------------------------------------------------

OPTION_OMIT = object()

INVALID_OPTION_TYPE_CASES: List[Tuple[str, Any]] = [
    ("wrong_type_empty_str", ""),
    ("wrong_type_int", 123),
    ("wrong_type_bool", True),
    ("wrong_type_list", []),
    ("wrong_type_dict", {}),
]


def make_option_boundary_cases(
    valid_value: Any,
    invalid_value: Any = "__invalid_option_value__",
) -> List[Tuple[str, Any]]:
    """Build single-parameter `Option<T>` boundary cases.

    Covers positional omission (`OPTION_OMIT`), explicit `null` (`None`),
    valid `Some(valid_value)`, invalid inner value, and wrong JSON types
    whose Python type differs from `valid_value`.
    """
    cases: List[Tuple[str, Any]] = [
        ("omitted", OPTION_OMIT),
        ("explicit_null", None),
        ("some_valid", valid_value),
        ("some_invalid", invalid_value),
    ]
    for case_id, candidate in INVALID_OPTION_TYPE_CASES:
        if type(candidate) is not type(valid_value) and candidate != invalid_value:
            cases.append((case_id, candidate))
    return cases


def make_option_trailing_param_cases(
    required_prefix: List[Any],
    first_opt_valid: Any,
    second_opt_valid: Any,
) -> List[Tuple[str, List[Any]]]:
    """Build full positional `params` combinations for two trailing `Option<T>` args.

    Covers omitting all optionals, explicit `null` equivalence, `[..., null, some]`,
    `[..., some, null]`, `[..., some, some]`, and an extra trailing positional arg.
    """
    base = list(required_prefix)
    return [
        ("omit_all_optionals", list(base)),
        ("explicit_null_first_opt", [*base, None]),
        ("explicit_null_both_opts", [*base, None, None]),
        ("null_then_trailing_some", [*base, None, second_opt_valid]),
        ("some_then_omit_trailing", [*base, first_opt_valid]),
        ("some_then_null_trailing", [*base, first_opt_valid, None]),
        ("some_and_trailing_some", [*base, first_opt_valid, second_opt_valid]),
        (
            "extra_positional_arg",
            [*base, first_opt_valid, second_opt_valid, "extra_arg"],
        ),
    ]


# ---------------------------------------------------------------------------
# 5. Enum boundary factory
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
# 7. Vec<T> / Struct boundary cases & factories
# ---------------------------------------------------------------------------

INVALID_VEC_TYPE_CASES: List[Tuple[str, Any]] = [
    ("wrong_type_null", None),
    ("wrong_type_str", "not_a_list"),
    ("wrong_type_int", 123),
    ("wrong_type_bool", True),
    ("wrong_type_dict", {}),
]

INVALID_STRUCT_TYPE_CASES: List[Tuple[str, Any]] = [
    ("wrong_type_null", None),
    ("wrong_type_list", []),
    ("wrong_type_str", "not_an_object"),
    ("wrong_type_int", 0),
    ("wrong_type_bool", True),
]


def make_vec_boundary_cases(
    valid_item: Any,
    second_item: Any = None,
    invalid_item: Any = "__invalid_vec_item__",
    oversized_len: int = 1024,
) -> List[Tuple[str, Any]]:
    """Build boundary cases for CKB `Vec<T>` fields.

    Covers empty array `[]`, single element, multiple elements, duplicate
    elements, oversized array, invalid nested element, and non-array JSON types.
    """
    other_item = valid_item if second_item is None else second_item
    cases: List[Tuple[str, Any]] = [
        ("empty_vec", []),
        ("single_item", [valid_item]),
        ("multi_items", [valid_item, other_item]),
        ("duplicate_items", [valid_item, valid_item]),
        ("oversized_vec", [valid_item] * oversized_len),
        ("invalid_element", [invalid_item]),
        ("mixed_valid_and_invalid", [valid_item, invalid_item]),
    ]
    cases.extend(INVALID_VEC_TYPE_CASES)
    return cases


def _wrong_type_for_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "not_a_bool"
    if isinstance(value, int):
        return "not_an_int"
    if isinstance(value, str):
        return 12345
    if isinstance(value, list):
        return {"unexpected": "dict"}
    if isinstance(value, dict):
        return ["unexpected_list"]
    return {"unexpected": True}


def make_struct_boundary_cases(
    valid_struct: Dict[str, Any],
    required_keys: Optional[Iterable[str]] = None,
    nested_invalid_overrides: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, Any]]:
    """Build boundary cases for CKB JSON `Struct` objects.

    Covers empty object `{}`, each missing required key, explicit `null` for
    required keys, extra unknown key (for `#[serde(deny_unknown_fields)]`),
    nested wrong-type field overrides, and non-object JSON types.
    """
    req_keys = list(valid_struct.keys() if required_keys is None else required_keys)
    cases: List[Tuple[str, Any]] = [("empty_object", {})]

    for key in req_keys:
        missing = {k: v for k, v in valid_struct.items() if k != key}
        cases.append((f"missing_{key}", missing))
        nulled = dict(valid_struct)
        nulled[key] = None
        cases.append((f"null_{key}", nulled))

    extra = dict(valid_struct)
    extra["__unknown_field__"] = "unexpected"
    cases.append(("extra_unknown_key", extra))

    if nested_invalid_overrides is not None:
        overrides = nested_invalid_overrides
    elif req_keys:
        first_key = req_keys[0]
        overrides = {first_key: _wrong_type_for_value(valid_struct.get(first_key))}
    else:
        overrides = {}

    for field_name, bad_val in overrides.items():
        mutated = dict(valid_struct)
        mutated[field_name] = bad_val
        cases.append((f"invalid_field_{field_name}", mutated))

    cases.extend(INVALID_STRUCT_TYPE_CASES)
    return cases


# ---------------------------------------------------------------------------
# 8. Bool boundary cases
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
