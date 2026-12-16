"""Lost CREATE and sequential native resumes keep the original access requirements."""
import json
from types import SimpleNamespace

import pytest

from atlas_gate.gate.agent import _CreateSelection
from atlas_gate.gate.child_reports import check_grant, history_grant
from atlas_gate.gate.errors import GateError
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.schemas import GateAgentSessionCreate
from atlas_gate.sdk_tools import SdkTools
from .test_child_reports194 import OPT_IN, reports_node
from .test_create_isolation136 import scoped
from .test_interactive_delegation164 import db  # noqa: F401
from .test_routing import device


@pytest.fixture
def scenario(db):
    nodes, owner = reports_node(), device("owner")
    nodes.snapshots["b"]["draining"] = True
    principals = [SimpleNamespace(id=name, tools_allowlist=["echo"], allowed_routes=["sub"])
                  for name in ("alpha", "beta")]
    route = SimpleNamespace(id="sub", enabled=True, kind="router-agent")
    model = SimpleNamespace(route_id="sub", model="claude", reasoningPolicy=None)
    org = SimpleNamespace(routes=[route], route=lambda _: route, agents=principals,
                          sdk_tools=SdkTools(), models=[model], models_of=lambda _: [model])
    gate = SimpleNamespace(orgs={"org": org}, routing=Routing(db, nodes), publish_models_if_changed=lambda: None,
                           bodies={"org": {"models": [{"route_id": "sub", "model": "claude"}]}})

    async def refresh(*args):
        await nodes.refresh()

    nodes.refresh_for = refresh

    async def create(key, prior=None, agent=None):
        params = dict(OPT_IN, **scoped("history", agent)) if agent else {}
        if prior:
            params["resumeSessionId"] = prior["sdk_alias"]
        body = GateAgentSessionCreate(**params)
        selection = _CreateSelection(gate, owner, SimpleNamespace(headers={}), body)
        status, response = await gate.routing.create(owner, None, None, body.model_dump(exclude_none=True),
                                                      20, key, selection=selection)
        assert status == 200
        saved = gate.routing.get(json.loads(response)["id"], owner)
        assert ("childReportV1" in json.loads(response)["steering"]) == bool(agent)
        if prior:
            assert json.loads(response)["sessionRecovery"]["mode"] == "resumed"
        gate.routing.confirm_native(saved, "native")
        nodes.history[saved["local_id"]] = dict(id=saved["local_id"], nodeId="a", bootId="a",
                                                sdkSessionId="native", sessionRecovery={"busy": False})
        return saved

    return create, nodes, owner, org


@pytest.mark.parametrize(("role", "revoked"), [(None, 0), ("beta", 0), ("beta", 1)])
async def test_lost_create_rechecks_original_grant_after_last_reconcile(scenario, role, revoked):
    create, nodes, _, org = scenario
    first = await create("original", agent="alpha")
    nodes.fail_once = True
    with pytest.raises(GateError) as lost:
        await create("retry", first, role)
    assert lost.value.code == "command_outcome_unknown"
    assert len(nodes.dispatched) == 2

    request = nodes.request
    observed = []

    async def revoke_during_read(node, method, path, **kwargs):
        response = await request(node, method, path, **kwargs)
        if path.endswith("/reconcile"):
            observed.append(path)
            org.agents[revoked].tools_allowlist.clear()
        return response

    nodes.request = revoke_during_read
    with pytest.raises(GateError) as rejected:
        await create("retry", first, role)
    assert rejected.value.status == 403
    assert observed == [f"/v1/sessions/{first['local_id']}/reconcile"]
    assert len(nodes.dispatched) == 2
    nodes.request = request
    org.agents[revoked].tools_allowlist.append("echo")
    result = await create("retry", first, role)
    assert result["resume_sdk_id"] == first["sdk_id"]
    assert len(nodes.dispatched) == 3 and nodes.dispatched[-1] == nodes.dispatched[-2]


