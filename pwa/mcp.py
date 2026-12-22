"""MCP (Model Context Protocol) server: pwa-next for AI assistants.

    pwa mcp --as <login> [--allow-changes]          (stdio, for the host's administrators)
    POST /mcp with "Authorization: Bearer pwa_..."   (Streamable HTTP, pwa/web/mcp_http.py)

Speaks JSON-RPC 2.0, written with the standard library only, because the MCP
SDK needs a newer Python than EL9 ships.

The server acts as one pwa-next account: on stdio the one named by --as, over
HTTP the owner of the personal access token.  That account's permissions decide
what it may change, exactly as on the web pages, because every change goes
through pwa.ops like the pages do.  Changes are recorded under History as
"<name> (via MCP)" (or "via MCP token “<token name>”") and published at once.
Change tools are offered only with --allow-changes, or for a token made with
"can change things"; each takes dry_run, which applies the change, reports what
would be published, and rolls it back.
"""
import datetime
import json
import re
import sys
import traceback

from . import __version__, authz, db, models as m, ops, publish, reports, services, specforms, testinfo

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")   # newest first
MAX_LIST = 200

INSTRUCTIONS = (
    "pwa-next holds the measurement plan for a set of perfSONAR hosts: hosts, host groups, tests, "
    "archives and meshes. A mesh is made of tasks; a task runs one test between the hosts of one group "
    "(every pair) or between two groups. Hosts read their configuration from published pSConfig files. "
    "Look things up before changing them; refer to hosts by full host name, to meshes by short name "
    "(slug), and to groups and tests by name. Changes are published immediately and recorded in History.")


class ToolError(Exception):
    """A problem the caller can fix; reported as a tool result with isError."""


# --------------------------------------------------------------------------
# lookups shared by the tools
# --------------------------------------------------------------------------

def _iso(dt):
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


def _find(session, model, key, *, fields, kind):
    """One object by id or by one of `fields` (case-insensitive); helpful error otherwise."""
    if key is None or str(key).strip() == "":
        raise ToolError("Say which %s." % kind)
    text = str(key).strip()
    if text.startswith("#") and text[1:].isdigit():      # "#12", as the pages show account numbers
        text = text[1:]
    if text.isdigit():
        obj = session.get(model, int(text))
        if obj is not None:
            return obj
    for field in fields:
        col = getattr(model, field)
        found = session.query(model).filter(col.ilike(text.replace("%", r"\%").replace("_", r"\_"),
                                                      escape="\\")).all()
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise ToolError("More than one %s is called %r; use its id: %s" % (
                kind, text, ", ".join(str(o.id) for o in found)))
    like = "%" + text.lower().replace("%", r"\%").replace("_", r"\_") + "%"
    near = session.query(model).filter(getattr(model, fields[0]).ilike(like, escape="\\")).limit(8).all()
    hint = ("; did you mean: " + ", ".join(repr(getattr(o, fields[0])) for o in near)) if near else ""
    raise ToolError("No %s %r%s." % (kind, text, hint))


def _host(session, name):
    return _find(session, m.Host, name, fields=("hostname", "display_name"), kind="host")


def _group(session, name):
    return _find(session, m.HostGroup, name, fields=("name",), kind="host group")


def _test(session, name):
    return _find(session, m.Test, name, fields=("name",), kind="test")


def _mesh(session, name):
    return _find(session, m.Mesh, name, fields=("slug", "name"), kind="mesh")


def _stale_cutoff():
    return datetime.datetime.utcnow() - datetime.timedelta(days=reports.STALE_DAYS)


def _host_row(h):
    info = h.info or {}
    return {"hostname": h.hostname, "name": h.shown_name if hasattr(h, "shown_name") else h.hostname,
            "site": h.site, "source": h.source, "communities": h.communities or [],
            "offers": h.capabilities or [], "version": info.get("pshost-toolkitversion")
            or info.get("pshost-bundle-version"), "last_seen_in_lookup_service": _iso(h.last_seen),
            "gone_quiet": bool(h.source == "lookup" and h.last_seen and h.last_seen < _stale_cutoff())}


def _task_row(t, membership=None):
    row = {"task": t.name, "mesh": t.mesh.slug, "enabled": t.enabled, "test": t.test.name,
           "test_type": t.test.type, "repeat": t.test.repeat or "continuous", "topology": t.topology,
           "group": t.group_a.name if t.group_a else None}
    if t.topology == "disjoint":
        row["second_group"] = t.group_b.name if t.group_b else None
    if membership is not None:
        hosts = {h.id for h in membership.of(t.group_a)}
        if t.topology == "disjoint":
            hosts |= {h.id for h in membership.of(t.group_b)}
        row["hosts"] = len(hosts)
    return row


def _holders(session, scope_type, obj):
    out = []
    for g, p in authz.grants_on(session, scope_type, obj):
        out.append({"who": p.name if isinstance(p, m.Team) else p.label,
                    "kind": "team" if isinstance(p, m.Team) else "person", "role": g.role,
                    "for": "this item" if g.scope_id else "every item of this kind"})
    return out


# --------------------------------------------------------------------------
# the server
# --------------------------------------------------------------------------

