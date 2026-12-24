# pylint: disable=too-many-lines
"""Phase Final F.1 (`FG-CFG-01`): Layer 1 `ckb.toml` config matrix & fail-fast suite.

Covers all 23 atomic test points assigned to `FG-CFG-01` in
`docs/test-design/domains/config_and_cli.md` and
`docs/test-design/rpc/config_and_cli_lifecycle.md`:
- L0 Smoke (12): `CFG-IN-01`..`CFG-IN-05`, `CFG-CFG-01`, `CFG-CFG-02`,
                 `CFG-CFG-11`..`CFG-CFG-14`
- L1 Core  (10): `CFG-OUT-10`, `CFG-SC-01`, `CFG-SC-02`, `CFG-CFG-03`..`CFG-CFG-10`
- L2 Full   (1): `CFG-ST-10`

All assertions verify real CKB node behavior (HTTP Prometheus metrics, RocksDB files,
log files/ANSI sequences, RPC responses, exact `ExitCode` & diagnostics) with dynamic
free ports, zero bare `time.sleep()`, and guaranteed process/temp-dir cleanup.
"""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sys
from typing import Any, Dict, List, Tuple

import pytest
import requests
import toml

from framework.config_asserter import (
    assert_chain_snapshots_equal,
    assert_prometheus_matches_node,
    capture_chain_snapshot,
)
from framework.helper.tx_pool_builder import (
    discover_dev_context,
    mine_tx_to_state,
    wait_tx_pool_synced,
)
from framework.light_fixture import find_free_port
from test_cases.config_v2.conftest import (
    ConfigNodeFactory,
    InitNodeOptions,
    ManagedConfigNode,
    is_tcp_listening,
    run_ckb_cli,
    send_and_optionally_commit_transfer,
    wait_until,
)

EXIT_CONFIG = 65
EXIT_PANIC = 101
_ANSI_ESC = "\x1b["


def _load_toml_dict(path: Path) -> Dict[str, Any]:
    return toml.loads(path.read_text(encoding="utf-8"))


def _write_toml_dict(path: Path, data: Dict[str, Any]) -> None:
    path.write_text(toml.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# L0 Smoke: TOML parsing, required fields, type checks, deny_unknown_fields
# ---------------------------------------------------------------------------


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-01", "INV-CFG-01")
@pytest.mark.parametrize(
    "case_name,bad_toml",
    [
        ("unterminated_string", 'data_dir = "unterminated\n'),
        ("malformed_section_header", "[chain\nspec = { file = 'specs/dev.toml' }\n"),
        ("truncated_key_value", 'data_dir = "data"\n[rpc]\nlisten_address =\n'),
    ],
)
def test_cfg_in_01_corrupted_toml_syntax_fail_fast(
    tmp_path: Path, case_name: str, bad_toml: str
) -> None:
    """Syntax-corrupted `ckb.toml` must fail fast with `ExitCode::Config (65)`."""
    node_dir = tmp_path / f"bad_syntax_{case_name}"
    node_dir.mkdir()
    (node_dir / "ckb.toml").write_text(bad_toml, encoding="utf-8")

    res = run_ckb_cli(["list-hashes", "-C", str(node_dir)])
    assert (
        res.returncode == EXIT_CONFIG
    ), f"[{case_name}] expected exit {EXIT_CONFIG}, got {res.returncode}: {res.combined}"
    assert (
        "Config Error" in res.stderr
    ), f"[{case_name}] unexpected stderr: {res.stderr}"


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
)
def test_cfg_in_02_missing_required_fields_fail_fast(
    cfg_node_factory: ConfigNodeFactory,
    missing_path: Tuple[str, ...],
    expected_field: str,
) -> None:
    """Omitting any required top-level or nested field fails fast with exact field name."""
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
    assert "missing field" in res.stderr and expected_field in res.stderr, (
        f"Missing {missing_path}: expected `missing field` mentioning "
        f"{expected_field!r}, got: {res.stderr}"
    )