async def test_legacy_and_different_role_resume_keep_all_original_grants(scenario):
    create, nodes, owner, org = scenario
    first = await create("original", agent="alpha")
    legacy = await create("legacy", first)
    assert not legacy["child_reports"]
    assert legacy["report_grant"] == first["report_grant"]
    next_role = await create("second", legacy, "beta")
    again = await create("again", next_role, "beta")
    assert again["report_grant"] == next_role["report_grant"]
    final = await create("last", again)
    assert final["report_grant"] == again["report_grant"] and not final["child_reports"]
    for role in org.agents:
        role.tools_allowlist.clear()
        with pytest.raises(GateError) as rejected:
            check_grant(final, owner, org)
        assert rejected.value.status == 403
        with pytest.raises(GateError) as blocked:
            await create("blocked", final)
        assert blocked.value.status == 403
        assert len(nodes.dispatched) == 5
        role.tools_allowlist.append("echo")
    check_grant(final, owner, org)
    assert (await create("permitted", final))["report_grant"] == final["report_grant"]


def test_same_role_keeps_all_required_tools_without_nested_grants():
    def grant(agent, tools):
        return json.dumps(dict(user="owner", agent=agent, tools=tools), sort_keys=True)

    alpha = grant("alpha", ["read"])
    combined = history_grant(grant("alpha", ["echo"]), alpha)
    assert combined == grant("alpha", ["echo", "read"])
    union = history_grant(grant("beta", ["echo"]), combined)
    for _ in range(10):
        union = history_grant(alpha, union)
        union = history_grant(grant("beta", ["echo"]), union)
        union = history_grant(grant(None, []), union)
    assert json.loads(union)["inherited"] == [json.loads(combined)]


async def test_unprotected_history_keeps_legacy_api_and_does_not_gain_grants(scenario):
    create, nodes, _, _ = scenario
    initial = await create("initial")
    resumed = await create("resume", initial)
    assert resumed["report_grant"] is None and not resumed["child_reports"]
    assert all("childReports" not in json.loads(body) for _, _, _, body in nodes.dispatched)


async def test_resume_via_earlier_alias_cannot_skip_a_later_role_on_same_native_history(scenario):
    create, nodes, _, org = scenario
    before = await create("initial")
    later = await create("reports", before, "alpha")
    assert before["sdk_id"] == later["sdk_id"] and before["sdk_alias"] != later["sdk_alias"]
    org.agents[0].tools_allowlist.clear()
    with pytest.raises(GateError) as denied:
        await create("legacy", before)
    assert denied.value.status == 403
    assert len(nodes.dispatched) == 2
    org.agents[0].tools_allowlist.append("echo")
    legacy = await create("legacy", before)
    assert legacy["report_grant"] == later["report_grant"]


@pytest.mark.parametrize(("field", "value", "linked"), [
    ("node_id", "other", False), ("device_id", "other", False), ("org", "other", False),
    ("sdk_id", "different", False), ("status", "rejected", False), ("status", "closed", True),
    ("response", '{"resumed":false}', False), ("response", '{"resumed":1}', False),
    ("response", '{"resumed":true}', True),
])
async def test_history_match_needs_same_owner_and_proven_native_identity(scenario, db, field, value, linked):
    create, nodes, owner, _ = scenario
    before = await create("legacy")
    later = await create("after", before, "alpha")
    if field == "response":
        db._exec("UPDATE router_bindings SET sdk_id=NULL WHERE id=?", (later["id"],))
    db._exec(f"UPDATE router_bindings SET {field}=? WHERE id=?", (value, later["id"]))
    restored = Routing(db, nodes).resolve_resume(owner, "sub", "claude", before["sdk_alias"])
    assert restored["report_grant"] == (later["report_grant"] if linked else None)


async def test_known_prior_grant_cannot_mask_missing_scoped_history_grant(scenario, db):
    create, nodes, _, _ = scenario
    before = await create("alpha", agent="alpha")
    later = await create("beta", before, "beta")
    db._exec("UPDATE router_bindings SET report_grant=NULL WHERE id=?", (later["id"],))
    for source in (before, later):
        with pytest.raises(GateError) as denied:
            await create("legacy", source)
        assert denied.value.status == 403
    assert len(nodes.dispatched) == 2
