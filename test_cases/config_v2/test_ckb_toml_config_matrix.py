# pylint: disable=too-many-lines
"""Phase Final F.1 (`FG-CFG-01`): Layer 1 `ckb.toml` config matrix & fail-fast suite.

Covers all 23 atomic test points assigned to `FG-CFG-01` in
`docs/test-design/domains/config_and_cli.md` and
`docs/test-design/rpc/config_and_cli_lifecycle.md`:
- L0 Smoke (11): `CFG-IN-01`..`CFG-IN-05`, `CFG-CFG-01`, `CFG-CFG-02`,
                 `CFG-CFG-11`..`CFG-CFG-14`
- L1 Core  (11): `CFG-OUT-10`, `CFG-SC-01`, `CFG-SC-02`, `CFG-CFG-03`..`CFG-CFG-10`
- L2 Full   (1): `CFG-ST-10`

All assertions verify real CKB node behavior (HTTP Prometheus metrics, RocksDB files,
log files/ANSI sequences, RPC responses, exact `ExitCode` & field/path diagnostics) with
dynamic free ports, zero bare `time.sleep()`, and guaranteed process/temp-dir cleanup.
"""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import signal
import socket
import sys
from typing import Any, Dict, List, Optional, Tuple

import pytest
import requests
import toml

from framework.config_asserter import (
    assert_chain_snapshots_equal,
    assert_h256,
    assert_prometheus_http_matches_node,
    capture_chain_snapshot,
)
from framework.helper.tx_pool_builder import (
    discover_dev_context,
    mine_tx_to_state,
)
from framework.light_fixture import find_free_port
from test_cases.config_v2.conftest import (
    ConfigNodeFactory,
    InitNodeOptions,
    ManagedConfigNode,
    is_tcp_listening,
    rpc_call,
    run_ckb_cli,
    send_and_optionally_commit_transfer,
    wait_node_tx_pool_synced,
    wait_until,
)

EXIT_CONFIG = 65
EXIT_PANIC = 101
_ANSI_ESC = "\x1b["


def _load_toml_dict(path: Path) -> Dict[str, Any]:
    return toml.loads(path.read_text(encoding="utf-8"))


def _write_toml_dict(path: Path, data: Dict[str, Any]) -> None:
    path.write_text(toml.dumps(data), encoding="utf-8")


def _format_toml_key_path(segments: Tuple[str, ...]) -> str:
    quoted = ", ".join(f'"{seg}"' for seg in segments)
    return f"key: [{quoted}]"


# ---------------------------------------------------------------------------
# L0 Smoke: TOML parsing, required fields, type checks, deny_unknown_fields
# ---------------------------------------------------------------------------


# TEST-MAP: CFG-IN-01
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-01", "INV-CFG-01")
@pytest.mark.parametrize(
    "case_name,bad_toml,expected_kind,expected_line",
    [
        (
            "unterminated_string",
            'data_dir = "unterminated\n',
            "NewlineInString",
            "line: Some(0)",
        ),
        (
            "malformed_section_header",
            "[chain\nspec = { file = 'specs/dev.toml' }\n",
            "Wanted",
            "line: Some(0)",
        ),
        (
            "truncated_key_value",
            'data_dir = "data"\n[rpc]\nlisten_address =\n',
            'Wanted { expected: "a value", found: "a newline" }',
            "line: Some(2)",
        ),
    ],
    ids=["unterminated_string", "malformed_section_header", "truncated_key_value"],
)
def test_cfg_in_01_corrupted_toml_syntax_fail_fast(
    tmp_path: Path,
    case_name: str,
    bad_toml: str,
    expected_kind: str,
    expected_line: str,
) -> None:
    """Syntax-corrupted `ckb.toml` fails fast with exit 65 & exact TOML kind/location."""
    node_dir = tmp_path / f"bad_syntax_{case_name}"
    node_dir.mkdir()
    (node_dir / "ckb.toml").write_text(bad_toml, encoding="utf-8")

    res = run_ckb_cli(["list-hashes", "-C", str(node_dir)])
    assert (
        res.returncode == EXIT_CONFIG
    ), f"[{case_name}] expected exit {EXIT_CONFIG}, got {res.returncode}: {res.combined}"
    assert "Config Error:" in res.stderr, f"[{case_name}] missing prefix: {res.stderr}"
    assert (
        expected_kind in res.stderr and expected_line in res.stderr
    ), f"[{case_name}] expected {expected_kind!r} & {expected_line!r}, got: {res.stderr}"


# TEST-MAP: CFG-IN-02
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-02", "INV-CFG-01")
@pytest.mark.parametrize(
    "missing_path,expected_field",
    [
        (("data_dir",), "data_dir"),
        (("chain",), "chain"),
        (("chain", "spec"), "spec"),
        (("logger",), "logger"),
        (("network",), "network"),
        (("rpc",), "rpc"),
        (("rpc", "listen_address"), "listen_address"),
        (("rpc", "modules"), "modules"),
        (("tx_pool",), "tx_pool"),
    ],
    ids=[
        "data_dir",
        "chain",
        "chain.spec",
        "logger",
        "network",
        "rpc",
        "rpc.listen_address",
        "rpc.modules",
        "tx_pool",
    ],
)
def test_cfg_in_02_missing_required_fields_fail_fast(
    cfg_node_factory: ConfigNodeFactory,
    missing_path: Tuple[str, ...],
    expected_field: str,
) -> None:
    """Omitting any required field fails fast with exact backtick field & parent path."""
    node = cfg_node_factory.init_node(name="req_field")
    parsed = _load_toml_dict(node.ckb_toml)
    target: Dict[str, Any] = parsed
    for segment in missing_path[:-1]:
        target = target[segment]
    del target[missing_path[-1]]
    _write_toml_dict(node.ckb_toml, parsed)

    res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert res.returncode == EXIT_CONFIG, (
        f"Missing {missing_path}: expected exit {EXIT_CONFIG}, "
        f"got {res.returncode}: {res.combined}"
    )
    expected_msg = f"missing field `{expected_field}`"
    expected_parent = _format_toml_key_path(missing_path[:-1])
    assert expected_msg in res.stderr and expected_parent in res.stderr, (
        f"Missing {missing_path}: expected {expected_msg!r} & {expected_parent!r}, "
        f"got: {res.stderr}"
    )


