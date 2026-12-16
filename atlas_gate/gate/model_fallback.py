"""An SDK selector can disappear without revoking an organisation's permission.

A substitution needs *both* a prior positive observation on the same account
and a complete current negative observation.  Last-known names alone are
suitable for the editor but never authorise changing a conversation's model.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from .crypto import canonical_json, sha256_hex
from .errors import GateError


def authoritative(info):
    meta = info.get('modelCatalog')
    if not isinstance(meta, dict) or type(meta.get('version')) is not int or meta['version'] != 1:
        return False
    now = time.time()
    observed, expiry = meta.get('observedAt'), meta.get('validUntil')
    if not (meta.get('source') == 'sdk' and meta.get('complete') is True
            and type(meta.get('cached')) is bool
            and isinstance(meta.get('revision'), str) and meta['revision'].strip()
            and type(observed) in (float, int) and now - 630 <= observed <= now + 30
            and info.get('ready') is True and isinstance(info.get('bootId'), str) and info['bootId']
            and isinstance(info.get('authentication'), dict)
            and info.get('backend') in ('claude', 'codex')
            and (info.get('authentication') or {}).get('state') in ('authenticated', 'not_required')):
        return False
    if meta['cached'] or expiry is not None:
        if not (type(expiry) in (float, int) and now < expiry and observed < expiry <= observed + 600):
            return False
    elif observed < now - 60:
        return False
    models = info.get('models')
    if not isinstance(models, list) or not models:
        return False
    values = set()
    for entry in models:
        name = entry.get('value') if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip() or name.strip() != name or name in values:
            return False
        values.add(name)
    default = meta.get('defaultModel')
    if default is not None and (not isinstance(default, str) or default not in values):
        return False
    defaults = [m['value'] for m in models if m.get('isDefault') is True or
                (info['backend'] == 'claude' and m['value'] == 'default')]
    if defaults != ([default] if default else []):
        return False
    hidden = meta.get('hiddenModelHashes')
    if not isinstance(hidden, list) or any(not isinstance(h, str) or len(h) != 64 or
                                           h.strip('0123456789abcdef') for h in hidden):
        return False
    return not any(sha256_hex(value) in hidden for value in values)


def catalog_key(info):
    """Only material changes invalidate signed model choices, not probe timestamps."""
    if not info or not isinstance(meta := info.get('modelCatalog'), dict):
        return None
    return (info.get('bootId'), info.get('backend'), meta.get('revision'),
            meta.get('defaultModel'), info.get('draining'), authoritative(info))


@dataclass(frozen=True)
class Replacement:
    public: dict
    nodes: frozenset[str]


class ModelCatalog:
    def __init__(self, store):
        self.store = store
        store._exec("""CREATE TABLE IF NOT EXISTS router_model_history(
            org TEXT, route TEXT, model TEXT, node TEXT, backend TEXT, account TEXT,
            PRIMARY KEY(org,route,model,node,backend,account))""")
        self.known = {tuple(row.values()) for row in store._all(
            'SELECT org,route,model,node,backend,account FROM router_model_history')}

    def bootstrap(self, nodes, org):
        # During a rolling upgrade the *prior Gate* has no durable account
        # attribute on old receipts. Anchor the observation on the same live
        # authenticated Router boot, plus an actual SDK history and usage.
        for nid, info in nodes.snapshots.items():
            n = nodes.config.get(nid)
            if (not n or not n.enabled or org.id not in n.orgs or nodes.revoked(nid)
                    or not info.get('ready') or info.get('draining') or 'modelCatalog' in info
                    or info.get('backend') not in ('claude', 'codex')
                    or n.backend and n.backend != info['backend']
                    or (info.get('authentication') or {}).get('state') != 'authenticated'):
                continue
            used = self.store._all('''SELECT DISTINCT route, model FROM router_bindings b
                WHERE b.org=? AND b.node_id=? AND b.boot_id=? AND b.status IN ('ready','closed','closing')
                AND b.sdk_id IS NOT NULL AND b.sdk_id != '' AND b.local_id IS NOT NULL
                AND EXISTS (SELECT 1 FROM router_usage_receipts u WHERE u.session_id=b.id)''',
                (org.id, nid, info.get('bootId')))
            for row in used:
                if (row['route'] in n.routes and any(m.route_id == row['route'] and m.model == row['model']
                        and org.route(m.route_id).enabled for m in org.models_of('router-agent'))):
                    self._remember((org.id, row['route'], row['model'], nid, info['backend'], n.account_group))

    def _remember(self, key):
        if key not in self.known:
            self.store._exec('INSERT OR IGNORE INTO router_model_history VALUES (?,?,?,?,?,?)', key)
            self.known.add(key)

    def observe(self, nodes, org):
        for node_id, info in nodes.snapshots.items():
            node = nodes.config.get(node_id)
            if (not node or not node.enabled or org.id not in node.orgs or not authoritative(info)
                    or node.backend and node.backend != info['backend'] or nodes.revoked(node_id)):
                continue
            available = {m['value'] for m in info['models']}
            for model in org.models_of('router-agent'):
                if org.route(model.route_id).enabled and model.route_id in node.routes and model.model in available:
                    key = (org.id, model.route_id, model.model, node_id, info['backend'], node.account_group)
                    self._remember(key)

    def plan(self, nodes, org, route, requested):
        """Return one deterministic target or no permit. Never cross a route/account."""
        rule = route.modelFallback
        if (route.kind != 'router-agent' or not route.enabled or not requested
                or rule and not rule.enabled):
            return None
        allowed = {m.model for m in org.models_of('router-agent') if m.route_id == route.id}
        if requested not in allowed:
            return None
        sources = {}
        for node_id, node in nodes.config.items():
            if not node.enabled or org.id not in node.orgs or route.id not in node.routes:
                continue
            info = nodes.snapshots.get(node_id, {})
            if (not authoritative(info) or info.get('draining') or nodes.revoked(node_id)
                    or node.backend and node.backend != info['backend']):
                return None
            current = {m['value'] for m in info['models']}
            meta = info['modelCatalog']
            if requested in current or sha256_hex(requested) in meta.get('hiddenModelHashes', []):
                return None
            key = (org.id, route.id, requested, node_id, info['backend'], node.account_group)
            if key in self.known:
                sources[node_id] = (key[4:], current, meta, info['bootId'])
        if not sources or len({v[0] for v in sources.values()}) != 1:
            return None

        # A rule is a direct substitution, not an instruction to walk a chain.
        choices = []
        if rule:
            choices.extend([('configured_replacement', rule.replacements.get(requested)),
                            ('route_default', rule.defaultModel)])
        defaults = {v[2].get('defaultModel') for v in sources.values()
                    if isinstance(v[2].get('defaultModel'), str)}
        if len(defaults) == 1 and all(v[2].get('defaultModel') in defaults for v in sources.values()):
            choices.append(('sdk_default', next(iter(defaults))))
        for reason, target in choices:
            if target not in allowed:
                continue
            eligible = frozenset(n for n, v in sources.items() if target in v[1])
            if not eligible:
                continue
            # A public, deterministic decision fingerprint contains no node or account identifiers.
            decision = dict(routeId=route.id, requestedModel=requested, effectiveModel=target, reason=reason)
            inputs = {n: [v[0], v[2]['revision'], v[3]] for n, v in sources.items()}
            revision = sha256_hex(canonical_json([org.id, decision, inputs, rule.model_dump() if rule else {}]))
            return Replacement(dict(decision, revision=revision), eligible)
        return None

    def project(self, nodes, org, body):
        self.observe(nodes, org)
        visible = {(m['route_id'], m['model']) for m in body['models'] if m.get('enabled', True)}
        plans = {}
        for m in org.models_of('router-agent'):
            if (m.route_id, m.model) in visible:
                continue
            plan = self.plan(nodes, org, org.route(m.route_id), m.model)
            if plan and (m.route_id, plan.public['effectiveModel']) in visible:
                plans[m.route_id, m.model] = plan.public
        if not plans:
            return
        body['modelReplacements'] = list(plans.values())
        for agent in body['agents']:
            old = agent.get('model')
            if not old:
                continue
            routes = {m.route_id for m in org.models if m.enabled and m.model == old
                      and (not agent['allowed_routes'] or m.route_id in agent['allowed_routes'])}
            if len(routes) == 1 and (change := plans.get((next(iter(routes)), old))):
                agent['model'] = change['effectiveModel']
