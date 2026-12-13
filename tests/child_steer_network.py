"""Loopback-only bridge for the real Router backends and synthetic SDK upstreams."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from unittest.mock import patch

import httpx

from atlas_gate.main import create_app
from atlas_gate.settings import Settings
from .test_network_gate import serve


@asynccontextmanager
async def gate_for_router(router_app, tmp_path, *, route="codex-sub", model="gpt-6.1-sol"):
    """Run an isolated Router ASGI app and a real Gate. Yield enrolled HTTP client and Gate app."""
    root = Path(tmp_path) / "child-162-gate"
    orgs = root / "orgs"
    orgs.mkdir(parents=True)
    test_org = Path(__file__).resolve().parents[1] / "atlas_gate/gate/orgs/test-org.json"
    org = json.loads(test_org.read_text(encoding="utf-8"))
    for row in org["routes"]:
        if row["id"] == "claude-sub":
            row["id"] = route
    for row in org["models"] + org["pricing"]:
        if row["route_id"] == "claude-sub":
            row.update(route_id=route, model=model)
    for routes in org["policy"]["routes_by_class"].values():
        if "claude-sub" in routes:
            routes[routes.index("claude-sub")] = route
    (orgs / "test-org.json").write_text(json.dumps(org), encoding="utf-8")
    node_file = root / "nodes.json"
    settings = Settings(
        _env_file=None, ATLAS_TOKEN="admin", ATLAS_GATE_TEST=True,
        ATLAS_GATE_DB=str(root / "gate.db"), ATLAS_GATE_KEY_PATH=str(root / "key.pem"),
        ATLAS_GATE_KEYRING_SECRET="test-secret", ATLAS_GATE_ORGS_DIR=str(orgs),
        ATLAS_GATE_KEYS_FILE=str(root / "no-keys"), ATLAS_GATE_NODES_FILE=str(node_file),
        ATLAS_GATE_NODE_PKI_DIR=str(root / "pki"), ATLAS_GATE_NODE_ENV_FILE=str(root / "no-node-env"),
    )
    async with serve(router_app) as router_url:
        router = router_app.state.settings
        token = router.ATLAS_TOKEN
        assert token and not router.ATLAS_TRUST_LOCAL
        node = {"node_id": router.ATLAS_NODE_ID, "url": router_url, "token_env": "CHILD_162_TEST_TOKEN",
                "orgs": ["test-org"], "routes": [route], "account_group": "isolated162"}
        node_file.write_text(json.dumps([node]), encoding="utf-8")
        with patch.dict(os.environ, {"CHILD_162_TEST_TOKEN": token}):
            gate_app = create_app(settings)
            async with serve(gate_app) as gate_url, httpx.AsyncClient(
                    base_url=gate_url, timeout=60, trust_env=False) as client:
                await gate_app.state.gate.ready.wait()
                request = await client.post("/harness/enroll/start", json={
                    "device_name": "isolated162", "platform": "test", "app_version": "1.0"})
                request.raise_for_status()
                start = request.json()
                approval = await client.post("/harness/enroll/approve", headers={"X-Atlas-Token": "admin"},
                    json={"user_code": start["user_code"], "org": "test-org", "user": {
                        "id": "test", "email": "test@test.invalid", "name": "test"}})
                approval.raise_for_status()
                poll = await client.post("/harness/enroll/poll", json={"device_code": start["device_code"]})
                poll.raise_for_status()
                client.headers["Authorization"] = "Bearer " + poll.json()["device_token"]
                yield client, gate_app