class Server:
    def __init__(self, session_factory, cfg, login=None, allow_changes=False, user_id=None, via="MCP"):
        """Act as the account named by `login` (stdio) or, when user_id is given, as that account (HTTP)."""
        self.Session, self.cfg, self.allow_changes, self.via = session_factory, cfg, allow_changes, via
        # On stdio the login, not the account id, decides who the server is: it is looked up
        # again on every call, so a server still running when its account is merged into
        # another one follows the login to the account that now holds it.
        self.login = None if user_id is not None else login
        if user_id is None:
            s = self.Session()
            try:
                user_id = self._resolve_user(s, login).id
            finally:
                s.close()
        self.user_id = user_id
        self.tools = [t for t in TOOLS if allow_changes or not t["changes"]]
        self.initialized = False

    @staticmethod
    def _resolve_user(s, login):
        login = (login or "").strip()
        if not login:
            raise SystemExit("pwa mcp: say which account to act as (--as <login>)")
        user, problem = Server._find_user(s, login)
        if user is None:
            raise SystemExit("pwa mcp: " + problem)
        return user

    @staticmethod
    def _find_user(s, login):
        """The account `login` leads to now, as (user, None), or (None, why not)."""
        login = (login or "").strip()
        user = s.query(m.User).filter_by(subject=login).one_or_none()
        if user is None:
            alias = s.get(m.UserIdentity, login)
            user = alias.user if alias else None
        if user is None:
            found = s.query(m.User).filter(m.User.email.ilike(login)).all()
            real = [u for u in found if not u.is_placeholder]
            if len(real) > 1:
                return None, "more than one account uses %s; give its login instead" % login
            user = real[0] if real else None
        if user is None:
            return None, "no account %r (it appears after its first sign-in on the web)" % login
        if user.is_placeholder:
            return None, "%r is an imported account not yet tied to a login" % login
        if not user.active:
            return None, "the account %s is disabled" % user.label
        return user, None

    def _user(self, s):
        """The account to act as for this call, as (user, None), or (None, why not)."""
        if self.login is None:
            user = s.get(m.User, self.user_id)
            if user is None or not user.active:
                return None, "This account has been removed or disabled."
            return user, None
        user, problem = self._find_user(s, self.login)
        if user is None:
            return None, "Cannot act as %s now: %s." % (self.login, problem)
        self.user_id = user.id
        return user, None

    # -- JSON-RPC -------------------------------------------------------------

    def handle(self, msg):
        """One incoming message -> the response object, or None for a notification."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid request")
        method, params, mid = msg["method"], msg.get("params") or {}, msg.get("id")
        notification = "id" not in msg
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [_describe(t) for t in self.tools]}
            elif method == "tools/call":
                result = self._call(params)
            elif method.startswith("notifications/"):
                if method == "notifications/initialized":
                    self.initialized = True
                return None
            else:
                return None if notification else _error(mid, -32601, "Method not found: %s" % method)
        except _RpcError as e:
            return None if notification else _error(mid, e.code, e.message)
        except Exception:                       # never let one call end the session
            traceback.print_exc(file=sys.stderr)
            return None if notification else _error(mid, -32603, "Internal error")
        return None if notification else {"jsonrpc": "2.0", "id": mid, "result": result}

    def _initialize(self, params):
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        s = self.Session()
        try:
            user, problem = self._user(s)
            who = ("%s%s" % (user.label, ", service administrator" if user.is_admin else "") if user
                   else "%s (%s)" % (self.login, problem))
        finally:
            s.close()
        mode = ("Changes are allowed, within this account's permissions."
                if self.allow_changes else "Read-only: no change tools are offered.")
        return {"protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "pwa-next", "title": self.cfg.get("SITE_NAME") or "pwa-next",
                               "version": __version__},
                "instructions": "%s Acting as %s. %s" % (INSTRUCTIONS, who, mode)}

    def _call(self, params):
        name, args = params.get("name"), params.get("arguments") or {}
        tool = next((t for t in self.tools if t["name"] == name), None)
        if tool is None:
            raise _RpcError(-32602, "Unknown tool: %s" % name)
        if not isinstance(args, dict):
            raise _RpcError(-32602, "arguments must be an object")
        args = dict(args)
        dry_run = bool(args.pop("dry_run", False)) if tool["changes"] else False
        s = self.Session()
        try:
            user, problem = self._user(s)
            if user is None:
                return _result({"error": problem}, error=True)
            ctx = Context(s, self.cfg, user, via=self.via, dry_run=dry_run)
            try:
                out = tool["fn"](ctx, **args)
            except TypeError as e:
                s.rollback()
                return _result({"error": "Bad arguments for %s: %s" % (name, e)}, error=True)
            except ToolError as e:
                s.rollback()
                return _result({"error": str(e)}, error=True)
            except ops.Invalid as e:
                s.rollback()
                return _result({"error": "Not saved: " + str(e)}, error=True)
            except ops.Denied as e:
                s.rollback()
                return _result({"error": str(e)}, error=True)
            if s.new or s.dirty or s.deleted:       # a tool that changed something must have finished
                s.rollback()
                raise RuntimeError("tool %s left changes uncommitted" % name)
            return _result(out)
        finally:
            s.close()


class _RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _result(data, error=False):
    return {"content": [{"type": "text", "text": json.dumps(data, indent=1, ensure_ascii=False, default=str)}],
            "structuredContent": data, "isError": error}


DRY_RUN = {"type": "boolean", "description": "Make the change, report what would be published, and undo it."}


def _describe(t):
    props = dict(t.get("params", {}))
    if t["changes"]:
        props["dry_run"] = DRY_RUN
    d = {"name": t["name"], "title": t["title"], "description": t["description"],
         "inputSchema": {"type": "object", "properties": props,
                         "required": t.get("required", []), "additionalProperties": False}}
    d["annotations"] = {"title": t["title"], "readOnlyHint": not t["changes"],
                        "destructiveHint": bool(t.get("destructive")), "idempotentHint": not t["changes"]
                        or bool(t.get("idempotent")), "openWorldHint": False}
    return d


class Context:
    """What a tool gets: the session, settings, the acting account and its permissions."""

    def __init__(self, session, cfg, user, via="MCP", dry_run=False):
        self.s, self.cfg, self.user, self.dry_run = session, cfg, user, dry_run
        self.access = authz.Access(session, user)
        self.actor = "%s (via %s)" % (user.label, via)
        self.op = ops.Op(session, user, self.access, self.actor)

    def need(self, action, scope_type, obj=None):
        self.op.need(action, scope_type, obj)

    def finish(self, out, publish_files=True):
        """Commit and publish, or, for a dry run, report what would be published and undo everything."""
        merge = self.cfg.get("MERGE_DUPLICATES") or ()
        if self.dry_run:
            self.s.flush()
            p = publish.plan(self.s, merge=merge)
            self.s.rollback()
            feeds = [x[len("auto/"):] for x in p["changed"] + p["added"] if x.startswith("auto/")]
            out.update({"dry_run": True, "note": "Nothing was changed: this was a dry run.", "would_publish": {
                "meshes_changed": [x[len("config/"):] for x in p["changed"] if x.startswith("config/")],
                "meshes_added": [x[len("config/"):] for x in p["added"] if x.startswith("config/")],
                "host_feeds_changed": len(feeds), "host_feeds_changed_first": sorted(feeds)[:25],
                "files_removed": p["removed"][:25],
                "would_not_publish": [{"file": f, "reason": why} for f, why in p["failed"]][:10],
                "withheld_tasks": [{"mesh": s, "task": t, "reason": why} for s, t, why in p["withheld"]][:10]}})
            return out
        self.s.commit()
        if publish_files:
            r = publish.publish_all(self.s, self.cfg["PUBLISH_DIR"], self.cfg["PUBLIC_URL"], merge=merge)
            out["published"] = {
                "files_written": r["written"],
                "not_published": [{"file": f, "reason": why} for f, why in r["failed"]][:10],
                "withheld_tasks": [{"mesh": s, "task": t, "reason": why} for s, t, why in r["withheld"]][:10]}
        return out


# --------------------------------------------------------------------------
# read tools
# --------------------------------------------------------------------------

def t_overview(ctx):
    s = ctx.s
    all_tasks = reports.tasks(s)
    withheld = []
    for mesh in s.query(m.Mesh).order_by(m.Mesh.slug):
        _, held = publish.mesh_status(s, mesh)
        withheld += [{"mesh": mesh.slug, "task": t.name, "reasons": errs} for t, errs in held]
    stale = reports.stale(all_tasks)
    last = s.query(m.Publication).order_by(m.Publication.published.desc()).first() \
        if hasattr(m, "Publication") else None
    return {"counts": {"meshes": s.query(m.Mesh).count(), "host_groups": s.query(m.HostGroup).count(),
                       "tests": s.query(m.Test).count(), "hosts": s.query(m.Host).count(),
                       "enabled_tasks": len(all_tasks)},
            "withheld_tasks": withheld,
            "hosts_gone_quiet_by_mesh": [{"mesh": x["mesh"].slug, "hosts": len(x["hosts"])} for x in stale],
            "esmond_archives_in_use": [a.name for a in s.query(m.Archive) if a.archiver == "esmond"
                                       and services.archive_usage(s, a).get("meshes")],
            "last_published": _iso(getattr(last, "published", None)),
            "acting_as": ctx.user.label, "service_administrator": ctx.user.is_admin}


def t_find_hosts(ctx, text, test_type=None, limit=25):
    limit = max(1, min(int(limit), MAX_LIST))
    return {"hosts": [_host_row(h) for h in services.suggest_hosts(ctx.s, text, test_type, limit=limit)]}


def t_host_info(ctx, host):
    h = _host(ctx.s, host)
    usage = services.host_usage(ctx.s, h)
    row = _host_row(h)
    row.update({"addresses": [a.get("address") for a in h.addresses or []],
                "in_groups": [g.name for g in usage["direct"]],
                "in_groups_by_rule_or_inclusion": [g.name for g in usage["effective"] if g not in usage["direct"]],
                "excluded_from": [g.name for g in usage["excluded_from"]],
                "tasks": [_task_row(t) for t in usage["tasks"]],
                "meshes": [x.slug for x in usage["meshes"]],
                "can_change": ctx.access.can("edit", "host", h)})
    return row


def t_list_meshes(ctx):
    summary = {x["mesh"].id: x for x in reports.mesh_summary(reports.tasks(ctx.s))}
    rows = []
    for mesh in ctx.s.query(m.Mesh).order_by(m.Mesh.slug):
        x = summary.get(mesh.id)
        rows.append({"mesh": mesh.slug, "name": mesh.name, "dashboard": mesh.dashboard_name, "tasks": len(mesh.tasks),
                     "enabled_tasks": sum(1 for t in mesh.tasks if t.enabled),
                     "hosts": x["hosts"] if x else 0, "measured_pairs": x["measurements"] if x else 0})
    return {"meshes": rows}


def t_mesh_info(ctx, mesh):
    mesh = _mesh(ctx.s, mesh)
    mem = services.Membership(ctx.s)
    problems, held = publish.mesh_status(ctx.s, mesh)
    return {"mesh": mesh.slug, "name": mesh.name, "dashboard": mesh.dashboard_name,
            "description": getattr(mesh, "description", None),
            "published_at": "%s/config/%s" % (ctx.cfg["PUBLIC_URL"].rstrip("/"), mesh.slug),
            "archives": [a.name for a in mesh.archives],
            "tasks": [_task_row(t, mem) for t in mesh.tasks],
            "withheld_tasks": [{"task": t.name, "reasons": e} for t, e in held],
            "problems": problems, "who_can_change": _holders(ctx.s, "mesh", mesh),
            "can_change": ctx.access.can("edit", "mesh", mesh)}


def t_list_groups(ctx, text=None):
    q = ctx.s.query(m.HostGroup).order_by(m.HostGroup.name)
    if text:
        q = q.filter(m.HostGroup.name.ilike("%" + text.replace("%", r"\%") + "%", escape="\\"))
    mem = services.Membership(ctx.s)
    rows = [{"group": g.name, "id": g.id, "hosts": len(mem.of(g)), "rule": bool(g.rule),
             "used_by_tasks": len(services.tasks_using_group(ctx.s, g))} for g in q.limit(MAX_LIST)]
    return {"groups": rows}


def t_group_info(ctx, group):
    g = _group(ctx.s, group)
    mem = services.Membership(ctx.s)
    direct = {h.id for h in g.members}
    return {"group": g.name, "id": g.id, "description": g.description, "intended_test": g.intended_test,
            "rule": g.rule, "includes": [c.name for c in g.includes],
            "hosts": [{"hostname": h.hostname, "how": "listed" if h.id in direct else "rule or included group"}
                      for h in mem.of(g)],
            "excluded": [h.hostname for h in g.excludes],
            "used_by_tasks": [_task_row(t) for t in services.tasks_using_group(ctx.s, g)],
            "who_can_change": _holders(ctx.s, "hostgroup", g),
            "can_change_hosts": ctx.access.can("members", "hostgroup", g)}


def t_list_tests(ctx, test_type=None):
    q = ctx.s.query(m.Test).order_by(m.Test.name)
    if test_type:
        q = q.filter(m.Test.type == test_type)
    return {"tests": [{"test": t.name, "id": t.id, "type": t.type, "repeat": t.repeat or "continuous",
                       "used_by_tasks": len(services.test_usage(ctx.s, t))} for t in q.limit(MAX_LIST)]}


def t_test_info(ctx, test):
    t = _test(ctx.s, test)
    errors = publish.Builder(ctx.s).spec_errors(t)
    return {"test": t.name, "id": t.id, "type": t.type, "description": t.description,
            "options": t.spec or {}, "tools": t.tools or [], "repeat": t.repeat or "continuous",
            "start_window": t.slip, "problems": errors,
            "used_by_tasks": [_task_row(x) for x in services.test_usage(ctx.s, t)],
            "can_change": ctx.access.can("edit", "test", t)}


def t_test_type_help(ctx, test_type):
    known = specforms.available("tests")
    if test_type not in known:
        raise ToolError("Unknown test type %r; known: %s" % (test_type, ", ".join(sorted(known))))
    return {"type": test_type, "title": testinfo.title(test_type), "measures": testinfo.measured(test_type),
            "guidance": testinfo.guidance(test_type), "addressing": testinfo.addressing(test_type),
            "tools": testinfo.tools(test_type),
            "options": [f["name"] for f in specforms.fields("tests", test_type)]
            if specforms.known("tests", test_type) else []}


REPORTS = ("gone_quiet", "follow_up_by_site", "duplicate_measurements", "busiest_hosts", "capability_gaps",
           "versions", "meshes")


def t_report(ctx, name, limit=25):
    limit = max(1, min(int(limit), MAX_LIST))
    all_tasks = reports.tasks(ctx.s)
    if name == "gone_quiet":
        return {"report": name, "rows": [{"mesh": x["mesh"].slug, "hosts": [
            {"hostname": h.hostname, "last_seen": _iso(h.last_seen)} for h in x["hosts"]][:limit]}
            for x in reports.stale(all_tasks)]}
    if name == "follow_up_by_site":
        from . import followup, sites
        reg = sites.registry(ctx.s)
        see = followup.can_see(ctx.user)    # the follow-up entries themselves: administrators only
        groups = reports.follow_up(all_tasks, reg, contacts=followup.contacts_by_site(ctx.s) if see else None)
        rows = [
            {"site": g["site"], "country": g["country"], "tier": g["tier"], "federation": g["federation"],
             "ngi": g["ngi"], "experiments": g["experiments"], "how_to_reach": g["reach"], "gocdb_page": g["gocdb"],
             "hosts": [{"hostname": x["host"].hostname, "last_release": x["release"], "silent_days": x["silent_days"],
                        "ask": x["action_text"], "meshes": x["meshes"], "cric_entry": x["cric"]} for x in g["hosts"]]}
            for g in groups[:limit]]
        if see:
            for row, g in zip(rows, groups):
                row["status"] = followup.STATUSES.get(g["status"], "not contacted yet")
                row["follow_up"] = [{"entry_id": c.id, "date": c.contacted.isoformat(), "status": c.status,
                                     "via": c.via, "reference": c.reference, "host": c.hostname, "note": c.note,
                                     "by": c.created_by} for c in g["contacts"][:5]]
        out = {"report": name, "registry_read": reg.get("fetched"), "sites": rows}
        if not see:
            out["note"] = "Follow-up entries (status, notes, references) are shown to service administrators only."
        return out
    if name == "duplicate_measurements":
        return {"report": name, "rows": [{"type": o["type"], "pairs": o["pairs"], "same_settings": o["same_settings"],
                                          "tasks": ["%s / %s" % (x.mesh.slug, x.task.name) for x, _ in o["tasks"]]}
                                         for o in reports.overlaps(all_tasks, limit=limit)]}
    if name == "busiest_hosts":
        rows = sorted(reports.host_load(all_tasks), key=lambda e: -e["throughput_share"])[:limit]
        return {"report": name, "rows": [{"hostname": e["host"].hostname, "meshes": e["meshes"],
                                          "partners": e["partners"], "throughput_runs_per_day": round(e["throughput_runs"]),
                                          "share_of_day_in_throughput_tests": round(e["throughput_share"], 3),
                                          "continuous_streams": e["streams"]} for e in rows]}
    if name == "capability_gaps":
        return {"report": name, "rows": [{"mesh": g["task"].mesh.slug, "task": g["task"].task.name,
                                          "test_type": g["task"].type,
                                          "hosts": [h.hostname for h in g["hosts"]][:limit]}
                                         for g in reports.capability_gaps(all_tasks)[:limit]]}
    if name == "versions":
        v = reports.versions(all_tasks)
        return {"report": name, "hosts": v["total"], "by_release": [{"release": r, "hosts": n} for r, n in v["rows"]],
                "older_than_5": [h.hostname for h in v["old"]][:limit]}
    if name == "meshes":
        return {"report": name, "rows": [{"mesh": x["mesh"].slug, "tasks": x["tasks"], "hosts": x["hosts"],
                                          "measured_pairs": x["measurements"], "runs_per_day": round(x["runs_per_day"]),
                                          "throughput_hours_per_day": round(x["throughput_hours"], 1)}
                                         for x in reports.mesh_summary(all_tasks)]}
    raise ToolError("Unknown report %r; choose one of: %s" % (name, ", ".join(REPORTS)))


def t_tested_between(ctx, host, other_host=None):
    a = _host(ctx.s, host)
    b = _host(ctx.s, other_host) if other_host else None
    rows = reports.between(reports.tasks(ctx.s), a, b)
    return {"host": a.hostname, "other_host": b.hostname if b else None,
            "tasks": [dict(_task_row(r["task"].task), direction=r["direction"]) for r in rows]}


SUMMARY_OVER = 20000      # bytes of JSON; a busy host's feed runs to 150 kB


def t_published_config(ctx, mesh=None, host=None, full=False):
    if bool(mesh) == bool(host):
        raise ToolError("Give either a mesh or a host.")
    b = publish.Builder(ctx.s, merge=ctx.cfg.get("MERGE_DUPLICATES") or ())
    if mesh:
        x = _mesh(ctx.s, mesh)
        good, _ = b.publishable([t for t in x.tasks if t.enabled])
        out, template = {"mesh": x.slug}, b.mesh_template(x, good)
    else:
        h = _host(ctx.s, host)
        good, _ = b.publishable(b.tasks_by_host().get(h.id, []))
        out, template = {"host": h.hostname}, b.host_template(h, good)
    size = len(json.dumps(template))
    if full or size <= SUMMARY_OVER:
        out["template"] = template
    else:
        out.update({"size_bytes": size, "tasks": sorted(template.get("tasks", {})),
                    "archives": sorted(template.get("archives", {})), "groups": len(template.get("groups", {})),
                    "note": "Summary only: the JSON is %d bytes. Call again with full set to true for all of it." % size})
    return out


def t_history(ctx, limit=20, text=None):
    limit = max(1, min(int(limit), MAX_LIST))
    q = ctx.s.query(m.AuditLog).order_by(m.AuditLog.id.desc())
    if text:
        like = "%" + text.replace("%", r"\%") + "%"
        q = q.filter(m.AuditLog.object_label.ilike(like, escape="\\") | m.AuditLog.actor.ilike(like, escape="\\"))
    # Details of changes to accounts (logins) and of follow-up with sites (notes, tickets): administrators only.
    return {"entries": [{"at": _iso(e.at), "who": e.actor, "action": e.action, "what": e.object_label,
                         "kind": e.object_type,
                         "detail": e.detail if e.object_type not in ("user", "site") or ctx.user.is_admin else None}
                        for e in q.limit(limit)]}


# --------------------------------------------------------------------------
# more read tools: archives, access, teams
# --------------------------------------------------------------------------

SECRET_RE = re.compile(r"pass|secret|token|key|cred|auth", re.I)


def _redact(value, path=""):
    """A copy with secret-looking settings hidden; returns (copy, the paths hidden)."""
    hidden = []
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            p = "%s.%s" % (path, k) if path else str(k)
            if SECRET_RE.search(str(k)) and v not in (None, "", {}, []):
                out[k], _ = "(hidden)", hidden.append(p)
            else:
                out[k], more = _redact(v, p)
                hidden += more
        return out, hidden
    if isinstance(value, list):
        out = []
        for i, v in enumerate(value):
            x, more = _redact(v, "%s[%d]" % (path, i))
            out.append(x)
            hidden += more
        return out, hidden
    return value, hidden


def _archive(session, name):
    return _find(session, m.Archive, name, fields=("name",), kind="archive")


def _team(session, name):
    return _find(session, m.Team, name, fields=("name",), kind="team")


def _person(session, key):
    """A person by e-mail address, login or name."""
    # Near-miss hints come from the first field: names, never e-mail addresses.
    return _find(session, m.User, key, fields=("name", "email", "subject"), kind="person")


KIND_SCOPE = {"group": "hostgroup", "test": "test", "archive": "archive", "mesh": "mesh", "host": "host"}
KIND_FIND = {"group": _group, "test": _test, "archive": _archive, "mesh": _mesh, "host": _host}


def _item(ctx, kind, name, allowed=("group", "test", "archive", "mesh")):
    if kind not in allowed:
        raise ToolError("kind must be one of: %s." % ", ".join(allowed))
    return KIND_FIND[kind](ctx.s, name)


def _ref(obj):
    """How a tool result names an item."""
    if isinstance(obj, m.Mesh):
        return {"mesh": obj.slug, "name": obj.name, "id": obj.id}
    if isinstance(obj, m.Host):
        return {"host": obj.hostname, "id": obj.id}
    kind = {m.HostGroup: "group", m.Test: "test", m.Archive: "archive"}[type(obj)]
    return {kind: obj.name, "id": obj.id}


def t_list_archives(ctx):
    rows = []
    for a in ctx.s.query(m.Archive).order_by(m.Archive.name):
        u = services.archive_usage(ctx.s, a)
        rows.append({"archive": a.name, "id": a.id, "archiver": a.archiver,
                     "used_by_meshes": [x.slug for x in u["meshes"]], "used_by_hosts": len(u["hosts"])})
    return {"archives": rows}


def t_archive_info(ctx, archive):
    a = _archive(ctx.s, archive)
    d = a.definition or {}
    data, hidden = _redact(d.get("data") or {})
    top, hidden_top = _redact({k: v for k, v in d.items() if k not in ("archiver", "data")})
    u = services.archive_usage(ctx.s, a)
    out = {"archive": a.name, "id": a.id, "description": a.description, "archiver": d.get("archiver"),
           "settings": data, "archive_options": top,
           "used_by_meshes": [x.slug for x in u["meshes"]], "used_by_hosts": [h.hostname for h in u["hosts"]],
           "who_can_change": _holders(ctx.s, "archive", a), "can_change": ctx.access.can("edit", "archive", a)}
    if hidden or hidden_top:
        out["hidden"] = hidden + hidden_top
        out["note"] = "Settings that look like credentials are hidden; update_archive can still replace them."
    return out


def _grant_row(session, g, users, teams):
    p = (teams if g.principal_type == "team" else users).get(g.principal_id)
    if p is None:
        return None
    row = {"grant_id": g.id, "who": p.name if isinstance(p, m.Team) else p.label,
           "kind": "team" if isinstance(p, m.Team) else "person", "role": g.role,
           "scope": KIND_OF_SCOPE[g.scope_type]}
    if g.scope_id:
        obj = session.get(m.SCOPE_MODELS[g.scope_type], g.scope_id)
        if obj is None:
            return None
        row["item"] = obj.label
    else:
        row["item"] = "every " + KIND_OF_SCOPE[g.scope_type]
    return row


KIND_OF_SCOPE = {v: k for k, v in KIND_SCOPE.items()}


def t_list_access(ctx, kind=None, item=None, person=None, team=None):
    s = ctx.s
    users = {u.id: u for u in s.query(m.User)}
    teams = {t.id: t for t in s.query(m.Team)}
    q = s.query(m.Grant)
    if item and not kind:
        raise ToolError("Say what kind of item (kind) as well.")
    if kind:
        if kind not in KIND_SCOPE:
            raise ToolError("kind must be one of: %s." % ", ".join(KIND_SCOPE))
        q = q.filter(m.Grant.scope_type == KIND_SCOPE[kind])
    if item:
        obj = _item(ctx, kind, item, tuple(KIND_SCOPE))
        q = q.filter((m.Grant.scope_id == obj.id) | (m.Grant.scope_id.is_(None)))
    if person:
        p = _person(s, person)
        q = q.filter(m.Grant.principal_type == "user", m.Grant.principal_id == p.id)
    if team:
        t = _team(s, team)
        q = q.filter(m.Grant.principal_type == "team", m.Grant.principal_id == t.id)
    rows = [r for r in (_grant_row(s, g, users, teams) for g in q.order_by(m.Grant.scope_type, m.Grant.id)) if r]
    return {"grants": rows[:MAX_LIST * 4], "roles": authz.ROLE_HELP,
            "note": "A grant for “every <kind>” applies to all items of that kind; service administrators "
                    "can change everything without a grant."}


def _account_row(s, user, held):
    d = authz.describe_account(s, user, held)
    d["created"], d["last_login"] = _iso(d["created"]), _iso(d["last_login"])
    return d


def t_account_matches(ctx, person=None):
    if not ctx.user.is_admin:
        raise ToolError("Only a service administrator can see which accounts may belong to one person.")
    s = ctx.s
    who = _person(s, person) if person else None
    held = authz.holdings(s)
    return {"matches": [{"keep": _account_row(s, x.keep, held), "move_from": _account_row(s, x.absorb, held),
                         "same": x.reason} for x in authz.link_candidates(s, who)][:MAX_LIST],
            "note": "Each pair shares an e-mail address or a name. keep is the account signed in with most "
                    "recently; merge_accounts(from_account=move_from.id, to_account=keep.id) moves everything to "
                    "it. Confirm with the service's administrators that it is one person: identity providers "
                    "assert e-mail addresses."}


def t_merge_accounts(ctx, from_account, to_account):
    s = ctx.s
    source, target = _person(s, from_account), _person(s, to_account)
    held = authz.holdings(s)
    before = {"from": _account_row(s, source, held), "to": _account_row(s, target, held)}
    moved = ops.merge_accounts(ctx.op, source, target)
    s.flush()
    return ctx.finish({"merged": before, "moved": moved, "account": target.id}, publish_files=False)


def t_list_teams(ctx):
    return {"teams": [{"team": t.name, "id": t.id, "description": t.description, "members": len(t.members),
                       "managers": [tm.user.label for tm in t.members if tm.is_manager]}
                      for t in ctx.s.query(m.Team).order_by(m.Team.name)]}


def t_team_info(ctx, team):
    t = _team(ctx.s, team)
    users = {u.id: u for u in ctx.s.query(m.User)}
    teams = {x.id: x for x in ctx.s.query(m.Team)}
    held = [r for r in (_grant_row(ctx.s, g, users, teams) for g in
                        ctx.s.query(m.Grant).filter_by(principal_type="team", principal_id=t.id)) if r]
    return {"team": t.name, "id": t.id, "description": t.description,
            "members": [{"who": tm.user.label, "manager": tm.is_manager}
                        for tm in sorted(t.members, key=lambda x: x.user.label.lower())],
            "access": held, "can_manage": ctx.access.can_manage_team(t)}


# --------------------------------------------------------------------------
# change tools (offered only with --allow-changes or a token that can change things)
# --------------------------------------------------------------------------

def _hosts_named(ctx, names):
    if not isinstance(names, list) or not names:
        raise ToolError("Give a list of host names.")
    found, unknown = [], []
    for n in dict.fromkeys(str(x).strip().lower() for x in names if str(x).strip()):
        h = ctx.s.query(m.Host).filter(m.Host.hostname.ilike(n)).one_or_none()
        (found if h else unknown).append(h or n)
    return found, unknown


def _archives_named(ctx, names):
    if names is None:
        return []
    if not isinstance(names, list):
        raise ToolError("archives is a list of archive names.")
    return [_archive(ctx.s, n) for n in names]


def _arg(value, convert=None):
    """UNSET stays UNSET; anything else is converted."""
    return value if value is ops.UNSET or convert is None else convert(value)


U = ops.UNSET


# -- hosts -----------------------------------------------------------------

def t_create_host(ctx, hostname, display_name=None):
    h = ops.create_host(ctx.op, hostname, display_name)
    return ctx.finish({"created": _ref(h), "note": "A new host is in no group yet: add it with add_hosts_to_group."})


def t_update_host(ctx, host, display_name=U, display_url=U, no_agent=U, archives=U):
    h = _host(ctx.s, host)
    changed = ops.update_host(ctx.op, h, display_name, display_url, no_agent,
                              _arg(archives, lambda v: _archives_named(ctx, v)))
    out = {"host": h.hostname, "changed": changed}
    return ctx.finish(out) if changed else out


def t_replace_host(ctx, old_host, new_host):
    old, new = _host(ctx.s, old_host), _host(ctx.s, new_host)
    detail = ops.replace_host(ctx.op, old, new)
    return ctx.finish({"replaced": old.hostname, **detail,
                       "note": "%s is still in the inventory; remove_host_everywhere deletes it." % old.hostname})


def t_remove_host_everywhere(ctx, host, confirm=False):
    h = _host(ctx.s, host)
    ctx.need("delete", "host", h)
    usage = services.host_usage(ctx.s, h)
    preview = {"host": h.hostname, "listed_in_groups": [g.name for g in usage["direct"]],
               "in_groups_by_rule": [g.name for g in usage["by_rule"]],
               "meshes": [x.slug for x in usage["meshes"]], "tasks": len(usage["tasks"])}
    if not confirm and not ctx.dry_run:
        preview["note"] = ("Nothing changed. Call again with confirm set to true to take the host out of "
                           "these groups and delete it (or dry_run to see what would be published).")
        return preview
    return ctx.finish({"removed": ops.remove_host(ctx.op, h)})


# -- host groups -----------------------------------------------------------

def t_create_group(ctx, name, description="", intended_test=None, rule=None, hosts=None):
    g = ops.create_group(ctx.op, name, description, intended_test, rule)
    out = {"created": _ref(g), "rule": g.rule}
    if hosts:
        found, unknown = _hosts_named(ctx, hosts)
        out.update({"added": ops.add_members(ctx.op, g, found), "not_in_inventory": unknown})
    ctx.s.flush()
    out["hosts"] = len(services.Membership(ctx.s).of(g))
    return ctx.finish(out)


def t_update_group(ctx, group, name=U, description=U, intended_test=U, rule=U):
    g = _group(ctx.s, group)
    fields = ("name", "description", "intended_test", "rule")
    old = {k: getattr(g, k) for k in fields}
    before, after, _ = ops.update_group(ctx.op, g, name, description, intended_test, rule)
    changed = sorted(k for k in fields if getattr(g, k) != old[k])
    out = {"group": g.name, "changed": changed, "hosts_before": before, "hosts_after": after}
    if not changed:
        ctx.s.rollback()                 # nothing to record
        return out
    return ctx.finish(out)


def t_add_hosts_to_group(ctx, group, hosts):
    g = _group(ctx.s, group)
    ctx.need("members", "hostgroup", g)
    found, unknown = _hosts_named(ctx, hosts)
    added = ops.add_members(ctx.op, g, found)
    out = {"group": g.name, "added": added, "already_members": [h.hostname for h in found if h.hostname not in added],
           "not_in_inventory": unknown}
    return ctx.finish(out) if added else out


def t_remove_hosts_from_group(ctx, group, hosts, exclude=False):
    g = _group(ctx.s, group)
    ctx.need("members", "hostgroup", g)
    found, unknown = _hosts_named(ctx, hosts)
    out = {"group": g.name, **ops.remove_members(ctx.op, g, found, exclude), "not_in_inventory": unknown}
    return ctx.finish(out) if out["removed"] or out["excluded"] else out


def t_unexclude_hosts(ctx, group, hosts):
    g = _group(ctx.s, group)
    found, unknown = _hosts_named(ctx, hosts)
    back = ops.unexclude_members(ctx.op, g, found)
    out = {"group": g.name, "no_longer_excluded": back,
           "were_not_excluded": [h.hostname for h in found if h.hostname not in back], "not_in_inventory": unknown}
    return ctx.finish(out) if back else out


def t_include_group(ctx, group, included_group):
    g, child = _group(ctx.s, group), _group(ctx.s, included_group)
    done = ops.include_group(ctx.op, g, child)
    out = {"group": g.name, "includes": child.name, "changed": done}
    return ctx.finish(out) if done else out


def t_uninclude_group(ctx, group, included_group):
    g, child = _group(ctx.s, group), _group(ctx.s, included_group)
    done = ops.uninclude_group(ctx.op, g, child)
    out = {"group": g.name, "no_longer_includes": child.name, "changed": done}
    return ctx.finish(out) if done else out


# -- tests -----------------------------------------------------------------

def _test_out(t):
    return {"test": t.name, "id": t.id, "type": t.type, "options": t.spec, "tools": t.tools or [],
            "repeat": t.repeat or "continuous", "start_window": t.slip}


def t_create_test(ctx, name, test_type, options=None, tools=None, repeat="PT6H", start_window=None, description=""):
    if options is not None and not isinstance(options, dict):
        raise ToolError("options must be an object of option names and values.")
    t = ops.create_test(ctx.op, name, test_type, options, tools, repeat, start_window, description)
    return ctx.finish({"created": _test_out(t)})


def t_update_test(ctx, test, name=U, description=U, options=U, replace_options=False, tools=U, repeat=U,
                  start_window=U):
    t = _test(ctx.s, test)
    if all(v is U for v in (name, description, options, tools, repeat, start_window)):
        raise ToolError("Nothing to change: give options, repeat, start_window, tools, name or description.")
    changed = ops.update_test(ctx.op, t, name, description, options, replace_options, tools, repeat, start_window)
    out = dict(_test_out(t), changed=sorted(changed), tasks_affected=len(services.test_usage(ctx.s, t)))
    return ctx.finish(out) if changed else out


# -- archives --------------------------------------------------------------

def t_create_archive(ctx, name, archiver, settings, archive_options=None, description=""):
    a = ops.create_archive(ctx.op, name, archiver, settings, archive_options, description)
    return ctx.finish({"created": _ref(a), "archiver": archiver,
                       "note": "Add it to a mesh (update_mesh archives) or a host (update_host) to use it."})


def t_update_archive(ctx, archive, name=U, description=U, settings=U, archive_options=U):
    a = _archive(ctx.s, archive)
    changed = ops.update_archive(ctx.op, a, name, description, settings, archive_options)
    out = {"archive": a.name, "changed": changed,
           "used_by_meshes": [x.slug for x in services.archive_usage(ctx.s, a)["meshes"]]}
    return ctx.finish(out) if changed else out


# -- meshes and tasks ------------------------------------------------------

def t_create_mesh(ctx, name, slug=None, description="", dashboard="", archives=None):
    x = ops.create_mesh(ctx.op, name, slug, description, dashboard, _archives_named(ctx, archives))
    return ctx.finish({"created": _ref(x), "published_at": "%s/config/%s" % (ctx.cfg["PUBLIC_URL"].rstrip("/"), x.slug),
                       "note": "Add tasks with add_task."})


def t_update_mesh(ctx, mesh, name=U, slug=U, description=U, dashboard=U, archives=U):
    x = _mesh(ctx.s, mesh)
    changed = ops.update_mesh(ctx.op, x, name, slug, description, dashboard,
                              _arg(archives, lambda v: _archives_named(ctx, v)))
    out = {"mesh": x.slug, "changed": changed}
    if "address" in changed:
        out["note"] = ("The mesh is now published at a new address; hosts that read the old one "
                       "(config/%s) stop getting it." % changed["address"][0])
    return ctx.finish(out) if changed else out


def _task(ctx, mesh, task):
    x = _mesh(ctx.s, mesh)
    try:
        return x, ops.find_task(x, task)
    except ops.Invalid as e:
        raise ToolError(str(e))


def t_add_task(ctx, mesh, name, test, group, second_group=None, enabled=True):
    x = _mesh(ctx.s, mesh)
    t = ops.save_task(ctx.op, x, None, name, _test(ctx.s, test), _group(ctx.s, group),
                      _group(ctx.s, second_group) if second_group else None, None, enabled)
    ctx.s.flush()
    return ctx.finish({"mesh": x.slug, "added": _task_row(t, services.Membership(ctx.s))})


def t_update_task(ctx, mesh, task, name=U, test=U, group=U, second_group=U, enabled=U):
    x, t = _task(ctx, mesh, task)
    b = t.group_b if second_group is U else (_group(ctx.s, second_group) if second_group else None)
    t = ops.save_task(ctx.op, x, t, t.name if name is U else name, t.test if test is U else _test(ctx.s, test),
                      t.group_a if group is U else _group(ctx.s, group), b, "disjoint" if b else "mesh",
                      t.enabled if enabled is U else enabled)
    ctx.s.flush()
    return ctx.finish({"mesh": x.slug, "task": _task_row(t, services.Membership(ctx.s))})


def t_set_task_enabled(ctx, mesh, task, enabled):
    x, t = _task(ctx, mesh, task)
    changed = ops.set_task_enabled(ctx.op, x, t, enabled)
    out = {"mesh": x.slug, "task": t.name, "enabled": t.enabled, "changed": changed}
    return ctx.finish(out) if changed else out


def t_delete_task(ctx, mesh, task):
    x, t = _task(ctx, mesh, task)
    return ctx.finish({"mesh": x.slug, "deleted_task": ops.delete_task(ctx.op, x, t)})


def t_move_task(ctx, mesh, task, position):
    x, t = _task(ctx, mesh, task)
    pos = ops.move_task(ctx.op, x, t, int(position) - 1)
    ctx.s.flush()
    return ctx.finish({"mesh": x.slug, "task": t.name, "position": pos + 1,
                       "order": [y.name for y in sorted(x.tasks, key=lambda y: y.position)]})


# -- any item --------------------------------------------------------------

def t_clone_item(ctx, kind, item, name=None):
    src = _item(ctx, kind, item)
    new = ops.clone_item(ctx.op, src, name)
    out = {"cloned": _ref(src), "copy": _ref(new)}
    if isinstance(new, m.Mesh):
        out["note"] = "The copy's tasks are all disabled, so it publishes nothing until you enable them."
    return ctx.finish(out)


def t_delete_item(ctx, kind, item):
    obj = _item(ctx, kind, item)
    ref = _ref(obj)
    ops.delete_item(ctx.op, obj)
    return ctx.finish({"deleted": ref})


def t_replace_everywhere(ctx, kind, old, new):
    if kind == "mesh":
        raise ToolError("kind must be group, test or archive.")
    a, b = _item(ctx, kind, old), _item(ctx, kind, new)
    n = ops.replace_everywhere(ctx.op, a, b)
    return ctx.finish({"replaced": a.name, "with": b.name, "places": n})


def t_republish(ctx):
    if not ctx.access.can_change_something():
        raise ToolError("Only people who can change part of the configuration can publish it again.")
    return ctx.finish({"republished": True})


# -- follow-up -------------------------------------------------------------

def t_record_site_contact(ctx, site, status, via=None, reference=None, note=None, host=None, date=None):
    from . import followup
    groups = reports.follow_up(reports.tasks(ctx.s), None)
    group = next((g for g in groups if g["site"].lower() == str(site).strip().lower()), None)
    if group is None and not ctx.user.is_admin:
        raise ToolError("%r is not on the follow-up list (sites: %s)." % (site, ", ".join(g["site"] for g in groups[:15])))
    site_name = group["site"] if group else str(site).strip()
    meshes = {x.slug: x for x in ctx.s.query(m.Mesh)}
    if not followup.can_record(ctx.user, ctx.access, [meshes[sl] for x in (group or {}).get("hosts", [])
                                                       for sl in x["meshes"] if sl in meshes]):
        raise ToolError("%s may not record follow-up for %s: only service administrators record follow-up "
                        "with sites." % (ctx.user.label, site_name))
    try:
        entry = followup.record(ctx.s, ctx.actor, site_name, status, date, via, reference, note, host)
    except ValueError as e:
        raise ToolError(str(e))
    ctx.s.flush()
    return ctx.finish({"site": entry.site, "recorded": {
        "entry_id": entry.id, "date": entry.contacted.isoformat(), "status": entry.status, "via": entry.via,
        "reference": entry.reference, "host": entry.hostname}}, publish_files=False)


def t_delete_site_contact(ctx, entry_id):
    entry = ctx.s.get(m.SiteContact, int(entry_id))
    if entry is None:
        raise ToolError("No follow-up entry %s (the follow_up_by_site report gives each entry_id)." % entry_id)
    return ctx.finish({"deleted_entry": int(entry_id), "site": ops.delete_site_contact(ctx.op, entry)},
                      publish_files=False)


# -- access and teams ------------------------------------------------------

def _principal(ctx, person, team):
    if bool(person) == bool(team):
        raise ToolError("Give either a person (e-mail address, login or name) or a team.")
    return _person(ctx.s, person) if person else _team(ctx.s, team)


def _scope(ctx, kind, item):
    if kind not in KIND_SCOPE:
        raise ToolError("kind must be one of: %s." % ", ".join(KIND_SCOPE))
    return KIND_SCOPE[kind], (_item(ctx, kind, item, tuple(KIND_SCOPE)) if item else None)


def t_grant_access(ctx, kind, role, person=None, team=None, item=None):
    scope_type, obj = _scope(ctx, kind, item)
    who = _principal(ctx, person, team)
    g = ops.grant_access(ctx.op, who, role, scope_type, obj)
    ctx.s.flush()
    return ctx.finish({"grant_id": g.id, "who": getattr(who, "label", None) or who.name, "role": role,
                       "item": obj.label if obj is not None else "every " + kind}, publish_files=False)


def t_revoke_access(ctx, grant_id=None, kind=None, role=None, person=None, team=None, item=None):
    if grant_id is not None:
        g = ctx.s.get(m.Grant, int(grant_id))
        if g is None:
            raise ToolError("No grant %s (list_access gives each grant_id)." % grant_id)
    else:
        if not kind or not role:
            raise ToolError("Give grant_id, or kind, role and a person or team (and item, unless it is for every item).")
        scope_type, obj = _scope(ctx, kind, item)
        who = _principal(ctx, person, team)
        g = ctx.s.query(m.Grant).filter_by(principal_type="team" if isinstance(who, m.Team) else "user",
                                           principal_id=who.id, role=role, scope_type=scope_type,
                                           scope_id=obj.id if obj is not None else None).one_or_none()
        if g is None:
            raise ToolError("There is no such grant; list_access shows the ones there are.")
    users, teams = {u.id: u for u in ctx.s.query(m.User)}, {t.id: t for t in ctx.s.query(m.Team)}
    row = _grant_row(ctx.s, g, users, teams)
    ops.revoke_access(ctx.op, g)
    return ctx.finish({"revoked": row}, publish_files=False)


def t_create_team(ctx, name, description="", members=None, managers=None):
    t = ops.create_team(ctx.op, name, description)
    for who in list(members or []) + list(managers or []):
        ops.add_team_member(ctx.op, t, _person(ctx.s, who))
    for who in managers or []:
        ops.set_team_manager(ctx.op, t, _person(ctx.s, who), True)
    ctx.s.flush()
    return ctx.finish({"created": {"team": t.name, "id": t.id},
                       "members": [{"who": tm.user.label, "manager": tm.is_manager} for tm in t.members]},
                      publish_files=False)


def t_change_team(ctx, team, add=None, remove=None, make_managers=None, remove_managers=None):
    t = _team(ctx.s, team)
    out = {"team": t.name, "added": [], "removed": [], "managers_now": [], "no_longer_managers": []}
    for who in add or []:
        p = _person(ctx.s, who)
        if ops.add_team_member(ctx.op, t, p):
            out["added"].append(p.label)
    for who in make_managers or []:
        p = _person(ctx.s, who)
        if ops.add_team_member(ctx.op, t, p):
            out["added"].append(p.label)
        if ops.set_team_manager(ctx.op, t, p, True):
            out["managers_now"].append(p.label)
    for who in remove_managers or []:
        p = _person(ctx.s, who)
        if ops.set_team_manager(ctx.op, t, p, False):
            out["no_longer_managers"].append(p.label)
    for who in remove or []:
        p = _person(ctx.s, who)
        if ops.remove_team_member(ctx.op, t, p):
            out["removed"].append(p.label)
    if not any(out[k] for k in ("added", "removed", "managers_now", "no_longer_managers")):
        ops._need_team_manager(ctx.op, t)
        return dict(out, changed=False)
    ctx.s.flush()
    out["members"] = [{"who": tm.user.label, "manager": tm.is_manager} for tm in t.members]
    return ctx.finish(out, publish_files=False)


def t_delete_team(ctx, team):
    t = _team(ctx.s, team)
    return ctx.finish({"deleted_team": ops.delete_team(ctx.op, t)}, publish_files=False)


# --------------------------------------------------------------------------
# the tool table
# --------------------------------------------------------------------------

S = {"type": "string"}
SN = {"type": ["string", "null"]}
HOSTS = {"type": "array", "items": S, "minItems": 1}
NAMES = {"type": "array", "items": S}
KIND = {"type": "string", "enum": ["group", "test", "archive", "mesh"]}
ACCESS_KIND = {"type": "string", "enum": list(KIND_SCOPE)}
ROLE = {"type": "string", "enum": list(authz.ROLES)}
RULE = {"type": ["object", "null"], "description": "{\"match\": \"all\" or \"any\", \"conditions\": [{\"field\": "
        "\"site\"|\"hostname\"|\"community\"|\"capability\"|..., \"op\": \"is\"|\"contains\"|..., \"value\": ...}]}; "
        "null removes the rule."}
INT = {"type": "integer"}


def _t(name, title, fn, description, params=None, required=(), changes=True, **flags):
    return dict({"name": name, "title": title, "changes": changes, "fn": fn, "description": description,
                 "params": params or {}, "required": list(required)}, **flags)


def _r(name, title, fn, description, params=None, required=()):
    return _t(name, title, fn, description, params, required, changes=False)


TOOLS = [
    # -- reading
    _r("overview", "Overview", t_overview,
       "Counts, tasks withheld from publication and why, hosts that have stopped registering "
       "(per mesh), and esmond archives still in use. Start here."),
    _r("find_hosts", "Find hosts", t_find_hosts,
       "Hosts whose name, site or display name contains every word of the text. "
       "With test_type, hosts that offer that test type come first.",
       {"text": S, "test_type": S, "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST}}, ["text"]),
    _r("host_info", "Host details", t_host_info,
       "One host: what the Lookup Service says about it (site, communities, test types it "
       "offers, version, last seen), its groups, and every mesh task it takes part in.", {"host": S}, ["host"]),
    _r("list_meshes", "List meshes", t_list_meshes,
       "Every mesh with its task count and how many hosts and host pairs it measures."),
    _r("mesh_info", "Mesh details", t_mesh_info,
       "One mesh (by short name or name): its tasks, archives, withheld tasks with reasons, "
       "and who can change it.", {"mesh": S}, ["mesh"]),
    _r("list_groups", "List host groups", t_list_groups,
       "Host groups, optionally only those whose name contains text, with sizes and use.", {"text": S}),
    _r("group_info", "Host group details", t_group_info,
       "One host group: its rule, included groups, every effective host and how it got there, "
       "exclusions, the tasks that use it, and who can change it.", {"group": S}, ["group"]),
    _r("list_tests", "List tests", t_list_tests,
       "Tests, optionally of one test type (throughput, latencybg, trace, rtt, ...).", {"test_type": S}),
    _r("test_info", "Test details", t_test_info,
       "One test: its options, tools, repeat interval, any problems that would make "
       "pScheduler reject it, and the tasks that use it.", {"test": S}, ["test"]),
    _r("test_type_help", "What a test type does", t_test_type_help,
       "What a pScheduler test type measures, when to use it, which tools run it, and its options.",
       {"test_type": S}, ["test_type"]),
    _r("list_archives", "List archives", t_list_archives,
       "Archives (where hosts send their results) with their archiver and the meshes and hosts that use them."),
    _r("archive_info", "Archive details", t_archive_info,
       "One archive: its archiver, settings (credentials hidden), the meshes and hosts that use it, and who "
       "can change it.", {"archive": S}, ["archive"]),
    _r("report", "Reports", t_report,
       "One of the Reports page's analyses: gone_quiet (hosts that stopped registering, by mesh), "
       "follow_up_by_site (the same hosts by the site that runs them, with what to ask and how to "
       "reach the site), "
       "duplicate_measurements (host pairs measured by several tasks), busiest_hosts, "
       "capability_gaps (hosts in tasks they may not support), versions, meshes (load per mesh).",
       {"name": {"type": "string", "enum": list(REPORTS)},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST}}, ["name"]),
    _r("tested_between", "What is tested between hosts", t_tested_between,
       "The tasks that measure between two hosts, or every task one host takes part in.",
       {"host": S, "other_host": S}, ["host"]),
    _r("published_config", "Published pSConfig", t_published_config,
       "The pSConfig JSON published for a mesh, or the per-host feed a perfSONAR host reads. "
       "Large ones come back as a summary unless full is true.",
       {"mesh": S, "host": S, "full": {"type": "boolean"}}),
    _r("history", "History", t_history,
       "Recent changes, newest first: who did what to which item. text filters by item or person.",
       {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST}, "text": S}),
    _r("account_matches", "Accounts that may be one person's", t_account_matches,
       "Service administrators: pairs of accounts that share an e-mail address or a name, where one holds "
       "access (typically imported from the previous PWA, or tied to a sign-in method no longer offered) and "
       "the other is the account the person signs in with now. Optionally only those of one person.",
       {"person": S}),
    _r("list_access", "Who has access", t_list_access,
       "Permission grants, filtered by kind (host, group, test, archive, mesh), item, person or team. "
       "Roles: owner (change, delete, manage access), editor (change), contributor (add and remove hosts "
       "of a group), creator (create new ones).",
       {"kind": ACCESS_KIND, "item": S, "person": S, "team": S}),
    _r("list_teams", "List teams", t_list_teams, "Teams, with their size and managers."),
    _r("team_info", "Team details", t_team_info, "One team: its members and managers and the access it holds.",
       {"team": S}, ["team"]),

    # -- hosts
    _t("create_host", "Add a host", t_create_host,
       "Add a host to the inventory by its full host name (for hosts the Lookup Service does not list).",
       {"hostname": S, "display_name": S}, ["hostname"]),
    _t("update_host", "Change a host", t_update_host,
       "Change a host's display name, display URL, no_agent (the host does not run the pSConfig agent, so it "
       "gets no feed of its own) or its own archives (a list of archive names; replaces the list). "
       "Leave out what should stay; null clears a display name or URL.",
       {"host": S, "display_name": SN, "display_url": SN, "no_agent": {"type": "boolean"}, "archives": NAMES},
       ["host"], idempotent=True),
    _t("replace_host", "Replace a host in its groups", t_replace_host,
       "Put new_host wherever old_host is listed or excluded by name (for a host that was renamed or "
       "replaced). Groups that pick hosts by rule are not changed.",
       {"old_host": S, "new_host": S}, ["old_host", "new_host"]),
    _t("remove_host_everywhere", "Remove a host from everything", t_remove_host_everywhere,
       "Take a host out of every group and delete it. Without confirm it only lists what would "
       "change; call again with confirm true to do it.",
       {"host": S, "confirm": {"type": "boolean"}}, ["host"], destructive=True),

    # -- host groups
    _t("create_group", "Create a host group", t_create_group,
       "Create a host group, optionally with a rule that picks hosts automatically and a list of hosts.",
       {"name": S, "description": S, "intended_test": S, "rule": RULE, "hosts": NAMES}, ["name"]),
    _t("update_group", "Change a host group", t_update_group,
       "Rename a host group or change its description, intended test type or rule (null removes the rule). "
       "Reports how many hosts it had before and after.",
       {"group": S, "name": S, "description": S, "intended_test": SN, "rule": RULE}, ["group"], idempotent=True),
    _t("add_hosts_to_group", "Add hosts to a group", t_add_hosts_to_group,
       "Add hosts (full host names) to a host group; every mesh that uses the group includes them "
       "from the next publication. Hosts must already be in the inventory.",
       {"group": S, "hosts": HOSTS}, ["group", "hosts"], idempotent=True),
    _t("remove_hosts_from_group", "Remove hosts from a group", t_remove_hosts_from_group,
       "Take hosts out of a host group. A host that comes from the group's rule or an included "
       "group can only be excluded: set exclude to true for that.",
       {"group": S, "hosts": HOSTS, "exclude": {"type": "boolean"}}, ["group", "hosts"], idempotent=True),
    _t("unexclude_hosts", "Stop excluding hosts", t_unexclude_hosts,
       "Take hosts off a group's exclusion list, so its rule or included groups bring them back.",
       {"group": S, "hosts": HOSTS}, ["group", "hosts"], idempotent=True),
    _t("include_group", "Include a group in another", t_include_group,
       "Make every host of included_group a member of group as well.",
       {"group": S, "included_group": S}, ["group", "included_group"], idempotent=True),
    _t("uninclude_group", "Stop including a group", t_uninclude_group,
       "Stop including included_group's hosts in group.",
       {"group": S, "included_group": S}, ["group", "included_group"], idempotent=True),

    # -- tests
    _t("create_test", "Create a test", t_create_test,
       "Create a test: a pScheduler test type (test_type_help explains each), its options (source and "
       "destination come from the task's groups), tools in order of preference, and how often it repeats "
       "(6h, PT30M or \"continuous\"; start_window defaults to half of it). Checked against pScheduler's schema.",
       {"name": S, "test_type": S, "options": {"type": "object"}, "tools": NAMES, "repeat": S,
        "start_window": S, "description": S}, ["name", "test_type"]),
    _t("update_test", "Change a test", t_update_test,
       "Change a test's options (an object of option names and values; null removes an option; with "
       "replace_options the object replaces all of them), tools, how often it repeats (6h, PT30M, or "
       "\"continuous\"), start window, name or description. Checked against pScheduler's schema before "
       "saving; every task using the test changes.",
       {"test": S, "name": S, "description": S, "options": {"type": "object"}, "replace_options": {"type": "boolean"},
        "tools": NAMES, "repeat": S, "start_window": SN}, ["test"], idempotent=True),

    # -- archives
    _t("create_archive", "Create an archive", t_create_archive,
       "Create an archive: archiver (http, esmond, rabbitmq, syslog, ...), its settings (the archiver's data "
       "object, checked against its schema) and archive_options (ttl, transform, ...).",
       {"name": S, "archiver": S, "settings": {"type": "object"}, "archive_options": {"type": "object"},
        "description": S}, ["name", "archiver", "settings"]),
    _t("update_archive", "Change an archive", t_update_archive,
       "Change an archive's name, description, settings or archive_options. Settings are merged into the "
       "current ones (null removes one). History records only which settings changed, never their values.",
       {"archive": S, "name": S, "description": S, "settings": {"type": "object"},
        "archive_options": {"type": "object"}}, ["archive"], idempotent=True),

    # -- meshes and tasks
    _t("create_mesh", "Create a mesh", t_create_mesh,
       "Create a mesh: a published pSConfig file. slug is the short name in its address (made from the name "
       "if left out); dashboard is the name MaDDash shows; archives is a list of archive names.",
       {"name": S, "slug": S, "description": S, "dashboard": S, "archives": NAMES}, ["name"]),
    _t("update_mesh", "Change a mesh", t_update_mesh,
       "Change a mesh's name, slug (its address: hosts reading the old one stop getting it), description, "
       "dashboard name or archives (a list of archive names; replaces the list).",
       {"mesh": S, "name": S, "slug": S, "description": S, "dashboard": S, "archives": NAMES}, ["mesh"],
       idempotent=True),
    _t("add_task", "Add a task to a mesh", t_add_task,
       "Add a task: run test between every pair of hosts in group, or, with second_group, between each host of "
       "group and each host of second_group.",
       {"mesh": S, "name": S, "test": S, "group": S, "second_group": S, "enabled": {"type": "boolean"}},
       ["mesh", "name", "test", "group"]),
    _t("update_task", "Change a task", t_update_task,
       "Change a task's name, test, groups or whether it is enabled. second_group null or \"\" makes it a "
       "one-group task.",
       {"mesh": S, "task": S, "name": S, "test": S, "group": S, "second_group": SN, "enabled": {"type": "boolean"}},
       ["mesh", "task"], idempotent=True),
    _t("set_task_enabled", "Enable or disable a task", t_set_task_enabled,
       "Enable or disable one task of a mesh. A disabled task stays in the mesh but is not published.",
       {"mesh": S, "task": S, "enabled": {"type": "boolean"}}, ["mesh", "task", "enabled"], idempotent=True),
    _t("delete_task", "Delete a task", t_delete_task, "Delete one task from a mesh.",
       {"mesh": S, "task": S}, ["mesh", "task"], destructive=True),
    _t("move_task", "Reorder a task", t_move_task, "Move a task to a position in its mesh (1 = first).",
       {"mesh": S, "task": S, "position": {"type": "integer", "minimum": 1}}, ["mesh", "task", "position"],
       idempotent=True),

    # -- any item
    _t("clone_item", "Copy a group, test, archive or mesh", t_clone_item,
       "Copy a group, test, archive or mesh under a new name (default: “<name> (copy)”). A copied mesh's "
       "tasks start disabled.", {"kind": KIND, "item": S, "name": S}, ["kind", "item"]),
    _t("delete_item", "Delete a group, test, archive or mesh", t_delete_item,
       "Delete a group, test, archive or mesh. Refused, with the reasons, while anything still uses it.",
       {"kind": KIND, "item": S}, ["kind", "item"], destructive=True),
    _t("replace_everywhere", "Replace a group, test or archive everywhere", t_replace_everywhere,
       "Point every task (for a group or test) or every mesh and host (for an archive) that uses old at new.",
       {"kind": {"type": "string", "enum": ["group", "test", "archive"]}, "old": S, "new": S},
       ["kind", "old", "new"]),
    _t("republish", "Publish now", t_republish,
       "Write every published file again from the current configuration (normally done after each change).",
       idempotent=True),

    # -- follow-up with sites
    _t("record_site_contact", "Record follow-up with a site", t_record_site_contact,
       "Record a step in following up with a site about its silent hosts (the follow_up_by_site "
       "report): status asked, replied, working, fixed, retired or no-reply; how (ticket, e-mail, "
       "meeting, chat, other); a ticket number or URL; a note; optionally one host; the date "
       "(YYYY-MM-DD, default today). Service administrators only.",
       {"site": S, "status": {"type": "string", "enum": ["asked", "replied", "working", "fixed", "retired",
                                                         "no-reply"]},
        "via": {"type": "string", "enum": ["ticket", "e-mail", "meeting", "chat", "other"]},
        "reference": S, "note": S, "host": S, "date": S}, ["site", "status"]),
    _t("delete_site_contact", "Delete a follow-up entry", t_delete_site_contact,
       "Delete one follow-up entry (its entry_id is in the follow_up_by_site report). Service administrators "
       "only.", {"entry_id": INT}, ["entry_id"], destructive=True),

    # -- access
    _t("grant_access", "Give access", t_grant_access,
       "Give a person (e-mail address, login or name) or a team a role on one item (kind and item) or, for "
       "service administrators, on every item of a kind (leave item out). Needs owner of the item.",
       {"kind": ACCESS_KIND, "item": S, "role": ROLE, "person": S, "team": S}, ["kind", "role"], idempotent=True),
    _t("revoke_access", "Remove access", t_revoke_access,
       "Remove a grant, by grant_id (from list_access) or by kind, item, role and person or team.",
       {"grant_id": INT, "kind": ACCESS_KIND, "item": S, "role": ROLE, "person": S, "team": S},
       destructive=True),
    _t("merge_accounts", "Make two accounts one", t_merge_accounts,
       "When one person has two accounts (one from the previous PWA or an old sign-in method, and the one they "
       "sign in with now): move everything from_account has (access, administrator role, teams, logins, tokens) "
       "to to_account and delete from_account. Give accounts by id (#number), e-mail address or login; names "
       "may be shared. Service administrators only. account_matches proposes pairs.",
       {"from_account": S, "to_account": S}, ["from_account", "to_account"], destructive=True),
    _t("create_team", "Create a team", t_create_team,
       "Create a team (service administrators only), optionally with members and managers (people by e-mail "
       "address, login or name).", {"name": S, "description": S, "members": NAMES, "managers": NAMES}, ["name"]),
    _t("change_team", "Change a team's members", t_change_team,
       "Add or remove members of a team, or make them managers (who may change its members) or not. "
       "Needs a manager of the team or a service administrator.",
       {"team": S, "add": NAMES, "remove": NAMES, "make_managers": NAMES, "remove_managers": NAMES}, ["team"],
       idempotent=True),
    _t("delete_team", "Delete a team", t_delete_team,
       "Delete a team and the access it held (service administrators only).", {"team": S}, ["team"],
       destructive=True),
]


# --------------------------------------------------------------------------
# stdio transport
# --------------------------------------------------------------------------

def serve(server, stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = _error(None, -32700, "Parse error")
        else:
            reply = _error(None, -32600, "Batches are not supported") if isinstance(msg, list) else server.handle(msg)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False, default=str) + "\n")
            stdout.flush()


def main(cfg, login, allow_changes=False):
    engine = db.make_engine(cfg["DATABASE_URL"])
    server = Server(db.make_session_factory(engine), cfg, login, allow_changes)
    print("pwa-next MCP server %s, acting as %s%s" % (
        __version__, login, ", changes allowed" if allow_changes else ", read-only"), file=sys.stderr)
    serve(server)
    return 0
