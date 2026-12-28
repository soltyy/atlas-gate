"""Авторитетные окна Router: порядок наблюдений, свежесть и проекция route/model."""
from __future__ import annotations
import asyncio
import time

from urllib.parse import quote

import logging

log = logging.getLogger('atlas_gate')
FRESH_SECONDS = 300


# Older releases insert positional rows into router_context_windows. Keep the
# resolution in a side table so a rollback can still write that database.
WINDOW = """SELECT w.*, r.resolved FROM router_context_windows w
    LEFT JOIN router_window_models r ON w.node_id=r.node_id AND w.model=r.model
        AND w.boot_id=r.boot_id AND w.request_order=r.request_order
    WHERE w.node_id=? AND w.model=?"""


def resolved_model(info, model):
    for entry in info.get('models', []):
        if entry.get('value') == model:
            resolved = entry.get('resolved')
            return resolved if isinstance(resolved, str) and resolved else model
    return None


def positive(value):
    return value if type(value) is int and 0 < value < 2**63 else None


class ContextWindows:
    def __init__(self, state):
        self.state = state
        self.requested = asyncio.Event()
        self.pending = set()
        self.refresh_after = {}
        self.valid_until = float("inf")
        state.store._exec("""CREATE TABLE IF NOT EXISTS router_context_windows (
            node_id TEXT NOT NULL, model TEXT NOT NULL, boot_id TEXT NOT NULL,
            effective INTEGER, full INTEGER, source TEXT NOT NULL,
            binding_created REAL NOT NULL, turn_created REAL NOT NULL, request_order INTEGER NOT NULL,
            revision INTEGER, observed REAL NOT NULL, PRIMARY KEY(node_id,model))""")

        state.store._exec("""CREATE TABLE IF NOT EXISTS router_window_models (
            node_id TEXT NOT NULL, model TEXT NOT NULL, boot_id TEXT NOT NULL,
            request_order INTEGER NOT NULL, resolved TEXT NOT NULL, PRIMARY KEY(node_id,model))""")

    def save(self, node_id, model, boot, effective, full, source, epoch, order, revision=None,
             *, resolved=None, may_reuse=False, enrich=None):
        state = self.state
        info = state.nodes.snapshots.get(node_id)
        if not info or info.get('bootId') != boot:
            return False
        with state.store._lock:
            db = state.store._db
            old = db.execute(WINDOW, (node_id, model)).fetchone()
            if old and old['boot_id'] == boot:
                if old['source'] == 'router-catalog' and source != 'router-catalog' and old['effective'] is not None and time.time()-old['observed'] <= FRESH_SECONDS:
                    return False
                if source == old['source'] == 'router-catalog' and revision < old['revision']:
                    return False
                if source == old['source'] and (epoch[0],epoch[1],order) <= (old['binding_created'],old['turn_created'],old['request_order']):
                    return False
                if (may_reuse and effective and old['source'] == 'session-sdk'
                        and old['resolved'] == resolved and old['full'] and old['full'] >= effective
                        and time.time() - old['observed'] <= FRESH_SECONDS):
                    full = old['full']
            with db:
                if resolved is not None:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute("""INSERT OR REPLACE INTO router_window_models
                        (node_id,model,boot_id,request_order,resolved) VALUES (?,?,?,?,?)""",
                        (node_id,model,boot,order,resolved))
                db.execute("""INSERT INTO router_context_windows VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(node_id,model) DO UPDATE SET boot_id=excluded.boot_id,
                    effective=excluded.effective,full=excluded.full,source=excluded.source,
                    binding_created=excluded.binding_created,turn_created=excluded.turn_created,
                    request_order=excluded.request_order,revision=excluded.revision,observed=excluded.observed""",
                    (node_id,model,boot,effective,full,source,*epoch,order,revision,time.time()))
            if enrich is not None and may_reuse and full is not None:
                enrich['fullTokens'] = full
        return True

    def observe(self, binding, context, order, turn_created=None, *, enrich=False):
        if not isinstance(context,dict):
            return False
        model = binding['model']
        info = self.state.nodes.snapshots.get(binding['node_id']) or {}
        resolved = resolved_model(info, model)
        if not resolved or context.get('model') not in (model, resolved):
            return False
        # maxTokens is the effective capacity already normalized by Router, never total usage.
        value = positive(context.get('maxTokens'))
        full = positive(context.get('fullTokens'))
        if not value or (full and full < value):
            full = None
        # A session observation must name the actual model before it can
        # establish or reuse a full capacity for a moving alias.
        if context['model'] != resolved:
            full = None
        may_reuse = context['model'] == resolved and context.get('fullTokens') is None
        if turn_created is None:
            row = self.state.store._one('SELECT MAX(created) AS ts FROM router_operations WHERE session_id=? AND turn_id IS NOT NULL AND finished=1', (binding['id'],))
            turn_created = (row or {}).get('ts') or 0
        return self.save(binding['node_id'],model,binding['boot_id'],value,full,'session-sdk',
                         (binding['created'],turn_created),order, resolved=resolved,
                         may_reuse=may_reuse, enrich=context if enrich else None)

    def catalog(self, only=None):
        for node_id, info in self.state.nodes.snapshots.items():
            if only is not None and node_id != only:
                continue
            for model in info.get('models',[]):
                data = model.get('contextWindow')
                if 'contextWindow' in model and data is None:
                    old = self.state.store._one('SELECT * FROM router_context_windows WHERE node_id=? AND model=?',(node_id,model['value']))
                    if old and old['source']=='router-catalog' and old['boot_id']==info['bootId']:
                        self.save(node_id,model['value'],info['bootId'],None,None,'router-catalog',(0,0),time.time_ns(),old['revision'])
                    continue
                if not isinstance(data,dict) or data.get('source') != 'sdk':
                    continue
                revision = data.get('revision')
                if type(revision) is not int or revision < 0:
                    continue
                effective = positive(data.get('effectiveTokens'))
                full = positive(data.get('fullTokens'))
                if full is not None and effective is not None and full < effective:
                    effective, full = None, None
                self.save(node_id,model['value'],info['bootId'],effective,full,'router-catalog',(0,0),time.time_ns(),revision)

    def project(self, org, route, model):
        nodes = self.state.nodes
        candidates = [n for n in nodes.config.values() if n.enabled and not nodes.revoked(n.node_id)
            and org in n.orgs and route in n.routes and model in {m.get('value') for m in nodes.catalog.get(n.node_id,[])}]
        values, fulls, sources = [], [], []
        status = 'unknown'
        for node in candidates:
            row = self.state.store._one(WINDOW, (node.node_id, model))
            info = nodes.snapshots.get(node.node_id)
            if not row:
                return {'context_window':None,'context_full_window':None,'context_status':'unknown','limits_source':'unknown','context_source':'unknown'}
            if not info or row['boot_id'] != info.get('bootId') or time.monotonic()-info.get('observed',0) > FRESH_SECONDS:
                status = 'unavailable'
            elif (row['source'] == 'session-sdk'
                  and (row['resolved'] or model) != resolved_model(info, model)):
                status = 'unknown'
            elif time.time()-row['observed'] > FRESH_SECONDS:
                status = 'stale'
            elif row['effective'] is None:
                status = 'unknown'
            else:
                self.valid_until = min(self.valid_until, info['observed'] + FRESH_SECONDS,
                                       time.monotonic() + FRESH_SECONDS - (time.time() - row['observed']))
                values.append(row['effective']);fulls.append(row['full']);sources.append(row['source']);continue
            return {'context_window':None,'context_full_window':None,'context_status':status,'limits_source':'unknown','context_source':'unknown'}
        return {'context_window':min(values) if values else None,
                'context_full_window':min(fulls) if fulls and None not in fulls else None,
                'context_status':'current' if values else status,'limits_source':'router-sdk' if values else 'unknown',
                'context_source':'router-catalog' if sources and all(s=='router-catalog' for s in sources) else 'session-sdk' if values else 'unknown'}

    def _groups(self):
        groups = {node.node_id: {} for node in self.state.nodes.config.values() if node.enabled}
        rows = self.state.store._all("""SELECT node_id, model, created, boot_id, local_id, id
            FROM router_bindings WHERE status='ready' ORDER BY created DESC""")
        for row in rows:
            if row["node_id"] in groups:
                groups[row["node_id"]].setdefault(row["model"], row)
        # Re-project even if the last node was removed.
        return {key: (key, rows) for key, rows in groups.items()} or {None: (None, {})}

    async def _poll_node(self, group):
        node_id, selected = group
        async def sample(binding):
            order = time.time_ns()
            try:
                info = self.state.nodes.snapshots.get(binding['node_id'])
                if not info or info['bootId'] != binding['boot_id']:
                    return
                current = self.state.store._one(WINDOW, (node_id, binding["model"]))
                if (current and current["boot_id"] == info["bootId"] and current["source"] == "router-catalog"
                        and current["effective"] and time.time() - current["observed"] < FRESH_SECONDS):
                    return
                r = await asyncio.wait_for(self.state.nodes.request(binding['node_id'],'GET','/v1/sessions/'+quote(binding['local_id'],safe='')+'/context',expected_boot=binding['boot_id']),20)
                if r.status_code == 200:
                    self.observe(binding,r.json(),order)
            except Exception:
                # A missing session is not permission to start/resume an SDK process.
                return

        if node_id is not None:
            try:
                info = await asyncio.wait_for(self.state.nodes.probe(node_id), 20)
            except TimeoutError:
                info = None
            if info is not None and self.state.nodes.snapshots.get(node_id) is info:
                self.catalog(only=node_id)
                await asyncio.gather(*(sample(b) for b in selected.values()))
        await self.state.publish_contexts()

    async def poll(self):
        await asyncio.gather(*(self._poll_node(group) for group in self._groups().values()))

    async def before_profile(self):
        # A stale ETag must not return 304 for a previously current projection.
        # Expire the local evidence first. The remote refresh stays asynchronous.
        if time.monotonic() >= self.valid_until:
            self.state.project_contexts()
        self.demand()

    def invalidate(self, node_id):
        # A file read or a probe can discover a new boot. Discard old evidence
        # before the next profile read without issuing a second probe here.
        self.valid_until = 0
        self.refresh_after.pop(node_id, None)

    def demand(self, node_id=None):
        """Coalesce profile reads. No sustained timer or repeated scan of idle sessions."""
        now = time.monotonic()
        for key, node in self.state.nodes.config.items():
            if node.enabled and (node_id is None or node_id == key):
                if node_id is not None or self.refresh_after.get(key, 0) <= now:
                    self.pending.add(key)
        if self.pending:
            self.requested.set()

    async def run(self):
        await self.state.ready.wait()
        self.demand()
        running = set()

        async def sample(key, group):
            try:
                await self._poll_node(group)
                # Revalidate on demand before the evidence expires, never on a keystroke.
                self.refresh_after[key] = time.monotonic() + (FRESH_SECONDS * .75
                    if key in self.state.nodes.snapshots else 5)
            except Exception:
                self.refresh_after[key] = time.monotonic() + 5
                log.exception("Context refresh failed node=%s", key)
            finally:
                running.discard(key)
                if self.pending - running:
                    self.requested.set()

        async with asyncio.TaskGroup() as tasks:
            while True:
                await self.requested.wait()
                self.requested.clear()
                wanted = self.pending - running
                if not wanted:
                    continue
                self.pending -= wanted
                try:
                    groups = self._groups()
                except Exception:
                    log.exception("Context inventory failed")
                    continue
                for key in wanted & groups.keys():
                    running.add(key)
                    tasks.create_task(sample(key, groups[key]))