def _set_nested(data: Dict[str, Any], key_path: Tuple[str, ...], value: Any) -> None:
    cursor: Dict[str, Any] = data
    for segment in key_path[:-1]:
        cursor = cursor.setdefault(segment, {})
    cursor[key_path[-1]] = value


# TEST-MAP: CFG-IN-03
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-03", "INV-CFG-01")
@pytest.mark.parametrize(
    "case_name,key_path,bad_value,expected_msg",
    [
        (
            "memory_tracker_negative",
            ("memory_tracker", "interval"),
            -1,
            "invalid value: integer `-1`, expected u64",
        ),
        (
            "memory_tracker_string",
            ("memory_tracker", "interval"),
            "abc",
            'invalid type: string "abc", expected u64',
        ),
        (
            "db_cache_size_negative",
            ("db", "cache_size"),
            -1,
            "invalid value: integer `-1`, expected usize",
        ),
        (
            "rpc_threads_string",
            ("rpc", "threads"),
            "two",
            'invalid type: string "two", expected usize',
        ),
        (
            "logger_emit_sentry_non_bool",
            ("logger", "emit_sentry_breadcrumbs"),
            "yes",
            'invalid type: string "yes", expected a boolean',
        ),
        (
            "network_reuse_port_non_bool",
            ("network", "reuse_port_on_linux"),
            "yes",
            'invalid type: string "yes", expected a boolean',
        ),
        (
            "proxy_random_auth_non_bool",
            ("network", "proxy", "proxy_random_auth"),
            "yes",
            'invalid type: string "yes", expected a boolean',
        ),
        (
            "onion_port_u16_overflow",
            ("network", "onion", "onion_external_port"),
            70000,
            "invalid value: integer `70000`, expected u16",
        ),
        (
            "fee_estimator_invalid_enum",
            ("fee_estimator", "algorithm"),
            "InvalidAlgo",
            "unknown variant `InvalidAlgo`",
        ),
        (
            "rpc_unknown_module",
            ("rpc", "modules"),
            ["Chain", "UnknownMod"],
            "unknown variant `UnknownMod`",
        ),
    ],
    ids=[
        "memory_tracker_negative",
        "memory_tracker_string",
        "db_cache_size_negative",
        "rpc_threads_string",
        "logger_emit_sentry_non_bool",
        "network_reuse_port_non_bool",
        "proxy_random_auth_non_bool",
        "onion_port_u16_overflow",
        "fee_estimator_invalid_enum",
        "rpc_unknown_module",
    ],
)
def test_cfg_in_03_type_mismatch_overflow_and_invalid_enum(
    cfg_node_factory: ConfigNodeFactory,
    case_name: str,
    key_path: Tuple[str, ...],
    bad_value: Any,
    expected_msg: str,
) -> None:
    """Type errors, unsigned overflows, and invalid enums fail fast with exact key path."""
    node = cfg_node_factory.init_node(name="type_err")
    parsed = _load_toml_dict(node.ckb_toml)
    _set_nested(parsed, key_path, bad_value)
    _write_toml_dict(node.ckb_toml, parsed)

    res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert (
        res.returncode == EXIT_CONFIG
    ), f"[{case_name}] expected exit {EXIT_CONFIG}, got {res.returncode}: {res.combined}"
    expected_key = _format_toml_key_path(key_path)
    # TOML deserialization reports escaped quotes inside the Rust debug string.
    normalized_err = res.stderr.replace('\\"', '"')
    assert (
        expected_msg in normalized_err and expected_key in res.stderr
    ), f"[{case_name}] expected {expected_msg!r} & {expected_key!r}, got: {res.stderr}"


