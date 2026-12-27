"""EDT 1903 recovery after a real HTTP callback, with Gate and the Router stub."""
import copy
import hashlib
import json

import pytest

from atlas_gate.gate.operations import body_sha256
from .test_network_gate import create, events, network  # noqa: F401
from .test_recovery_coordinator import ack_body, inventory, post


@pytest.mark.parametrize("old_ledger", [False, True])
async def test_accepted_esc_output_preserves_edt_manifest_and_original_receipt(network, monkeypatch, old_ledger):
    client, app, routers, _, _, other = network
    state = app.state.gate
    sid = await create(client)
    path = "/harness/agent/sessions/" + sid
    turn = "t-esc"
    prompt = {"id": turn, "text": "call:echo"}
    started = await client.post(path + "/prompt?mode=async", json=prompt, headers={"Idempotency-Key": turn})
    assert started.status_code == 202, started.text
    call = next(e["callId"] for e in await events(client, sid, turn) if e["type"] == "tool_call")
    key = f"tool-result:{sid}:{call}"
    output = {"callId": call, "content": "Цвет \x1b[31mred\x1b[0m, literal \\u001b", "isError": False}
    # Independent fixture for Jackson's uppercase escapes. A literal backslash stays a backslash.
    wire = ('{"callId":' + json.dumps(call) + r',"content":"Цвет \u001B[31mred\u001B[0m, literal \\u001b","isError":false}').encode()
    assert json.loads(wire) == output
    java_sha = hashlib.sha256(wire).hexdigest()
    assert java_sha != body_sha256(output)
    accepted = await client.post(path + "/tool_result", content=wire,
                                 headers={"Idempotency-Key": key, "Content-Type": "application/json"})
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted", accepted.text
    stream = await events(client, sid, turn, terminal=True)
    assert stream[-1]["type"] == "result" and stream[-1]["text"].endswith(output["content"])
    alias = next(e["sessionId"] for e in stream if e["type"] == "session")
    binding = state.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    router = routers[0 if binding["node_id"] == "a" else 1]
    journal = router.state.journal
    rid = hashlib.sha256(f"{binding['device_id']}:{key}".encode()).hexdigest()

    def facts():
        return (state.store._one("SELECT * FROM router_operations WHERE id=?", (rid,)),
                journal.command(rid), journal.receipt(binding["local_id"], turn),
                state.store._all("SELECT * FROM usage WHERE kind='agent'"))

    if old_ledger:
        # Simulate the durable shape read after ALTER of a Gate 0.4.68 database.
        state.store._exec("UPDATE router_operations SET jackson_sha256=NULL WHERE id=?", (rid,))
    initial = facts()
    assert initial[0]["body_sha256"] == body_sha256(output)
    assert initial[0]["state"] == initial[1]["state"] == "complete"
    assert initial[2]["id"] == turn and len(initial[3]) == 1
    calls = []
    upstream = state.nodes.clients[binding["node_id"]]
    request = upstream.request

    async def trace(method, target, **kwargs):
        calls.append((method, target))
        return await request(method, target, **kwargs)

    monkeypatch.setattr(upstream, "request", trace)
    ref = {"sourceRef": "source", "sourceRunId": "run", "sessionId": sid}
    inv = await inventory(client, [ref])
    result = {"kind": "tool_result", "requestId": key, "turnId": turn, "callId": call,
              "bodySha256": java_sha, "localState": "accepted", "outputRef": "local:source:" + call}
    manifest = {
        "version": 1, "inventoryId": inv["inventoryId"], "sourceRef": "source", "sourceRunId": "run",
        "conversationId": "chat", "branchId": "branch", "sourceCheckpointVersion": 1,
        "source": {"gateRoot": state.public_url, "sessionId": sid, "historyAlias": alias,
                   "routeId": binding["route"], "model": binding["model"]},
        "operations": [{"kind": "prompt", "requestId": turn, "turnId": turn,
                        "bodySha256": body_sha256(prompt)}, result],
        "observation": {"turnId": turn, "lastAppliedSeq": stream[-1]["seq"]},
        "permissions": {"allowedRecovery": ["read_receipt", "apply_saved_ack", "resolve_source_checkpoint"],
                        "businessReplayAllowed": False},
    }
    cases = "/harness/recovery/cases"
    for label, wrong in (("content", wire.replace(b"red", b"RED")),
                         ("literal", wire.replace(b"001b", b"001B"))):
        assert json.loads(wrong) != output
        bad = copy.deepcopy(manifest)
        bad["operations"][1]["bodySha256"] = hashlib.sha256(wrong).hexdigest()
        denied = await client.post(cases, json=bad, headers={"Idempotency-Key": "wrong-" + label})
        assert denied.status_code == 409
        assert denied.json()["error"]["code"] == (
            "recovery_tool_digest_unregistered" if old_ledger else "recovery_source_conflict")
    assert not state.store._all("SELECT id FROM recovery_cases")
    if old_ledger:
        historical = copy.deepcopy(manifest)
        refused = await client.post(cases, json=historical, headers={"Idempotency-Key": "old-case"})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "recovery_tool_digest_unregistered"
        assert not state.store._all("SELECT id FROM recovery_cases")
        result["bodySha256"] = body_sha256(output)
    plan = await post(client, cases, manifest, "case")
    if old_ledger:
        for key_used in ("case", "old-case"):
            refused = await client.post(cases, json=historical, headers={"Idempotency-Key": key_used})
            assert refused.status_code == 409 and refused.json()["error"]["code"] == "recovery_source_conflict"
    assert plan["sourceManifestSha256"] == body_sha256(manifest)
    assert plan["next"]["businessDispatchAllowed"] is False
    persisted = state.store._one("SELECT manifest FROM recovery_cases WHERE id=?", (plan["recoveryId"],))
    assert json.loads(persisted["manifest"]) == manifest
    endpoint = cases + "/" + plan["recoveryId"]
    denied = await client.get(endpoint, headers={"Authorization": "Bearer " + other["device_token"]})
    assert denied.status_code in (403, 404)
    await post(client, "/harness/recovery/inventories/" + inv["inventoryId"] + "/seal", {"version": 1}, "seal")
    sealed = (await client.get(endpoint)).json()
    assert sealed["sourceManifestSha256"] == plan["sourceManifestSha256"]
    assert [op["outcome"] for op in sealed["operations"]] == ["terminal_success", "accepted"]
    action, = [a for a in sealed["actions"] if a["kind"] == "apply_saved_ack"]
    proof, = [e for e in sealed["evidence"] if e["evidenceId"] == action["evidenceId"]]
    assert body_sha256(proof["body"]) == action["evidenceSha256"]
    assert proof["body"]["payload"]["operation"] == result
    assert proof["body"]["payload"]["response"] == accepted.json()
    assert sealed["next"]["businessDispatchAllowed"] is False
    ack = ack_body(sealed)
    first = await client.post(endpoint + "/ack", json=ack)
    assert first.status_code == 200 and first.json()["state"] == "client-applied", first.text
    duplicate = await client.post(endpoint + "/ack", json=ack)
    assert duplicate.status_code == 200 and duplicate.json() == first.json()
    final = (await client.get(endpoint)).json()
    assert final["state"] == "completed" and final["next"]["businessDispatchAllowed"] is True
    assert final["resume"]["businessReplayAllowed"] is False
    assert all(method == "GET" or (method, target) == ("POST", "/v1/recovery/cases")
               for method, target in calls), calls
    assert facts() == initial


def test_escape_digest_distinguishes_literal_sequences_and_preserves_canonical_hash():
    from atlas_gate.gate.operations import jackson_result_sha256
    for ch in "\x0b\x0e\x0f\x1a\x1b\x1c\x1d\x1e\x1f":
        for prefix in ("", "\\", "\\\\", "\\\\\\", "\\u001b", "😸\n\b\f\r\t"):
            dto = dict(callId="a", content=prefix + ch, isError=True)
            plain = json.dumps(dto, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            java = plain[:-len(r'\u001b","isError":true}')] + ("\\u%04X" % ord(ch)) + '","isError":true}'
            assert json.loads(java) == dto
            assert jackson_result_sha256(dto) == hashlib.sha256(java.encode()).hexdigest()
            assert body_sha256(dto) == hashlib.sha256(plain.encode()).hexdigest()
    assert jackson_result_sha256(dict(dto, content=r"\u001b")) is None
    assert jackson_result_sha256(dict(dto, attachments=[])) is None
    assert jackson_result_sha256(dict(dto, isError=1)) is None
