"""Slimmed non-Domain-5 HTTP RPC legacy smoke regressions from `replace_rpc`.

Legacy WS/TCP subscription cross-protocol checks (`test_websocket`, `test_telnet`)
and the 3 redundant subscription files (`test_sub_telnet_with_websocket.py`,
`test_telnet.py`, `test_websocket.py` — 400 pre-mined blocks, 333+ s blind sleeps,
`telnetlib`, and 10,000-connection fd exhaustion) are functionally replaced by
`test_cases/subscription_v2/` (78/78 `SUB-*` atomic points, with concurrency load
bounded to 30 WS + 30 TCP connections and a 65s keepalive window).
"""

import pytest
import requests

from framework.light_fixture import LightNodeOptions, light_dev_node


@pytest.fixture(scope="module", name="legacy_http_node")
def fixture_legacy_http_node(request):
    options = LightNodeOptions(
        name="replace_rpc_http_smoke",
        premine_blocks=0,
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


def test_without_header(legacy_http_node):
    """HTTP JSON-RPC batch works without explicit `Content-Type: application/json`."""
    resp = requests.post(
        f"{legacy_http_node.rpcUrl}/",
        data='[{"jsonrpc": "2.0", "method": "ping_peers", "params": [], "id": "1"}]',
        timeout=10,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list) and len(body) == 1
    assert body[0]["id"] == "1"
    assert body[0]["result"] is None


def test_01_with_error(legacy_http_node):
    """`get_block_by_number("0")` rejects missing `0x` prefix with -32602."""
    resp = legacy_http_node.getClient().call_full("get_block_by_number", ["0"])
    assert "error" in resp
    assert resp["error"]["code"] == -32602
    expected_error_message = (
        "Invalid parameter for `block_number`: Invalid Uint64 0: without `0x` prefix"
    )
    assert expected_error_message in resp["error"]["message"]


def test_01_with_error_2(legacy_http_node):
    """Missing required struct field `version` returns -32602 with field diagnostic."""
    resp = legacy_http_node.getClient().call_full("send_transaction", [{}])
    assert "error" in resp
    assert resp["error"]["code"] == -32602
    assert "missing field `version`" in resp["error"]["message"]