def _set_nested(data: Dict[str, Any], key_path: Tuple[str, ...], value: Any) -> None:
    cursor: Dict[str, Any] = data
    for segment in key_path[:-1]:
        cursor = cursor.setdefault(segment, {})
    cursor[key_path[-1]] = value


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-03", "INV-CFG-01")
@pytest.mark.parametrize(
    "case_name,key_path,bad_value,expected_hint",
    [
        (
            "memory_tracker_negative",
            ("memory_tracker", "interval"),
            -1,
            "invalid value",
        ),
        (
            "memory_tracker_string",
            ("memory_tracker", "interval"),
            "abc",
            "invalid type",
        ),
        ("db_cache_size_negative", ("db", "cache_size"), -1, "invalid value"),
        ("rpc_threads_string", ("rpc", "threads"), "two", "invalid type"),
        (
            "logger_emit_sentry_non_bool",
            ("logger", "emit_sentry_breadcrumbs"),
            "yes",
            "invalid type",
        ),
        (
            "network_reuse_port_non_bool",
            ("network", "reuse_port_on_linux"),
            "yes",
            "invalid type",
        ),
        (
            "proxy_random_auth_non_bool",
            ("network", "proxy", "proxy_random_auth"),
            "yes",
            "invalid type",
        ),
        (
            "onion_port_u16_overflow",
            ("network", "onion", "onion_external_port"),
            70000,
            "invalid value",
        ),
        (
            "fee_estimator_invalid_enum",
            ("fee_estimator", "algorithm"),
            "InvalidAlgo",
            "unknown variant",
        ),
        (
            "rpc_unknown_module",
            ("rpc", "modules"),
            ["Chain", "UnknownMod"],
            "unknown variant",
        ),
    ],
)
def test_cfg_in_03_type_mismatch_overflow_and_invalid_enum(
    cfg_node_factory: ConfigNodeFactory,
    case_name: str,
    key_path: Tuple[str, ...],
    bad_value: Any,
    expected_hint: str,
) -> None:
    """Type errors, unsigned overflows, and invalid enums fail fast with exit code 65."""
    node = cfg_node_factory.init_node(name="type_err")
    parsed = _load_toml_dict(node.ckb_toml)
    _set_nested(parsed, key_path, bad_value)
    _write_toml_dict(node.ckb_toml, parsed)

    res = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert (
        res.returncode == EXIT_CONFIG
    ), f"[{case_name}] expected exit {EXIT_CONFIG}, got {res.returncode}: {res.combined}"
    assert (
        expected_hint in res.stderr.lower()
    ), f"[{case_name}] expected {expected_hint!r} in stderr, got: {res.stderr}"


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-04", "INV-CFG-01")
def test_cfg_in_04_deny_unknown_fields_strict_vs_lenient_matrix(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify exact `#[serde(deny_unknown_fields)]` dichotomy across all config sections."""
    node = cfg_node_factory.init_node(name="unk_matrix")
    base_cfg = _load_toml_dict(node.ckb_toml)

    # 1. Strict sections (`#[serde(deny_unknown_fields)]` -> exit 65 + exact unknown key).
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
        assert (
            "unknown field" in res.stderr and bad_key in res.stderr
        ), f"Strict section {label!r}: expected unknown field {bad_key!r}, got: {res.stderr}"

    # 2. Lenient sections (no `deny_unknown_fields` or `Option<Value>` -> exit 0).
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
    assert "ckb_dev" in parsed_hashes and parsed_hashes["ckb_dev"][
        "spec_hash"
    ].startswith("0x")


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-05", "INV-CFG-01", "INV-CFG-02")
def test_cfg_in_05_missing_ckb_toml_and_missing_chain_spec_fail_fast(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Missing `ckb.toml` or missing `specs/dev.toml` fails fast with `ExitCode::Config (65)`."""
    empty_dir = tmp_path / "uninitialized_dir"
    empty_dir.mkdir()
    res_no_toml = run_ckb_cli(["run", "-C", str(empty_dir)])
    assert res_no_toml.returncode == EXIT_CONFIG
    assert "Not a CKB directory" in res_no_toml.stderr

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
    # Lock FIND-CFG-08: relative `tmp_dir` created under `other_cwd` instead of `root_dir`.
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


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-02", "INV-CFG-02")
def test_cfg_cfg_02_custom_db_path_relative_and_absolute(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Custom relative & absolute `db.path` stores RocksDB files at the configured path."""
    # Relative `db.path`
    node_rel = cfg_node_factory.init_node(name="db_rel")
    cfg_rel = _load_toml_dict(node_rel.ckb_toml)
    cfg_rel["db"]["path"] = "custom_rocksdb_rel"
    _write_toml_dict(node_rel.ckb_toml, cfg_rel)

    node_rel.start()
    node_rel.mine_blocks(2)
    expected_tip_hash = node_rel.client.call("get_block_hash", ["0x2"], verbose=False)
    assert (node_rel.root_dir / "custom_rocksdb_rel" / "CURRENT").is_file()
    assert not (node_rel.root_dir / "data" / "db" / "CURRENT").exists()
    assert node_rel.stop_graceful() == 0

    # Restart and verify height & hash persist from custom `db.path`
    assert node_rel.start() == 2
    assert (
        node_rel.client.call("get_block_hash", ["0x2"], verbose=False)
        == expected_tip_hash
    )
    assert node_rel.stop_graceful() == 0

    # Absolute `db.path`
    abs_db_dir = tmp_path / "external_rocksdb_abs"
    node_abs = cfg_node_factory.init_node(name="db_abs")
    cfg_abs = _load_toml_dict(node_abs.ckb_toml)
    cfg_abs["db"]["path"] = str(abs_db_dir)
    _write_toml_dict(node_abs.ckb_toml, cfg_abs)

    node_abs.start()
    assert (abs_db_dir / "CURRENT").is_file()
    assert not (node_abs.root_dir / "data" / "db" / "CURRENT").exists()
    assert node_abs.stop_graceful() == 0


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
        'the option "store.cellbase_cache_size" in configuration files is deprecated '
        "since v0.100.0." in res.stderr
    ), f"Missing deprecation warning: {res.stderr}"

    node.start()
    node.mine_blocks(1)
    assert int(node.client.call("get_tip_block_number", [], verbose=False), 16) == 1
    assert node.stop_graceful() == 0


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
        assert (
            f'"{key}"' in res.stderr and "deprecated since v0.100.0." in res.stderr
        ), f"Expected deprecation warning for {key}: {res.stderr}"

    node.start()
    node.mine_blocks(1)
    assert int(node.client.call("get_tip_block_number", [], verbose=False), 16) == 1
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-13", "INV-CFG-01")
def test_cfg_cfg_13_legacy_notify_alert_keys_and_timeout_floor(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Legacy `[notify]` alert keys load when `timeout >= 100` and fail fast on `99`."""
    node = cfg_node_factory.init_node(name="legacy_notify")
    cfg = _load_toml_dict(node.ckb_toml)

    # Boundary failure: `notify_alert_timeout = 99` must still be rejected by `at_least_100`.
    cfg["notify"] = {
        "network_alert_notify_script": "echo ignored",
        "notify_alert_timeout": 99,
    }
    _write_toml_dict(node.ckb_toml, cfg)
    res_bad = run_ckb_cli(["list-hashes", "-C", str(node.root_dir)])
    assert res_bad.returncode == EXIT_CONFIG
    assert "a value at least 100" in res_bad.stderr

    # Legal boundary: `notify_alert_timeout = 100` boots cleanly.
    cfg["notify"]["notify_alert_timeout"] = 100
    _write_toml_dict(node.ckb_toml, cfg)
    node.start()
    assert int(node.client.call("get_tip_block_number", [], verbose=False), 16) == 0
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-CFG-14", "INV-CFG-01")
def test_cfg_cfg_14_legacy_alert_signature_and_indexer_sections_compat(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Legacy `[alert_signature]` and `[indexer]` sections with arbitrary keys boot cleanly."""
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

    node.start()
    node.mine_blocks(1)
    assert int(node.client.call("get_tip_block_number", [], verbose=False), 16) == 1
    assert node.stop_graceful() == 0


# ---------------------------------------------------------------------------
# L1 Core: Live subsystem configurations (db, metrics, memory_tracker, sentry,
#          logger, rpc, fee_estimator, remaining network keys)
# ---------------------------------------------------------------------------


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


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-07")
@pytest.mark.atomic_ids("CFG-CFG-03", "INV-CFG-01", "INV-CFG-02")
def test_cfg_cfg_03_db_options_and_options_file_matrix(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify valid `db.options`/`options_file`, auto-recreate default, and `FIND-CFG-07`."""
    node = cfg_node_factory.init_node(name="db_opts")
    custom_opts_file = node.root_dir / "custom.db-options"
    custom_opts_file.write_text(
        (node.root_dir / "default.db-options").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    # 1. Valid RocksDB CF `db.options` + custom `db.options_file` + deleted `default.db-options`.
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
    probe_bad_opt = node.probe_startup_failure(timeout=8.0)
    assert not probe_bad_opt.rpc_reachable
    assert (
        probe_bad_opt.returncode == EXIT_PANIC
    ), f"FIND-CFG-07: expected exit {EXIT_PANIC}, got {probe_bad_opt}"
    assert "failed to set database option" in probe_bad_opt.output

    # 3. Missing `db.options_file` fails fast with panic (`FIND-CFG-07`, exit 101).
    cfg_missing = _load_toml_dict(node.ckb_toml)
    cfg_missing["db"]["options"] = {}
    cfg_missing["db"]["options_file"] = "does_not_exist.db-options"
    _write_toml_dict(node.ckb_toml, cfg_missing)
    probe_missing = node.probe_startup_failure(timeout=8.0)
    assert not probe_missing.rpc_reachable
    assert probe_missing.returncode == EXIT_PANIC
    assert "failed to load the options file" in probe_missing.output


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-10", "CFG-CFG-04", "INV-CFG-01", "INV-CFG-03")
def test_cfg_out_10_and_cfg_04_metrics_prometheus_live_and_fail_fast(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify live Prometheus `GET /` parity, `GET /metrics` 404, disabled mode & fail-fast."""
    # 1. Enabled Prometheus exporter on random free port.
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

    # Confirm `GET /` matches tip=0, pending=0, then mine & submit pending tx and re-verify!
    resp_0 = requests.get(f"http://127.0.0.1:{metrics_port}/", timeout=3.0)
    assert resp_0.status_code == 200
    assert "text/plain" in resp_0.headers.get("content-type", "")
    assert_prometheus_matches_node(resp_0.text, expected_tip=0, expected_pending=0)

    # Lock FIND-CFG-04: `/metrics` and `POST /` return `404 Page Not Found`.
    resp_404 = requests.get(f"http://127.0.0.1:{metrics_port}/metrics", timeout=3.0)
    assert resp_404.status_code == 404 and resp_404.text == "Page Not Found"
    resp_post = requests.post(f"http://127.0.0.1:{metrics_port}/", timeout=3.0)
    assert resp_post.status_code == 404 and resp_post.text == "Page Not Found"

    node.mine_blocks(3)
    ctx = discover_dev_context(node.client)
    send_and_optionally_commit_transfer(
        node, ctx.account1_cell, amount_ckb=100, commit=False
    )
    wait_tx_pool_synced(node.client)

    def _metrics_synced() -> bool:
        body = requests.get(f"http://127.0.0.1:{metrics_port}/", timeout=2.0).text
        try:
            assert_prometheus_matches_node(body, expected_tip=3, expected_pending=1)
            return True
        except AssertionError:
            return False

    wait_until(_metrics_synced, timeout=10.0, desc="Prometheus tip=3 pending=1")
    assert node.stop_graceful() == 0
    assert not is_tcp_listening("127.0.0.1", metrics_port)

    # 2. Omitted `[metrics]` starts without launching any Prometheus exporter.
    node_off = cfg_node_factory.init_node(name="metrics_off")
    node_off.start()
    assert "Start prometheus exporter" not in node_off.read_log()
    assert node_off.stop_graceful() == 0

    # 3. Fail-fast: invalid `listen_address` and invalid exporter identifier name -> exit 65.
    node_bad = cfg_node_factory.init_node(name="metrics_bad")
    bad_addr_cfg = _load_toml_dict(node_bad.ckb_toml)
    bad_addr_cfg["metrics"] = {
        "exporter": {
            "prom": {"target": {"type": "prometheus", "listen_address": "not-an-addr"}}
        }
    }
    _write_toml_dict(node_bad.ckb_toml, bad_addr_cfg)
    probe_addr = node_bad.probe_startup_failure(timeout=8.0)
    assert probe_addr.returncode == EXIT_CONFIG
    assert "failed to parse listen_address" in probe_addr.output

    bad_name_cfg = _load_toml_dict(node_bad.ckb_toml)
    bad_name_cfg["metrics"] = {
        "exporter": {
            "bad name!": {
                "target": {"type": "prometheus", "listen_address": "127.0.0.1:0"}
            }
        }
    }
    _write_toml_dict(node_bad.ckb_toml, bad_name_cfg)
    probe_name = node_bad.probe_startup_failure(timeout=8.0)
    assert probe_name.returncode == EXIT_CONFIG
    assert "Invalid identifier" in probe_name.output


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
        assert int(node.client.call("get_tip_block_number", [], verbose=False), 16) == 1
        assert node.stop_graceful() == 0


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
        assert int(node.client.call("get_tip_block_number", [], verbose=False), 16) == 1
        assert node.stop_graceful() == 0

        # Non-`run` subcommands (like `replay`) initialize logger inside `SetupGuard` so
        # `sentry` status is observable; on dev / dirty builds CKB keeps sentry disabled
        # while still validating `[sentry]` fields and booting offline cleanly.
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


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-CFG-07", "INV-CFG-03")
def test_cfg_cfg_07_logger_file_stdout_color_extra_and_env_override(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `log_to_file`, `log_to_stdout`, `color`, `[logger.extra.*]`, and `CKB_LOG`."""
    # Case A: `log_to_file = false`, `log_to_stdout = true`, `color = false` -> no run.log, no ANSI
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
        desc="stdout info log",
    )
    assert (
        _ANSI_ESC not in node_no_file.read_log()
    ), "Expected no ANSI escape codes when `logger.color = false`"
    assert not (node_no_file.root_dir / "data" / "logs" / "run.log").exists()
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
    # stdout only receives pre-logger lines (if any) and must NOT contain `CKB service started`.
    assert "CKB service started" not in node_file.read_log()
    assert node_file.stop_graceful() == 0


def _assert_rpc_address_failures(node: ManagedConfigNode) -> None:
    """Assert invalid `rpc.listen_address` and occupied port both fail fast."""
    cfg_bad_addr = _load_toml_dict(node.ckb_toml)
    cfg_bad_addr["rpc"].pop("threads", None)
    cfg_bad_addr["rpc"]["listen_address"] = "not-a-valid-host:port"
    _write_toml_dict(node.ckb_toml, cfg_bad_addr)
    probe_bad = node.probe_startup_failure(timeout=8.0)
    assert not probe_bad.rpc_reachable
    assert probe_bad.returncode not in (None, 0)

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = int(blocker.getsockname()[1])
        cfg_busy = _load_toml_dict(node.ckb_toml)
        cfg_busy["rpc"]["listen_address"] = f"127.0.0.1:{busy_port}"
        _write_toml_dict(node.ckb_toml, cfg_busy)
        probe_busy = node.probe_startup_failure(timeout=8.0)
        assert not probe_busy.rpc_reachable
        assert probe_busy.returncode not in (None, 0)
        lowered = probe_busy.output.lower()
        assert "address already in use" in lowered or "addrinuse" in lowered
    finally:
        blocker.close()


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-07")
@pytest.mark.atomic_ids("CFG-SC-02", "CFG-CFG-08", "INV-CFG-01", "INV-CFG-03")
def test_cfg_sc_02_and_cfg_08_rpc_threads_and_listen_address_boundaries(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify `rpc.threads` (`1`, `2`, `0` panic) and `rpc.listen_address` fail-fast."""
    # 1. `rpc.threads = 1` logs exact count and handles 16 concurrent RPC calls cleanly.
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
                lambda _: int(
                    node_t1.client.call("get_tip_block_number", [], verbose=False), 16
                ),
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
    probe_t0 = node_t2.probe_startup_failure(timeout=8.0)
    assert not probe_t0.rpc_reachable
    assert probe_t0.returncode == EXIT_PANIC
    assert "Worker threads cannot be set to 0" in probe_t0.output

    # 4. Invalid `rpc.listen_address` and port-in-use conflict both fail fast.
    _assert_rpc_address_failures(node_t2)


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
        assert isinstance(resp, dict), f"[{label}] unexpected response: {resp!r}"
        if algo is None:
            # When fee_estimator is disabled, CKB returns a JSON-RPC error or default estimate.
            assert "error" in resp or "result" in resp
            if "error" in resp:
                assert (
                    resp["error"]["code"] != -32601
                ), "Experiment module must be enabled"
        else:
            assert "result" in resp and isinstance(
                resp["result"], str
            ), f"[{label}] expected valid hex fee_rate result, got {resp!r}"
            assert int(resp["result"], 16) >= 1_000
        assert node.stop_graceful() == 0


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
        info = node.client.call("local_node_info", [], verbose=False)
        assert isinstance(info["node_id"], str) and len(info["node_id"]) >= 20
        assert len(info["addresses"]) >= 1
        assert node.stop_graceful() == 0


# ---------------------------------------------------------------------------
# L2 Full: Custom `tx_pool.persisted_data` path graceful persistence roundtrip
# ---------------------------------------------------------------------------


@pytest.mark.domain_config
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CFG-ST-10", "INV-CFG-02", "INV-CFG-06")
def test_cfg_st_10_custom_tx_pool_persisted_data_path_graceful_restart(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """Custom `tx_pool.persisted_data` persists pending tx on `SIGTERM` and restores on restart."""
    custom_persisted = tmp_path / "custom_pool_store" / "pool_dump.bin"
    custom_persisted.parent.mkdir(parents=True, exist_ok=True)

    node = cfg_node_factory.init_node(name="pool_persist_path")
    cfg = _load_toml_dict(node.ckb_toml)
    cfg["tx_pool"]["persisted_data"] = str(custom_persisted)
    _write_toml_dict(node.ckb_toml, cfg)

    node.start()
    node.mine_blocks(2)
    ctx = discover_dev_context(node.client)
    tx_hash, recipient, _ = send_and_optionally_commit_transfer(
        node, ctx.account1_cell, amount_ckb=120, commit=False
    )
    wait_until(
        lambda: tx_hash
        in node.client.call("get_raw_tx_pool", [], verbose=False)["pending"],
        timeout=10.0,
        desc="tx enters pending pool",
    )

    assert node.stop_graceful() == 0
    persisted_files = list(custom_persisted.parent.glob("pool_dump*"))
    assert persisted_files and any(
        item.stat().st_size > 0 for item in persisted_files
    ), f"Expected non-empty persisted tx_pool under {custom_persisted.parent}"
    default_matches = list((node.root_dir / "data" / "tx_pool").glob("persisted_data*"))
    assert (
        not default_matches
    ), f"Default persisted_data should not exist when custom path is set: {default_matches}"

    # Restart in-place: pending tx must be restored and subsequently committable.
    node.start()
    wait_until(
        lambda: tx_hash
        in node.client.call("get_raw_tx_pool", [], verbose=False)["pending"],
        timeout=10.0,
        desc="persisted tx restored into pending pool after restart",
    )
    mine_tx_to_state(node.client, tx_hash, "committed")
    live_cell = node.client.call(
        "get_live_cell",
        [{"tx_hash": recipient.tx_hash, "index": hex(recipient.index)}, True],
        verbose=False,
    )
    assert live_cell["status"] == "live"
    assert node.stop_graceful() == 0