# TEST-MAP: CFG-IN-04
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-04", "INV-CFG-01")
def test_cfg_in_04_deny_unknown_fields_strict_vs_lenient_matrix(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify exact `#[serde(deny_unknown_fields)]` dichotomy across all 21 sections."""
    node = cfg_node_factory.init_node(name="unk_matrix")
    base_cfg = _load_toml_dict(node.ckb_toml)

    # 1. Strict sections (16 sections with `#[serde(deny_unknown_fields)]` -> exit 65).
    strict_cases: List[Tuple[str, Tuple[str, ...], str]] = [
        ("root", (), "unknown_root_key"),
        ("chain", ("chain",), "unknown_chain_key"),
        ("logger", ("logger",), "unknown_logger_key"),
        ("sentry", ("sentry",), "unknown_sentry_key"),
        ("metrics", ("metrics",), "unknown_metrics_key"),
        ("memory_tracker", ("memory_tracker",), "unknown_mem_key"),
        ("db", ("db",), "unknown_db_key"),
        ("store", ("store",), "unknown_store_key"),
        ("network", ("network",), "unknown_net_key"),
        ("network_onion", ("network", "onion"), "unknown_onion_key"),
        ("network_header_map", ("network", "sync", "header_map"), "unknown_hm_key"),
        ("rpc_tls_probe", ("rpc",), "tls_cert"),
        ("tx_pool", ("tx_pool",), "unknown_pool_key"),
        ("block_assembler", ("block_assembler",), "unknown_ba_key"),
        ("fee_estimator", ("fee_estimator",), "unknown_fee_key"),
        ("notify", ("notify",), "unknown_notify_key"),
    ]
    for label, path_keys, bad_key in strict_cases:
        mutated = toml.loads(toml.dumps(base_cfg))
        cursor = mutated
        for key in path_keys:
            cursor = cursor.setdefault(key, {})
        cursor[bad_key] = 1
        _write_toml_dict(node.ckb_toml, mutated)
        res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
        assert res.returncode == EXIT_CONFIG, (
            f"Strict section {label!r}: expected exit {EXIT_CONFIG}, "
            f"got {res.returncode}: {res.combined}"
        )
        exact_msg = f"unknown field `{bad_key}`"
        exact_path = _format_toml_key_path(path_keys)
        assert exact_msg in res.stderr and exact_path in res.stderr, (
            f"Strict section {label!r}: expected {exact_msg!r} & {exact_path!r}, "
            f"got: {res.stderr}"
        )

    # 2. Lenient sections (5 sections without `deny_unknown_fields` -> exit 0 + H256).
    lenient = toml.loads(toml.dumps(base_cfg))
    lenient["indexer_v2"] = {
        "unknown_idx_key": 1,
        "rich_indexer": {"unknown_rich_key": 2},
    }
    lenient["network"]["proxy"] = {"unknown_proxy_key": True}
    lenient["indexer"] = {"legacy_field": "ignored"}
    lenient["alert_signature"] = {"legacy_required": 2}
    _write_toml_dict(node.ckb_toml, lenient)

    res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir), "-f", "json"])
    assert res.returncode == 0, f"Lenient sections failed: {res.combined}"
    parsed_hashes = json.loads(res.stdout)
    assert "ckb_dev" in parsed_hashes
    assert_h256(parsed_hashes["ckb_dev"]["spec_hash"], "lenient.spec_hash")


# TEST-MAP: CFG-IN-05
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-05", "INV-CFG-01", "INV-CFG-02")
def test_cfg_in_05_missing_ckb_toml_and_missing_chain_spec_fail_fast(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Missing `ckb.toml` or missing `specs/dev.toml` fails fast with exit code 65."""
    empty_dir = tmp_path / "uninitialized_dir"
    empty_dir.mkdir()
    res_no_toml = run_ckb_cli(["run", "-C", str(empty_dir)])
    assert res_no_toml.returncode == EXIT_CONFIG
    assert "Not a CKB directory; initialize one with `ckb init`." in res_no_toml.stderr

    node = cfg_node_factory.init_node(name="missing_spec")
    node.dev_spec_toml.unlink()
    res_no_spec = run_ckb_cli(["run", "-C", str(node.root_dir)])
    assert res_no_spec.returncode == EXIT_CONFIG
    assert (
        "ChainSpec: file not found" in res_no_spec.stderr
    ), f"Unexpected missing-spec diagnostic: {res_no_spec.stderr}"


# ---------------------------------------------------------------------------
# L0 Smoke: Directory resolution, db.path, and all 10 legacy compatibility keys
# ---------------------------------------------------------------------------


# TEST-MAP: CFG-CFG-01
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CFG-08")
@pytest.mark.atomic_ids("CFG-CFG-01", "INV-CFG-02")
def test_cfg_cfg_01_data_dir_tmp_dir_relative_absolute_and_dash_c(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Verify relative & absolute `data_dir`/`tmp_dir` resolution and `-C <dir>` override.

    Locks `FIND-CFG-08`: `app_config.rs:derive_options` joins relative `data_dir` with
    `root_dir` (`-C`), whereas a relative `tmp_dir` is NOT joined with `root_dir` and is
    created under the process's current working directory instead.
    """
    other_cwd = tmp_path / "unrelated_cwd"
    other_cwd.mkdir()

    # Case A: relative `data_dir` anchors at `-C root_dir`; relative `tmp_dir` lands in cwd.
    node_rel = cfg_node_factory.init_node(name="rel_paths")
    rel_cfg = _load_toml_dict(node_rel.ckb_toml)
    rel_cfg["data_dir"] = "custom_rel_data"
    rel_cfg["tmp_dir"] = "custom_rel_tmp"
    _write_toml_dict(node_rel.ckb_toml, rel_cfg)

    node_rel.start(cwd=other_cwd)
    node_rel.mine_blocks(1)
    assert (node_rel.root_dir / "custom_rel_data" / "db" / "CURRENT").is_file()
    assert (node_rel.root_dir / "custom_rel_data" / "network" / "secret_key").is_file()
    assert (node_rel.root_dir / "custom_rel_data" / "tx_pool").is_dir()
    assert not (other_cwd / "custom_rel_data").exists()
    assert not (node_rel.root_dir / "data" / "db" / "CURRENT").exists()
    assert (other_cwd / "custom_rel_tmp").is_dir()
    assert not (node_rel.root_dir / "custom_rel_tmp").exists()
    assert node_rel.stop_graceful() == 0

    # Case B: absolute `data_dir` and absolute `tmp_dir` outside `root_dir`.
    abs_data = tmp_path / "external_abs_data"
    abs_tmp = tmp_path / "external_abs_tmp"
    node_abs = cfg_node_factory.init_node(name="abs_paths")
    abs_cfg = _load_toml_dict(node_abs.ckb_toml)
    abs_cfg["data_dir"] = str(abs_data)
    abs_cfg["tmp_dir"] = str(abs_tmp)
    _write_toml_dict(node_abs.ckb_toml, abs_cfg)

    node_abs.start(cwd=other_cwd)
    assert (abs_data / "db" / "CURRENT").is_file()
    assert (abs_data / "network" / "secret_key").is_file()
    assert abs_tmp.is_dir()
    assert not (node_abs.root_dir / "data" / "db" / "CURRENT").exists()
    assert node_abs.stop_graceful() == 0


# TEST-MAP: CFG-CFG-02
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-02", "INV-CFG-02")
def test_cfg_cfg_02_custom_db_path_relative_and_absolute(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Custom relative & absolute `db.path` stores & reloads RocksDB files accurately."""
    abs_db_dir = tmp_path / "external_rocksdb_abs"
    cases = (
        ("db_rel", "custom_rocksdb_rel", None),
        ("db_abs", str(abs_db_dir), abs_db_dir),
    )
    for name, configured_path, explicit_dir in cases:
        node = cfg_node_factory.init_node(name=name)
        cfg = _load_toml_dict(node.ckb_toml)
        cfg["db"]["path"] = configured_path
        _write_toml_dict(node.ckb_toml, cfg)

        target_db_dir = (
            explicit_dir
            if explicit_dir is not None
            else node.root_dir / configured_path
        )
        node.start()
        node.mine_blocks(2)
        expected_tip_hash = rpc_call(node.client, "get_block_hash", ["0x2"])
        assert (target_db_dir / "CURRENT").is_file()
        assert list(
            target_db_dir.glob("MANIFEST-*")
        ), f"Missing MANIFEST in {target_db_dir}"
        assert not (node.root_dir / "data" / "db" / "CURRENT").exists()
        assert node.stop_graceful() == 0

        # Restart and verify height & hash persist cleanly from custom `db.path`.
        assert node.start() == 2
        assert rpc_call(node.client, "get_block_hash", ["0x2"]) == expected_tip_hash
        assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-11
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-11", "INV-CFG-01")
def test_cfg_cfg_11_legacy_store_cellbase_cache_size_compat(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Legacy `store.cellbase_cache_size` emits deprecation warning and runs cleanly."""
    node = cfg_node_factory.init_node(name="legacy_store")
    cfg = _load_toml_dict(node.ckb_toml)
    cfg["store"]["cellbase_cache_size"] = 16
    _write_toml_dict(node.ckb_toml, cfg)

    res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert res.returncode == 0, f"list-hashes failed: {res.combined}"
    assert (
        'WARN: the option "store.cellbase_cache_size" in configuration files is '
        "deprecated since v0.100.0." in res.stderr
    ), f"Missing deprecation warning: {res.stderr}"

    node.start()
    node.mine_blocks(1)
    assert int(rpc_call(node.client, "get_tip_block_number"), 16) == 1
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-12
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-12", "INV-CFG-01")
def test_cfg_cfg_12_legacy_tx_pool_five_keys_compat(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """All 5 legacy `[tx_pool]` keys load cleanly; 3 deprecated keys emit v0.100.0 warnings."""
    node = cfg_node_factory.init_node(name="legacy_pool")
    cfg = _load_toml_dict(node.ckb_toml)
    cfg["tx_pool"].update(
        {
            "max_mem_size": 20_000_000,
            "max_cycles": 200_000_000_000,
            "max_verify_cache_size": 1000,
            "max_conflict_cache_size": 1000,
            "max_committed_txs_hash_cache_size": 1000,
        }
    )
    _write_toml_dict(node.ckb_toml, cfg)

    res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert res.returncode == 0, f"list-hashes failed: {res.combined}"
    for key in (
        "tx_pool.max_verify_cache_size",
        "tx_pool.max_conflict_cache_size",
        "tx_pool.max_committed_txs_hash_cache_size",
    ):
        expected_warn = (
            f'WARN: the option "{key}" in configuration files is deprecated '
            "since v0.100.0."
        )
        assert (
            expected_warn in res.stderr
        ), f"Missing warning {expected_warn!r}: {res.stderr}"

    node.start()
    node.mine_blocks(1)
    assert int(rpc_call(node.client, "get_tip_block_number"), 16) == 1
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-13
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-13", "INV-CFG-01")
def test_cfg_cfg_13_legacy_notify_alert_keys_and_timeout_floor(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Legacy `[notify]` alert keys load when `timeout >= 100` and fail fast on `99`."""
    node = cfg_node_factory.init_node(name="legacy_notify")
    cfg = _load_toml_dict(node.ckb_toml)

    cfg["notify"] = {
        "network_alert_notify_script": "echo ignored",
        "notify_alert_timeout": 99,
    }
    _write_toml_dict(node.ckb_toml, cfg)
    res_bad = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert res_bad.returncode == EXIT_CONFIG
    assert (
        re.search(
            r"invalid value: integer `99`, expected a value at least 100\b",
            res_bad.stderr,
        )
        is not None
        and 'key: ["notify", "notify_alert_timeout"]' in res_bad.stderr
    ), f"Unexpected notify_alert_timeout diagnostic: {res_bad.stderr}"

    cfg["notify"]["notify_alert_timeout"] = 100
    _write_toml_dict(node.ckb_toml, cfg)
    node.start()
    assert int(rpc_call(node.client, "get_tip_block_number"), 16) == 0
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-14
# TEST-MAP: CES-OUT-22
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-14", "CES-OUT-22", "INV-CFG-01")
def test_cfg_cfg_14_legacy_alert_signature_and_indexer_sections_compat(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """1. 写入旧版警报、签名与索引器配置。
    2. 启动并出块，核对链尖与空警报。
    """
    # 1. 写入旧版警报、签名与索引器配置。
    node = cfg_node_factory.init_node(name="legacy_sections")
    cfg = _load_toml_dict(node.ckb_toml)
    cfg["alert_signature"] = {
        "required": 2,
        "pubkeys": ["0x02" + "11" * 32],
    }
    cfg["indexer"] = {
        "store": "old_indexer_dir",
        "deprecated_nested": {"flag": True},
    }
    _write_toml_dict(node.ckb_toml, cfg)

    # 2. 启动并出块，核对链尖与空警报。
    node.start()
    node.mine_blocks(1)
    assert int(rpc_call(node.client, "get_tip_block_number"), 16) == 1
    assert rpc_call(node.client, "get_blockchain_info")["alerts"] == []
    assert node.stop_graceful() == 0


# ---------------------------------------------------------------------------
# L1 Core: Live subsystem configurations (db, metrics, memory_tracker, sentry,
#          logger, rpc, fee_estimator, remaining network keys)
# ---------------------------------------------------------------------------


# TEST-MAP: CFG-SC-01
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-SC-01", "INV-CFG-02", "INV-CFG-03")
def test_cfg_sc_01_db_cache_size_zero_and_small_value_persistence(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`db.cache_size = 0` (8MB internal fallback) and `16777216` persist txs accurately."""
    for label, cache_val in (("zero", 0), ("small16m", 16_777_216)):
        node = cfg_node_factory.init_node(name=f"db_cache_{label}")
        cfg = _load_toml_dict(node.ckb_toml)
        cfg["db"]["cache_size"] = cache_val
        _write_toml_dict(node.ckb_toml, cfg)

        node.start()
        ctx = discover_dev_context(node.client)
        tx_hash, recipient, change = send_and_optionally_commit_transfer(
            node, ctx.account1_cell, amount_ckb=150, commit=True
        )
        tracked_outpoints = [
            (ctx.account1_cell.tx_hash, hex(ctx.account1_cell.index)),
            (recipient.tx_hash, hex(recipient.index)),
            (change.tx_hash, hex(change.index)),
        ]
        before = capture_chain_snapshot(node.client, [tx_hash], tracked_outpoints)
        assert before.live_cells[tracked_outpoints[0]]["status"] == "unknown"
        assert before.live_cells[tracked_outpoints[1]]["status"] == "live"
        assert node.stop_graceful() == 0

        node.start()
        after = capture_chain_snapshot(node.client, [tx_hash], tracked_outpoints)
        assert_chain_snapshots_equal(before, after, label=f"db.cache_size={cache_val}")
        assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-03
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-07")
@pytest.mark.atomic_ids("CFG-CFG-03", "INV-CFG-01", "INV-CFG-02")
def test_cfg_cfg_03_db_options_and_options_file_matrix(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify valid `db.options`/`options_file`, auto-recreate, missing & corrupt fail-fast."""
    node = cfg_node_factory.init_node(name="db_opts")
    custom_opts_file = node.root_dir / "custom.db-options"
    custom_opts_file.write_text(
        (node.root_dir / "default.db-options").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # 1. Valid RocksDB CF `db.options` + custom `db.options_file` + deleted default auto-recreate.
    (node.root_dir / "default.db-options").unlink()
    cfg = _load_toml_dict(node.ckb_toml)
    cfg["db"]["options"] = {"write_buffer_size": "16777216"}
    cfg["db"]["options_file"] = "custom.db-options"
    _write_toml_dict(node.ckb_toml, cfg)

    node.start()
    assert (
        node.root_dir / "default.db-options"
    ).is_file(), "Expected `ckb run` to auto-recreate missing `default.db-options`"
    node.mine_blocks(1)
    assert node.stop_graceful() == 0

    # 2. Invalid RocksDB option name fails fast with panic (`FIND-CFG-07`, exit 101).
    cfg_bad_opt = _load_toml_dict(node.ckb_toml)
    cfg_bad_opt["db"]["options"] = {"nonexistent_rocksdb_option_xyz": "123"}
    _write_toml_dict(node.ckb_toml, cfg_bad_opt)
    probe_bad_opt = node.probe_startup_failure(timeout=15.0)
    assert not probe_bad_opt.rpc_reachable
    assert probe_bad_opt.returncode == EXIT_PANIC
    assert "failed to set database option" in probe_bad_opt.output

    # 3. Missing `db.options_file` fails fast with exact filename + `No such file`.
    cfg_missing = _load_toml_dict(node.ckb_toml)
    cfg_missing["db"]["options"] = {}
    cfg_missing["db"]["options_file"] = "does_not_exist.db-options"
    _write_toml_dict(node.ckb_toml, cfg_missing)
    probe_missing = node.probe_startup_failure(timeout=15.0)
    assert not probe_missing.rpc_reachable
    assert probe_missing.returncode == EXIT_PANIC
    assert (
        "failed to load the options file" in probe_missing.output
        and "does_not_exist.db-options" in probe_missing.output
        and "No such file" in probe_missing.output
    ), f"Unexpected missing options_file output: {probe_missing.output}"

    # 4. Corrupted `db.options_file` on disk fails fast with `RocksDBOptionsParser Error`.
    corrupt_opts = node.root_dir / "corrupt.db-options"
    corrupt_opts.write_text(
        "[InvalidSection\nnot_a_valid_option===???\n", encoding="utf-8"
    )
    cfg_corrupt = _load_toml_dict(node.ckb_toml)
    cfg_corrupt["db"]["options"] = {}
    cfg_corrupt["db"]["options_file"] = "corrupt.db-options"
    _write_toml_dict(node.ckb_toml, cfg_corrupt)
    probe_corrupt = node.probe_startup_failure(timeout=15.0)
    assert not probe_corrupt.rpc_reachable
    assert probe_corrupt.returncode == EXIT_PANIC
    assert (
        "failed to load the options file" in probe_corrupt.output
        and "RocksDBOptionsParser Error" in probe_corrupt.output
    ), f"Unexpected corrupt options_file output: {probe_corrupt.output}"


def _assert_metrics_disabled_and_fail_fast(
    cfg_node_factory: ConfigNodeFactory, prev_metrics_port: int
) -> None:
    """Verify omitted `[metrics]` binds no port and invalid addr/name fail fast with exit 65."""
    node_off = cfg_node_factory.init_node(name="metrics_off")
    node_off.start()
    assert "Start prometheus exporter" not in node_off.read_log()
    assert not is_tcp_listening("127.0.0.1", prev_metrics_port)
    assert node_off.stop_graceful() == 0

    node_bad = cfg_node_factory.init_node(name="metrics_bad")
    bad_addr_cfg = _load_toml_dict(node_bad.ckb_toml)
    bad_addr_cfg["metrics"] = {
        "exporter": {
            "prom": {"target": {"type": "prometheus", "listen_address": "not-an-addr"}}
        }
    }
    _write_toml_dict(node_bad.ckb_toml, bad_addr_cfg)
    probe_addr = node_bad.probe_startup_failure(timeout=15.0)
    assert probe_addr.returncode == EXIT_CONFIG
    assert (
        "failed to parse listen_address" in probe_addr.output
        and "invalid socket address syntax" in probe_addr.output
    )

    bad_name_cfg = _load_toml_dict(node_bad.ckb_toml)
    bad_name_cfg["metrics"] = {
        "exporter": {
            "bad name!": {
                "target": {"type": "prometheus", "listen_address": "127.0.0.1:0"}
            }
        }
    }
    _write_toml_dict(node_bad.ckb_toml, bad_name_cfg)
    probe_name = node_bad.probe_startup_failure(timeout=15.0)
    assert probe_name.returncode == EXIT_CONFIG
    assert 'Invalid identifier "bad name!"' in probe_name.output.replace('\\"', '"')


# TEST-MAP: CFG-OUT-10
# TEST-MAP: CFG-CFG-04
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-10", "CFG-CFG-04", "INV-CFG-01", "INV-CFG-03")
def test_cfg_out_10_and_cfg_04_metrics_prometheus_live_and_fail_fast(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify live Prometheus `GET /` parity, `GET /metrics` 404, disabled mode & fail-fast."""
    metrics_port = find_free_port("127.0.0.1")
    node = cfg_node_factory.init_node(name="metrics_on")
    cfg = _load_toml_dict(node.ckb_toml)
    cfg["metrics"] = {
        "exporter": {
            "prometheus": {
                "target": {
                    "type": "prometheus",
                    "listen_address": f"127.0.0.1:{metrics_port}",
                }
            }
        }
    }
    _write_toml_dict(node.ckb_toml, cfg)
    node.start()

    wait_until(
        lambda: is_tcp_listening("127.0.0.1", metrics_port),
        timeout=10.0,
        desc="Prometheus exporter TCP listen",
    )

    # Reconcile initial HTTP 200 + Content-Type + metrics against live RPC values.
    init_tip = int(rpc_call(node.client, "get_tip_block_number"), 16)
    init_pending = int(rpc_call(node.client, "tx_pool_info")["pending"], 16)
    assert init_tip == 0 and init_pending == 0
    assert_prometheus_http_matches_node(
        requests.get(f"http://127.0.0.1:{metrics_port}/", timeout=3.0),
        init_tip,
        init_pending,
    )

    # Lock FIND-CFG-04: `/metrics` and `POST /` return `404 Page Not Found`.
    for resp in (
        requests.get(f"http://127.0.0.1:{metrics_port}/metrics", timeout=3.0),
        requests.post(f"http://127.0.0.1:{metrics_port}/", timeout=3.0),
    ):
        assert resp.status_code == 404 and resp.text == "Page Not Found"

    # Mine 3 blocks & submit 1 pending tx, then dynamically reconcile Prometheus vs RPC!
    node.mine_blocks(3)
    pending_hash, _, _ = send_and_optionally_commit_transfer(
        node,
        discover_dev_context(node.client).account1_cell,
        amount_ckb=100,
        commit=False,
    )
    wait_node_tx_pool_synced(node.client)
    wait_until(
        lambda: pending_hash in rpc_call(node.client, "get_raw_tx_pool")["pending"],
        timeout=10.0,
        desc="pending tx visible in get_raw_tx_pool",
    )
    live_tip = int(rpc_call(node.client, "get_tip_block_number"), 16)
    live_pending = int(rpc_call(node.client, "tx_pool_info")["pending"], 16)
    assert live_tip == 3 and live_pending >= 1

    def _metrics_synced() -> bool:
        resp = requests.get(f"http://127.0.0.1:{metrics_port}/", timeout=2.0)
        try:
            assert_prometheus_http_matches_node(resp, live_tip, live_pending)
            return True
        except AssertionError:
            return False

    wait_until(_metrics_synced, timeout=10.0, desc="Prometheus synced with live RPC")
    assert node.stop_graceful() == 0
    assert not is_tcp_listening("127.0.0.1", metrics_port)

    _assert_metrics_disabled_and_fail_fast(cfg_node_factory, metrics_port)


# TEST-MAP: CFG-CFG-05
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-CFG-05", "INV-CFG-03")
def test_cfg_cfg_05_memory_tracker_interval_disabled_and_enabled(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `[memory_tracker]` `interval = 0` vs `1` live startup & platform log contract."""
    for interval_val, linux_marker in ((0, "disable"), (1, "enable")):
        node = cfg_node_factory.init_node(name=f"mem_tracker_{interval_val}")
        cfg = _load_toml_dict(node.ckb_toml)
        cfg["memory_tracker"] = {"interval": interval_val}
        _write_toml_dict(node.ckb_toml, cfg)

        node.start()
        node.mine_blocks(1)
        expected_marker = (
            "track current process: unsupported"
            if sys.platform == "darwin"
            else f"track current process: {linux_marker}"
        )
        wait_until(
            lambda m=expected_marker, n=node: m in n.read_log(),
            timeout=10.0,
            desc=f"log contains {expected_marker!r}",
        )
        assert int(rpc_call(node.client, "get_tip_block_number"), 16) == 1
        assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-06
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-CFG-06", "INV-CFG-01", "INV-CFG-03")
def test_cfg_cfg_06_sentry_dsn_org_fields_and_logger_breadcrumbs(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `[sentry]` empty/local/malformed DSN & `logger.emit_sentry_breadcrumbs` offline."""
    cases = [
        ("empty_dsn", "", None, None, False, True),
        (
            "malformed_dsn_degrades",
            "not-a-valid-dsn",
            "org1",
            "ops@local.invalid",
            False,
            True,
        ),
        (
            "local_unreachable_dsn",
            "http://public@127.0.0.1:1/1",
            "test-org",
            "qa@local.invalid",
            True,
            False,
        ),
    ]
    for label, dsn, org_ident, org_contact, breadcrumbs, expect_disabled in cases:
        node = cfg_node_factory.init_node(name=f"sentry_{label}")
        cfg = _load_toml_dict(node.ckb_toml)
        sentry_section: Dict[str, Any] = {"dsn": dsn}
        if org_ident is not None:
            sentry_section["org_ident"] = org_ident
        if org_contact is not None:
            sentry_section["org_contact"] = org_contact
        cfg["sentry"] = sentry_section
        cfg["logger"]["emit_sentry_breadcrumbs"] = breadcrumbs
        _write_toml_dict(node.ckb_toml, cfg)

        node.start()
        node.mine_blocks(1)
        assert int(rpc_call(node.client, "get_tip_block_number"), 16) == 1
        assert node.stop_graceful() == 0

        replay_tmp = node.root_dir / "replay_check"
        replay_tmp.mkdir()
        rep = run_ckb_cli(
            [
                "replay",
                "-C",
                str(node.root_dir),
                "--tmp-target",
                str(replay_tmp),
                "--profile",
                "1",
                "1",
            ]
        )
        assert rep.returncode == 0, f"[{label}] replay failed: {rep.combined}"
        if expect_disabled:
            assert "sentry is disabled" in rep.combined
        else:
            assert (
                "sentry is disabled" in rep.combined
                or "send stack trace to sentry" in rep.combined
            ), f"[{label}] unexpected sentry replay log: {rep.combined}"


# TEST-MAP: CFG-CFG-07
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-CFG-07", "INV-CFG-03")
def test_cfg_cfg_07_logger_file_stdout_color_extra_and_env_override(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `log_to_file`, `log_to_stdout`, `color` (false vs true), `extra` & `CKB_LOG`."""
    # Case A: `color = false`, `log_to_file = false`, `log_to_stdout = true` -> no ANSI, no run.log
    node_no_file = cfg_node_factory.init_node(name="log_no_file")
    cfg_a = _load_toml_dict(node_no_file.ckb_toml)
    cfg_a["logger"].update(
        {
            "filter": "info",
            "color": False,
            "log_to_file": False,
            "log_to_stdout": True,
        }
    )
    _write_toml_dict(node_no_file.ckb_toml, cfg_a)
    node_no_file.start()
    wait_until(
        lambda: "CKB service started" in node_no_file.read_log(),
        timeout=10.0,
        desc="stdout info log with color=false",
    )
    assert (
        _ANSI_ESC not in node_no_file.read_log()
    ), "Expected no ANSI escape codes when `logger.color = false`"
    assert not (node_no_file.root_dir / "data" / "logs" / "run.log").exists()
    assert node_no_file.stop_graceful() == 0

    # Contrast with `color = true` on stdout to confirm ANSI escape codes appear.
    cfg_a["logger"]["color"] = True
    _write_toml_dict(node_no_file.ckb_toml, cfg_a)
    node_no_file.start()
    wait_until(
        lambda: "CKB service started" in node_no_file.read_log(),
        timeout=10.0,
        desc="stdout info log with color=true",
    )
    assert (
        _ANSI_ESC in node_no_file.read_log()
    ), "Expected ANSI escape codes when `logger.color = true`"
    assert node_no_file.stop_graceful() == 0

    # Case B: `log_to_stdout = false`, `log_to_file = true`, `filter = "off"`,
    #         `[logger.extra.audit]`, plus `CKB_LOG = "info"` env override.
    node_file = cfg_node_factory.init_node(name="log_file_env")
    cfg_b = _load_toml_dict(node_file.ckb_toml)
    cfg_b["logger"].update(
        {
            "filter": "off",
            "color": True,
            "log_to_file": True,
            "log_to_stdout": False,
            "extra": {"audit": {"filter": "info"}},
        }
    )
    _write_toml_dict(node_file.ckb_toml, cfg_b)

    node_file.start(env={"CKB_LOG": "info"})
    run_log = node_file.root_dir / "data" / "logs" / "run.log"
    extra_log = node_file.root_dir / "data" / "logs" / "audit.log"
    wait_until(
        lambda: run_log.is_file()
        and "CKB service started" in run_log.read_text(errors="ignore"),
        timeout=10.0,
        desc="CKB_LOG=info overrides filter=off in run.log",
    )
    wait_until(
        lambda: extra_log.is_file() and extra_log.stat().st_size > 0,
        timeout=10.0,
        desc="extra logger audit.log populated",
    )
    # `log_to_stdout = false` suppresses ALL CKB log lines on separated stdout.
    stdout_text = node_file.read_stdout()
    assert stdout_text == "" and not any(
        tok in stdout_text for tok in ("INFO", "WARN", "ERROR", "DEBUG", "ckb_")
    ), f"Unexpected stdout output when log_to_stdout=false: {stdout_text!r}"
    assert node_file.stop_graceful() == 0


def _assert_rpc_address_failures(node: ManagedConfigNode) -> None:
    """Assert invalid `rpc.listen_address` and occupied port fail fast with exact exit 101."""
    cfg_bad_addr = _load_toml_dict(node.ckb_toml)
    cfg_bad_addr["rpc"].pop("threads", None)
    cfg_bad_addr["rpc"]["listen_address"] = "not-a-valid-host:port"
    _write_toml_dict(node.ckb_toml, cfg_bad_addr)
    probe_bad = node.probe_startup_failure(timeout=15.0)
    assert not probe_bad.rpc_reachable
    assert probe_bad.returncode == EXIT_PANIC
    assert (
        "config listen_address parsed" in probe_bad.output
        and "invalid port value" in probe_bad.output
    ), f"Unexpected invalid rpc.listen_address output: {probe_bad.output}"

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = int(blocker.getsockname()[1])
        cfg_busy = _load_toml_dict(node.ckb_toml)
        cfg_busy["rpc"]["listen_address"] = f"127.0.0.1:{busy_port}"
        _write_toml_dict(node.ckb_toml, cfg_busy)
        probe_busy = node.probe_startup_failure(timeout=15.0)
        assert not probe_busy.rpc_reachable
        # Linux CKB panic teardown can abort with SIGABRT (-6) after logging the
        # AddrInUse panic when background RocksDB/init threads race on exit.
        assert probe_busy.returncode in (EXIT_PANIC, -signal.SIGABRT), (
            f"Unexpected busy rpc.listen_address exit {probe_busy.returncode}: "
            f"{probe_busy.output}"
        )
        assert (
            "AddrInUse" in probe_busy.output
            and "Address already in use" in probe_busy.output
            and "panicked" in probe_busy.output
        ), f"Unexpected busy rpc.listen_address output: {probe_busy.output}"
    finally:
        blocker.close()


# TEST-MAP: CFG-SC-02
# TEST-MAP: CFG-CFG-08
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-07")
@pytest.mark.atomic_ids("CFG-SC-02", "CFG-CFG-08", "INV-CFG-01", "INV-CFG-03")
def test_cfg_sc_02_and_cfg_08_rpc_threads_and_listen_address_boundaries(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `rpc.threads` (`1`, `2`, `0` panic) and `rpc.listen_address` fail-fast."""
    # 1. `rpc.threads = 1` logs exact count and serves 16 requests from an 8-worker client pool.
    node_t1 = cfg_node_factory.init_node(name="rpc_t1")
    cfg_t1 = _load_toml_dict(node_t1.ckb_toml)
    cfg_t1["rpc"]["threads"] = 1
    _write_toml_dict(node_t1.ckb_toml, cfg_t1)
    node_t1.start()
    node_t1.mine_blocks(2)
    wait_until(
        lambda: "run rpc server with 1 threads" in node_t1.read_log(),
        timeout=10.0,
        desc="rpc threads=1 startup log",
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: int(rpc_call(node_t1.client, "get_tip_block_number"), 16),
                range(16),
            )
        )
    assert results == [2] * 16
    assert node_t1.stop_graceful() == 0

    # 2. `rpc.threads = 2` logs exact `2 threads`.
    node_t2 = cfg_node_factory.init_node(name="rpc_t2")
    cfg_t2 = _load_toml_dict(node_t2.ckb_toml)
    cfg_t2["rpc"]["threads"] = 2
    _write_toml_dict(node_t2.ckb_toml, cfg_t2)
    node_t2.start()
    wait_until(
        lambda: "run rpc server with 2 threads" in node_t2.read_log(),
        timeout=10.0,
        desc="rpc threads=2 startup log",
    )
    assert node_t2.stop_graceful() == 0

    # 3. `rpc.threads = 0` panics with exit 101 (`FIND-CFG-07`).
    cfg_t0 = _load_toml_dict(node_t2.ckb_toml)
    cfg_t0["rpc"]["threads"] = 0
    _write_toml_dict(node_t2.ckb_toml, cfg_t0)
    probe_t0 = node_t2.probe_startup_failure(timeout=15.0)
    assert not probe_t0.rpc_reachable
    assert probe_t0.returncode == EXIT_PANIC
    assert "Worker threads cannot be set to 0" in probe_t0.output

    # 4. Invalid `rpc.listen_address` and port-in-use conflict both fail fast with exit 101.
    _assert_rpc_address_failures(node_t2)


# TEST-MAP: CFG-CFG-09
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-CFG-09", "INV-CFG-03")
def test_cfg_cfg_09_fee_estimator_algorithms_and_none_mode(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `fee_estimator.algorithm` in `ConfirmationFraction`, `WeightUnitsFlow`, and `None`."""
    for label, algo in (
        ("confirmation_fraction", "ConfirmationFraction"),
        ("weight_units_flow", "WeightUnitsFlow"),
        ("omitted_none", None),
    ):
        node = cfg_node_factory.init_node(
            name=f"fee_est_{label}",
            options=InitNodeOptions(extra_modules=("Experiment",)),
        )
        cfg = _load_toml_dict(node.ckb_toml)
        if algo is not None:
            cfg["fee_estimator"] = {"algorithm": algo}
        else:
            cfg.pop("fee_estimator", None)
        _write_toml_dict(node.ckb_toml, cfg)

        node.start()
        node.mine_blocks(2)
        resp = node.client.call_full(
            "estimate_fee_rate", ["medium_priority"], timeout=3.0
        )
        assert (
            isinstance(resp, dict) and "error" not in resp
        ), f"[{label}] unexpected JSON-RPC error from estimate_fee_rate: {resp!r}"
        assert "result" in resp and isinstance(
            resp["result"], str
        ), f"[{label}] expected valid hex fee_rate result, got {resp!r}"
        # On a short dev chain with no congestion, all modes floor at `min_fee_rate = 1000`.
        assert int(resp["result"], 16) >= 1_000
        assert node.stop_graceful() == 0


# TEST-MAP: CFG-CFG-10
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-CFG-10", "INV-CFG-01", "INV-CFG-03")
def test_cfg_cfg_10_remaining_network_reuse_port_proxy_and_onion_keys(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `reuse_port_on_linux`, `proxy_random_auth`, and remaining `[network.onion]` keys."""
    for reuse_port, rand_auth in ((True, True), (False, False)):
        node = cfg_node_factory.init_node(name=f"net_rem_{reuse_port}")
        cfg = _load_toml_dict(node.ckb_toml)
        cfg["network"]["reuse_port_on_linux"] = reuse_port
        cfg["network"]["proxy"] = {
            "proxy_random_auth": rand_auth,
        }
        cfg["network"]["onion"] = {
            "listen_on_onion": False,
            "onion_private_key_path": str(node.root_dir / "custom_onion_key"),
            "tor_password": "local_test_password",
            "onion_external_port": 18115,
        }
        _write_toml_dict(node.ckb_toml, cfg)

        node.start()
        info = rpc_call(node.client, "local_node_info")
        assert isinstance(info["node_id"], str) and len(info["node_id"]) >= 20
        assert len(info["addresses"]) >= 1
        assert node.stop_graceful() == 0


# ---------------------------------------------------------------------------
# L2 Full: Custom `tx_pool.persisted_data` (absolute + relative) graceful restart
# ---------------------------------------------------------------------------


def _verify_custom_persisted_data_case(
    cfg_node_factory: ConfigNodeFactory,
    label: str,
    configured_path: str,
    explicit_path: Optional[Path],
) -> None:
    """Verify one custom `tx_pool.persisted_data` path survives `SIGTERM` and restart."""
    node = cfg_node_factory.init_node(name=f"pool_persist_{label}")
    target_path = (
        explicit_path if explicit_path is not None else node.root_dir / configured_path
    )
    target_path.parent.mkdir(parents=True, exist_ok=True)

    cfg = _load_toml_dict(node.ckb_toml)
    cfg["tx_pool"]["persisted_data"] = configured_path
    _write_toml_dict(node.ckb_toml, cfg)

    node.start()
    node.mine_blocks(2)
    tx_hash, recipient, _ = send_and_optionally_commit_transfer(
        node,
        discover_dev_context(node.client).account1_cell,
        amount_ckb=120,
        commit=False,
    )
    wait_until(
        lambda: tx_hash in rpc_call(node.client, "get_raw_tx_pool")["pending"],
        timeout=10.0,
        desc=f"[{label}] tx enters pending pool",
    )

    assert node.stop_graceful() == 0
    persisted_v1 = target_path.with_suffix(".v1")
    assert (
        persisted_v1.is_file() and persisted_v1.stat().st_size > 0
    ), f"[{label}] expected non-empty persisted tx_pool file {persisted_v1}"
    assert not list(
        (node.root_dir / "data" / "tx_pool").glob("persisted_data*")
    ), f"[{label}] default persisted_data should not exist"

    node.start()
    wait_until(
        lambda: tx_hash in rpc_call(node.client, "get_raw_tx_pool")["pending"],
        timeout=10.0,
        desc=f"[{label}] persisted tx restored into pending pool after restart",
    )
    mine_tx_to_state(node.client, tx_hash, "committed")
    live_cell = rpc_call(
        node.client,
        "get_live_cell",
        [{"tx_hash": recipient.tx_hash, "index": hex(recipient.index)}, True],
    )
    assert live_cell["status"] == "live"
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-ST-10
@pytest.mark.domain_config
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CFG-ST-10", "INV-CFG-02", "INV-CFG-06")
def test_cfg_st_10_custom_tx_pool_persisted_data_path_graceful_restart(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Both absolute and relative `tx_pool.persisted_data` persist & restore pending txs."""
    abs_persisted = tmp_path / "custom_pool_store" / "pool_dump"
    abs_persisted.parent.mkdir(parents=True, exist_ok=True)
    _verify_custom_persisted_data_case(
        cfg_node_factory, "abs", str(abs_persisted), abs_persisted
    )
    _verify_custom_persisted_data_case(
        cfg_node_factory, "rel", "custom_rel_pool/pool_rel", None
    )
