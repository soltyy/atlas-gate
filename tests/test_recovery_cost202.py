"""An unrelated archive must not determine how long a withdrawal blocks the loop."""
import json
from types import SimpleNamespace

import pytest

from atlas_gate.gate.idle_files import reconcile_revocations
from atlas_gate.gate.operations import Operations
from atlas_gate.gate.routing import Routing
from atlas_gate.gate.store import Store


@pytest.mark.parametrize("work", ["withdraw", "usage", "context", "terminal"])
async def test_history_does_not_scale_recovery_work(tmp_path, work):
    store = Store(str(tmp_path / "gate.db"))
    nodes = SimpleNamespace(snapshots={"n": {"bootId": "new"}})
    Routing(store, nodes)
    operations = Operations(store)
    # A previous installation. Simulate an interrupted upgrade, then reopen.
    store._exec("DROP INDEX IF EXISTS router_operation_owner_turn")
    store._exec("DROP INDEX IF EXISTS router_pending_usage")
    store._exec("""WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<4000)
        INSERT INTO router_operations(id,device_id,session_id,turn_id,fingerprint,node_id,method,path,state,
                                      status,finished,accounted,created)
        SELECT i,'d','history-'||i,'t','x','n','POST','/prompt','complete',202,1,1,1 FROM seq""")
    for i in range(59):
        sid = "s" + str(i)
        store._exec("""INSERT INTO router_bindings
          (id,device_id,org,route,node_id,boot_id,local_id,model,roles,status,created,sdk_alias,idle_file_revoke)
          VALUES (?,'d','org','r','n','old',?,'m','[]','ready',1,?,?)""",
          (sid, sid, sid, json.dumps(dict(required=True, node_id='n', boot_id='old', local_id=sid, command=sid))))
    store.close()
    store = Store(str(tmp_path / "gate.db"))
    try:
        Routing(store, nodes)
        operations = Operations(store)
        db = store._db
        ticks = []
        db.set_progress_handler(lambda: ticks.append(1), 100)
        if work == "withdraw":
            await reconcile_revocations(SimpleNamespace(store=store, nodes=nodes, operations=operations))
        elif work == "usage":
            assert not operations.pending_usage()
        elif work == "context":
            assert db.execute("""SELECT MAX(created) AS ts FROM router_operations
                WHERE session_id=? AND turn_id IS NOT NULL AND finished=1""", ("s1",)).fetchone()[0] is None
        else:
            assert store._exec("UPDATE router_operations SET finished=1,accounted=1 WHERE session_id=? AND turn_id=?",
                               ("s1", "t")) == 0
        db.set_progress_handler(None, 0)
        assert len(ticks) < 100, (work, len(ticks) * 100)
        assert db.execute("SELECT COUNT(*) FROM router_operations").fetchone()[0] == 4000
    finally:
        store.close()
