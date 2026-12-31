"""Primary direct mTLS callback. No model or work sessions."""
import httpx
import pytest

from .test_network_gate import network, events
from .test_tool_result_recovery import waiting_tool


@pytest.mark.parametrize("network", ["direct_mtls"], indirect=True)
@pytest.mark.parametrize("case", ["accepted", "legacy", "stale_boot", "missing_proof", "wrong_proof",
                                 "foreign_call", "foreign_429", "revoked", "registration", "device", "binding", "lost_ack"])
async def test_bound_callback(network, monkeypatch, case):
    client, app, routers, _, _, other = network
    gate = app.state.gate
    sid, prefix, body = await waiting_tool(client)
    binding = gate.store._one("SELECT * FROM router_bindings WHERE id=?", (sid,))
    node, boot = binding["node_id"], binding["boot_id"]
    remote = routers[0 if node == "a" else 1]
    nodes = gate.nodes
    control = nodes.clients[node]
    snapshot = nodes.snapshots[node]
    original = control.request
    posts, reads, guards = [], [], []
    original_boot = gate.routing.recover_boot
    recoveries = []

    async def recover(row, **kwargs):
        recoveries.append(row["id"])
        return await original_boot(row, **kwargs)

    monkeypatch.setattr(gate.routing, "recover_boot", recover)
    native = "bound_tool_result_v1" in snapshot["capabilities"]
    if case == "legacy":
        snapshot["capabilities"] = [c for c in snapshot["capabilities"] if c != "bound_tool_result_v1"]
    elif not native:
        # Also exercise a Gate-only upgrade against an older paired Router.
        # Leave the actual delivery on that Router's legacy protocol.
        assert not nodes.can_bind_result(node, boot)
        assert (await client.post(prefix + "/tool_result", json=body)).status_code == 200
        assert sid in recoveries
        return
    assert nodes.can_bind_result(node, boot) == (case != "legacy")
    assert not nodes.can_bind_result(node, "other")
    snapshot["observed"] = 0

    async def send(method, path, **kwargs):
        if method == "GET":
            reads.append(path)
        if method != "POST" or not path.endswith("/tool_result"):
            return await original(method, path, **kwargs)
        headers = kwargs["headers"]
        posts.append(headers["Idempotency-Key"])
        if case == "legacy":
            assert "X-Atlas-Bound-Result" not in headers
            return await original(method, path, **kwargs)
        assert headers["X-Atlas-Bound-Result"] == "1"
        assert headers["X-Atlas-Boot"] == boot and headers["X-Atlas-Node"] == node
        if case == "stale_boot":
            headers["X-Atlas-Boot"] = "previous"

        async def change_authority(event, _):
            if event.endswith(".send_request_headers.started"):
                guards.append(event)
                if case == "revoked":
                    monkeypatch.setattr(nodes, "revoked", lambda n: n == node)
                if case == "registration":
                    monkeypatch.setitem(nodes.config, node, nodes.config[node].model_copy())
                if case == "device":
                    gate.store._exec("UPDATE devices SET revoked_at=1 WHERE device_id=?", (binding["device_id"],))
                if case == "binding":
                    gate.store._exec("UPDATE router_bindings SET boot_id='new' WHERE id=?", (sid,))

        kwargs["extensions"]["trace"] = change_authority
        if case == "device":
            kwargs["timeout"] = httpx.Timeout(5, connect=None)
        response = await original(method, path, **kwargs)
        if case == "missing_proof":
            del response.headers["X-Atlas-Bound-Result"]
        if case == "wrong_proof":
            response.headers["X-Atlas-Boot"] = "foreign"
        if case == "foreign_call":
            return httpx.Response(200, headers=response.headers, json=dict(response.json(), callId="other"))
        if case == "foreign_429":
            return httpx.Response(429, json={"error": "quota"})
        if case == "lost_ack":
            raise httpx.ReadError("ack lost")
        return response

    monkeypatch.setattr(control, "request", send)
    denied = await client.post(prefix + "/tool_result", json=body,
                               headers={"Authorization": "Bearer " + other["device_token"]})
    assert denied.status_code == 404 and not posts
    reply = await client.post(prefix + "/tool_result", json=body)
    assert len(posts) == 1
    record = remote.state.journal.command(posts[0])
    if case == "legacy":
        assert reply.status_code == 200 and "/v1/node" in reads and sid in recoveries
        return
    assert guards and sid not in recoveries and "/v1/node" not in reads
    assert snapshot["observed"] == 0
    if case in {"revoked", "registration", "device", "binding", "stale_boot"}:
        assert reply.status_code in {401, 403, 409, 503}, reply.text
        assert record is None
        return
    assert record["state"] == "complete" and record["status"] == 200
    if case == "accepted":
        assert reply.status_code == 200 and reply.json()["callId"] == body["callId"]
    else:
        assert reply.status_code == 503 and reply.json()["error"]["code"] == "command_outcome_unknown"
        assert node not in nodes.cooldown
    retry = await client.post(prefix + "/tool_result", json=body)
    assert retry.status_code == 200 and retry.json()["status"] == "accepted"
    assert sid in recoveries and len(posts) == 1
    if case != "accepted":
        assert "/v1/commands/" + posts[0] in reads
    final = next(e for e in await events(client, sid, "delivery", True) if e["type"] == "result")
    assert final["ok"] and final["text"].endswith(body["content"])
