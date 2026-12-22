"""Pages.  Each handler checks permission, changes the database through
pwa.services, records an audit entry and republishes."""
import collections
import datetime
import json
import os
import re

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, send_from_directory, session as cookie, url_for)
from sqlalchemy import func, or_

from .. import authz, branding, ops, reports, services, specforms, testinfo, tokens
from .. import models as m
from .. import publish as publisher
from . import publish_now

ui = Blueprint("ui", __name__)
pub = Blueprint("pub", __name__, url_prefix="/pub")
dev = Blueprint("dev", __name__, url_prefix="/dev")
blueprints = [ui, pub, dev]

STALE_DAYS = 14
COMMON_INTERVALS = ["PT5M", "PT10M", "PT30M", "PT1H", "PT2H", "PT4H", "PT6H", "PT12H", "P1D"]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def op():
    """The signed-in person, for pwa.ops (which checks permission and records History)."""
    return ops.Op(g.db, g.user, g.access)


def need(action, scope_type, obj=None):
    if not g.access.can(action, scope_type, obj):
        abort(403, "You do not have permission to do that. Ask an owner of this "
                   "item, or a service administrator, for access.")


def find(model, ident):
    obj = g.db.get(model, ident)
    if obj is None:
        abort(404)
    return obj


def done(message, action=None, obj=None, detail=None, republish=True, object_type=None, label=None):
    """Record, commit, republish, tell the user."""
    if action:
        services.audit(g.db, g.user, action, obj, detail, object_type=object_type, label=label)
    g.db.commit()
    if republish:
        result = publish_now(current_app, g.db)
        for path, reason in result["failed"][:3]:
            flash("Not published: %s — %s" % (path, reason), "error")
        for slug, task, reason in result["withheld"][:3]:
            flash("Task “%s” in %s is withheld from publication: %s" % (task, slug, reason), "warn")
    flash(message, "ok")


def back(default):
    """Return to the page the form was on, but never to another site."""
    ref = request.referrer or ""
    return redirect(ref if ref.startswith(request.host_url) else url_for(default))


def is_htmx():
    return request.headers.get("HX-Request") == "true"


def unique_name(model, name, ignore_id=None):
    return op().unique(model, name, ignore_id)


def stale_cutoff():
    return datetime.datetime.utcnow() - datetime.timedelta(days=STALE_DAYS)


def access_context(scope_type, obj):
    return {"grants": authz.grants_on(g.db, scope_type, obj),
            "can_grant": g.access.can("grant", scope_type, obj),
            "grant_roles": authz.roles_for(scope_type, False), "role_help": authz.ROLE_HELP,
            "scope_type": scope_type}


# --------------------------------------------------------------------------
# dashboard, audit
# --------------------------------------------------------------------------

@ui.route("/")
def dashboard():
    db = g.db
    counts = {name: db.query(model).count() for name, model in
              (("hosts", m.Host), ("groups", m.HostGroup), ("tests", m.Test),
               ("archives", m.Archive), ("meshes", m.Mesh))}
    member_ids = {row[0] for row in db.query(m.group_members.c.host_id).distinct()}
    counts["hosts_in_use"] = len(member_ids)
    # Quiet hosts that matter: those in enabled tasks, as on Reports and Follow-up (including hosts
    # never seen at all).  Group members no enabled task uses are only counted, not listed.
    silent, _ = reports.silent_hosts(reports.tasks(db))
    stale = sorted(silent.values(), key=lambda h: (h.last_seen is not None, h.last_seen or datetime.datetime.min,
                                                   h.hostname))
    quiet_members = (db.query(m.Host.id).filter(m.Host.source == "lookup", m.Host.last_seen < stale_cutoff(),
                                                m.Host.id.in_(member_ids)).count() if member_ids else 0)
    quiet_unused = max(0, quiet_members - sum(1 for h in stale if h.last_seen is not None))
    problems = db.query(m.Publication).filter(or_(m.Publication.ok.is_(False),
                                                  m.Publication.message != "")).all()
    mesh_problems = []
    for p in problems:
        if p.path.startswith("config/"):
            mesh = db.query(m.Mesh).filter_by(slug=p.path[len("config/"):]).one_or_none()
            withheld = publisher.mesh_status(db, mesh)[1] if mesh else []
            mesh_problems.append((p, mesh, withheld))
    esmond = [a for a in db.query(m.Archive) if a.archiver == "esmond"]
    esmond_use = [(a, services.archive_usage(db, a)) for a in esmond]
    used_tests = {row[0] for row in db.query(m.MeshTask.test_id).distinct()}
    used_groups = {row[0] for row in db.query(m.MeshTask.group_a_id).distinct()} | \
                  {row[0] for row in db.query(m.MeshTask.group_b_id).distinct()} | \
                  {row[0] for row in db.query(m.group_includes.c.child_id).distinct()}
    unused = {"tests": counts["tests"] - len(used_tests),
              "groups": db.query(m.HostGroup).filter(~m.HostGroup.id.in_(used_groups or {0})).count()}
    placeholders = db.query(m.User).filter(m.User.subject.like("pwa:%")).count()
    links = authz.link_candidates(db)
    my_link = next((x.absorb for x in links if x.keep.id == g.user.id and x.reason == "e-mail"), None)
    holds_nothing = not (g.user.is_admin or g.user.memberships or
                         db.query(m.Grant).filter_by(principal_type="user", principal_id=g.user.id).count())
    held = authz.holdings(db) if g.user.is_admin else {}
    links = [{"match": x, "absorb": authz.describe_account(db, x.absorb, held)}
             for x in links] if g.user.is_admin else []
    last = db.query(func.max(m.Publication.published)).scalar()
    return render_template("dashboard.html", counts=counts, stale=stale, quiet_unused=quiet_unused,
                           mesh_problems=mesh_problems,
                           host_problem_count=len(problems) - len(mesh_problems),
                           esmond_use=[(a, u) for a, u in esmond_use if u["meshes"] or u["hosts"]],
                           unused=unused, placeholders=placeholders,
                           links=links, my_link=my_link,
                           unlinked_hint=holds_nothing and not my_link and placeholders > 0,
                           last_published=last, stale_days=STALE_DAYS)


@ui.route("/audit")
def audit_log():
    q = (request.args.get("q") or "").strip()
    query = g.db.query(m.AuditLog)
    if q:
        like = "%" + q + "%"
        query = query.filter(or_(m.AuditLog.actor.ilike(like), m.AuditLog.object_label.ilike(like),
                                 m.AuditLog.action.ilike(like)))
    return render_template("audit.html", entries=query.order_by(m.AuditLog.id.desc()).limit(300).all(), q=q)


@ui.route("/publish", methods=["POST"])
def publish_all():
    if not g.access.can_change_something():
        abort(403, "Only people who can change part of the configuration can publish it again.")
    result = publish_now(current_app, g.db)
    flash("Published: %d file(s) updated, %d unchanged, %d held back." % (
        result["written"], result["unchanged"], len(result["failed"])), "ok")
    return back("ui.dashboard")


def _shared_names():
    """Normalised names that more than one active account uses."""
    seen = collections.Counter(authz.normal_name(n) for (n,) in
                               g.db.query(m.User.name).filter(m.User.active.is_(True)) if n)
    return {n for n, k in seen.items() if k > 1}


def _account_label(u, shared=None):
    """The name, with the account number when another account has the same name."""
    shared = _shared_names() if shared is None else shared
    return "%s #%d" % (u.label, u.id) if authz.normal_name(u.name) in shared else u.label


def _account_hints(users, shared=frozenset()):
    """[(user, hint)]: enough to tell same-named accounts apart in a picker.

    The account number leads the hint unless the label already carries it (names in `shared`).
    Only service administrators see e-mail addresses, permissions and sign-in times.
    """
    if not g.user.is_admin:
        return [(u, " · ".join(([] if authz.normal_name(u.name) in shared else ["#%d" % u.id]) +
                               [authz.sign_in_label(u)])) for u in users]
    held = authz.holdings(g.db)
    ago = current_app.jinja_env.filters["ago"]
    out = []
    for u in users:
        h = held.get(u.id) or {}
        bits = ([] if authz.normal_name(u.name) in shared else ["#%d" % u.id]) + [authz.sign_in_label(u)]
        if u.email:
            bits.append(u.email)
        n = h.get("permissions", 0)
        bits.append("%d permission%s" % (n, "" if n == 1 else "s"))
        if u.is_admin:
            bits.append("administrator")
        if not u.is_placeholder:
            bits.append("signed in %s" % ago(u.last_login) if u.last_login else "never signed in")
        out.append((u, " · ".join(bits)))
    return out


# --------------------------------------------------------------------------
# suggestions (type-ahead for every picker)
# --------------------------------------------------------------------------

@ui.route("/suggest/<kind>")
def suggest(kind):
    text = (request.args.get("_q") or "").strip()
    words = text.lower().split()
    items = []
    if kind == "host":
        for h in services.suggest_hosts(g.db, text, request.args.get("test") or None):
            items.append((h.id, h.hostname, h.shown_name))
    elif kind in ("hostgroup", "test", "archive", "team"):
        model = {"hostgroup": m.HostGroup, "test": m.Test, "archive": m.Archive, "team": m.Team}[kind]
        q = g.db.query(model)
        for w in words:
            q = q.filter(model.name.ilike("%" + w + "%"))
        membership = services.Membership(g.db)
        for o in q.order_by(model.name).limit(30):
            if kind == "hostgroup":
                hint = "%d hosts" % len(membership.of(o))
            elif kind == "test":
                hint = specforms.FRIENDLY_TYPES.get(o.type, o.type) + \
                    (", every " + current_app.jinja_env.filters["duration"](o.repeat) if o.repeat else "")
            elif kind == "archive":
                hint = o.archiver or ""
            else:
                hint = "%d members" % len(o.members)
            items.append((o.id, o.name, hint))
    elif kind in ("user", "principal"):
        prefix = "user:" if kind == "principal" else ""
        if kind == "principal":
            tq = g.db.query(m.Team)
            for w in words:
                tq = tq.filter(m.Team.name.ilike("%" + w + "%"))
            for t in tq.order_by(m.Team.name).limit(15):
                items.append(("team:%d" % t.id, t.name, "team, %d members" % len(t.members)))
        q = g.db.query(m.User)
        for w in words:
            if re.fullmatch(r"#\d+", w):          # an account number, as the pickers and People show it
                q = q.filter(m.User.id == int(w[1:]))
                continue
            like = "%" + w + "%"
            if g.user.is_admin:
                q = q.filter(or_(m.User.name.ilike(like), m.User.email.ilike(like), m.User.subject.ilike(like)))
            else:                                 # others find people by name, or by their full address
                q = q.filter(or_(m.User.name.ilike(like), func.lower(m.User.email) == w))
        found = q.filter(m.User.active.is_(True)).order_by(m.User.name, m.User.id).limit(30).all()
        if request.args.get("not"):
            found = [u for u in found if str(u.id) != request.args.get("not")]
        shared = _shared_names()
        for u, hint in _account_hints(found, shared):
            items.append(("%s%d" % (prefix, u.id), _account_label(u, shared), hint))
    else:
        abort(404)
    return render_template("_suggest.html", items=items, text=text)


# --------------------------------------------------------------------------
# hosts
# --------------------------------------------------------------------------

def _host_query():
    q = (request.args.get("q") or "").strip()
    show = request.args.get("show") or "used"
    query = g.db.query(m.Host)
    for w in q.lower().split():
        like = "%" + w + "%"
        query = query.filter(or_(m.Host.hostname.ilike(like), m.Host.display_name.ilike(like),
                                 m.Host.site.ilike(like)))
    members = g.db.query(m.group_members.c.host_id).distinct()
    if show == "used":
        query = query.filter(m.Host.id.in_(members))
    elif show == "unused":
        query = query.filter(~m.Host.id.in_(members))
    elif show == "stale":
        query = query.filter(m.Host.source == "lookup", m.Host.last_seen < stale_cutoff(),
                             m.Host.id.in_(members))
    elif show == "manual":
        query = query.filter(m.Host.source == "manual")
    total = query.count()
    hosts = query.order_by(m.Host.hostname).limit(200).all()
    counts = dict(g.db.query(m.group_members.c.host_id, func.count())
                  .filter(m.group_members.c.host_id.in_([h.id for h in hosts] or [0]))
                  .group_by(m.group_members.c.host_id).all())
    return {"hosts": hosts, "total": total, "q": q, "show": show, "group_counts": counts,
            "stale_before": stale_cutoff()}


@ui.route("/hosts")
def hosts():
    ctx = _host_query()
    return render_template("_host_rows.html" if is_htmx() else "hosts.html", **ctx)


@ui.route("/hosts/new", methods=["GET", "POST"])
def host_new():
    need("create", "host")
    values = {"hostname": "", "display_name": ""}
    if request.method == "POST":
        values = {k: (request.form.get(k) or "").strip() for k in values}
        try:
            host = ops.create_host(op(), values["hostname"], values["display_name"])
        except ops.Invalid as e:
            g.db.rollback()
            flash(str(e), "error")
        else:
            done("Added %s." % host.hostname)
            return redirect(url_for("ui.host", ident=host.id))
    return render_template("host_new.html", values=values)


@ui.route("/hosts/<int:ident>", methods=["GET", "POST"])
def host(ident):
    host = find(m.Host, ident)
    if request.method == "POST":
        ids = {int(x) for x in request.form.getlist("archives")}
        try:
            ops.update_host(op(), host, display_name=request.form.get("display_name"),
                            display_url=request.form.get("display_url"),
                            no_agent=request.form.get("no_agent") == "on",
                            archives=[a for a in g.db.query(m.Archive) if a.id in ids])
        except ops.Invalid as e:
            g.db.rollback()
            flash("Not saved: %s" % e, "error")
        else:
            done("Saved %s." % host.hostname)
        return redirect(url_for("ui.host", ident=host.id))
    usage = services.host_usage(g.db, host)
    return render_template("host.html", host=host, usage=usage,
                           archives=g.db.query(m.Archive).order_by(m.Archive.name).all(),
                           can_edit=g.access.can("edit", "host", host),
                           can_delete=g.access.can("delete", "host", host),
                           stale=host.source == "lookup" and host.last_seen and host.last_seen < stale_cutoff(),
                           **access_context("host", host))


@ui.route("/hosts/<int:ident>/remove", methods=["GET", "POST"])
def host_remove(ident):
    host = find(m.Host, ident)
    need("delete", "host", host)
    usage = services.host_usage(g.db, host)
    if request.method == "POST":
        summary = ops.remove_host(op(), host)
        done("Removed %s from %d host group(s) and deleted it; %d mesh(es) republished." % (
            summary["hostname"], len(summary["groups"]), len(summary["meshes"])))
        return redirect(url_for("ui.hosts"))
    return render_template("host_remove.html", host=host, usage=usage)


# --------------------------------------------------------------------------
# host groups
# --------------------------------------------------------------------------

@ui.route("/groups")
def groups():
    q = (request.args.get("q") or "").strip()
    query = g.db.query(m.HostGroup)
    for w in q.lower().split():
        query = query.filter(m.HostGroup.name.ilike("%" + w + "%"))
    rows = query.order_by(m.HostGroup.name).all()
    membership = services.Membership(g.db)
    used = {}
    for t in g.db.query(m.MeshTask):
        for gid in (t.group_a_id, t.group_b_id):
            if gid:
                used.setdefault(gid, set()).add(t.mesh_id)
    ctx = {"groups": rows, "q": q, "sizes": {x.id: len(membership.of(x)) for x in rows}, "used": used,
           "friendly": specforms.FRIENDLY_TYPES}
    return render_template("_group_rows.html" if is_htmx() else "groups.html", **ctx)


def _rule_from_form(form):
    conditions = []
    for field, op, value in zip(form.getlist("rule_field"), form.getlist("rule_op"),
                                form.getlist("rule_value")):
        if field and value.strip():
            conditions.append({"field": field, "op": op or "is", "value": value.strip()})
    if not conditions:
        return None
    return {"match": "any" if form.get("rule_match") == "any" else "all", "conditions": conditions}


@ui.route("/groups/new", methods=["GET", "POST"])
def group_new():
    need("create", "hostgroup")
    values = {"name": "", "description": "", "intended_test": ""}
    if request.method == "POST":
        values = {k: (request.form.get(k) or "").strip() for k in values}
        try:
            group = ops.create_group(op(), values["name"], values["description"], values["intended_test"] or None)
        except ops.Invalid as e:
            g.db.rollback()
            flash(str(e), "error")
        else:
            done("Created host group “%s”. Now add hosts." % group.name, republish=False)
            return redirect(url_for("ui.group", ident=group.id))
    return render_template("group_new.html", values=values, test_types=specforms.available("tests"),
                           friendly=specforms.FRIENDLY_TYPES)


def _group_context(group):
    membership = services.Membership(g.db)
    members = membership.of(group)
    return {"group": group, "members": members, "why": membership.why(group),
            "direct_ids": {h.id for h in group.members},
            "can_members": g.access.can("members", "hostgroup", group),
            "can_edit": g.access.can("edit", "hostgroup", group),
            "stale_before": stale_cutoff()}


@ui.route("/groups/<int:ident>", methods=["GET", "POST"])
def group(ident):
    group = find(m.HostGroup, ident)
    if request.method == "POST":
        try:
            before, after, _ = ops.update_group(
                op(), group, name=request.form.get("name"), description=request.form.get("description"),
                intended_test=request.form.get("intended_test") or None, rule=_rule_from_form(request.form))
        except ops.Invalid as e:
            g.db.rollback()
            flash("Not saved: " + "; ".join(e.errors) + ".", "error")
        else:
            done("Saved “%s” (%d hosts%s)." % (group.name, after, "" if before == after else ", was %d" % before))
        return redirect(url_for("ui.group", ident=group.id))
    ctx = _group_context(group)
    return render_template(
        "group.html", tasks=services.tasks_using_group(g.db, group),
        containers=services.groups_containing_group(group),
        can_delete=g.access.can("delete", "hostgroup", group),
        test_types=specforms.available("tests"), friendly=specforms.FRIENDLY_TYPES,
        rule_fields=services.RULE_FIELDS, rule_ops=services.RULE_OPS,
        **ctx, **access_context("hostgroup", group))


@ui.route("/groups/<int:ident>/suggest")
def group_suggest(ident):
    group = find(m.HostGroup, ident)
    text = (request.args.get("_q") or "").strip()
    hosts = []
    if text:
        hosts = services.suggest_hosts(g.db, text, group.intended_test,
                                       exclude_ids={h.id for h in group.members})
    return render_template("_group_suggest.html", group=group, hosts=hosts, text=text,
                           stale_before=stale_cutoff())


def _members_response(group):
    if is_htmx():
        resp = current_app.make_response(render_template("_members.html", **_group_context(group)))
        resp.headers["HX-Trigger"] = "members-changed"
        return resp
    return redirect(url_for("ui.group", ident=group.id))


@ui.route("/groups/<int:ident>/members", methods=["POST"])
def group_add_member(ident):
    group = find(m.HostGroup, ident)
    need("members", "hostgroup", group)
    host = find(m.Host, request.form.get("host_id", type=int))
    if host not in group.members:
        group.members.append(host)
        if host in group.excludes:
            group.excludes.remove(host)
        done("Added %s to “%s”." % (host.hostname, group.name), "add-host", group, {"host": host.hostname})
    return _members_response(group)


@ui.route("/groups/<int:ident>/members/bulk", methods=["POST"])
def group_add_bulk(ident):
    group = find(m.HostGroup, ident)
    need("members", "hostgroup", group)
    names = [n.lower() for n in re.split(r"[\s,;]+", request.form.get("hostnames") or "") if n]
    added, unknown = [], []
    for name in dict.fromkeys(names):
        host = g.db.query(m.Host).filter_by(hostname=name).one_or_none()
        if host is None:
            unknown.append(name)
        elif host not in group.members:
            group.members.append(host)
            added.append(name)
    if added:
        done("Added %d host(s) to “%s”." % (len(added), group.name), "add-host", group, {"hosts": added})
    if unknown:
        flash("Not in the inventory (add them under Hosts first): " + ", ".join(unknown), "warn")
    if not added and not unknown:
        flash("Nothing to add: those hosts are already members.", "warn")
    return redirect(url_for("ui.group", ident=group.id))


@ui.route("/groups/<int:ident>/members/<int:host_id>/<action>", methods=["POST"])
def group_member_action(ident, host_id, action):
    group, host = find(m.HostGroup, ident), find(m.Host, host_id)
    need("members", "hostgroup", group)
    if action == "remove" and host in group.members:
        group.members.remove(host)
        done("Removed %s from “%s”." % (host.hostname, group.name), "remove-host", group, {"host": host.hostname})
    elif action == "exclude" and host not in group.excludes:
        group.excludes.append(host)
        done("%s is now excluded from “%s”." % (host.hostname, group.name), "exclude-host", group,
             {"host": host.hostname})
    elif action == "unexclude" and host in group.excludes:
        group.excludes.remove(host)
        done("%s is no longer excluded from “%s”." % (host.hostname, group.name), "unexclude-host", group,
             {"host": host.hostname})
    if request.form.get("back") == "host":
        return redirect(url_for("ui.host", ident=host.id))
    return _members_response(group)


@ui.route("/groups/<int:ident>/includes", methods=["POST"])
def group_include(ident):
    group = find(m.HostGroup, ident)
    child = find(m.HostGroup, request.form.get("child_id", type=int))
    try:
        if ops.include_group(op(), group, child):
            done("“%s” now includes every host in “%s”." % (group.name, child.name))
    except ops.Invalid as e:
        flash(str(e), "error")
    return redirect(url_for("ui.group", ident=group.id))


@ui.route("/groups/<int:ident>/includes/<int:child_id>/remove", methods=["POST"])
def group_uninclude(ident, child_id):
    group, child = find(m.HostGroup, ident), find(m.HostGroup, child_id)
    if ops.uninclude_group(op(), group, child):
        done("“%s” no longer includes “%s”." % (group.name, child.name))
    return redirect(url_for("ui.group", ident=group.id))


# --------------------------------------------------------------------------
# delete / clone, shared by groups, tests, archives, meshes
# --------------------------------------------------------------------------

KINDS = {"groups": (m.HostGroup, "hostgroup", "ui.group", "ui.groups"),
         "tests": (m.Test, "test", "ui.test", "ui.tests"),
         "archives": (m.Archive, "archive", "ui.archive", "ui.archives"),
         "meshes": (m.Mesh, "mesh", "ui.mesh", "ui.meshes")}


@ui.route("/<any(groups,tests,archives,meshes):kind>/<int:ident>/delete", methods=["POST"])
def delete(kind, ident):
    model, scope, detail_view, list_view = KINDS[kind]
    obj = find(model, ident)
    label = obj.label
    try:
        ops.delete_item(op(), obj)
    except ops.Invalid as e:
        g.db.rollback()
        flash(str(e), "error")
        return redirect(url_for(detail_view, ident=ident))
    done("Deleted “%s”." % label)
    return redirect(url_for(list_view))


@ui.route("/<any(groups,tests,archives,meshes):kind>/<int:ident>/clone", methods=["POST"])
def clone(kind, ident):
    model, scope, detail_view, _ = KINDS[kind]
    src = find(model, ident)
    new = ops.clone_item(op(), src)
    done("Copied “%s” to “%s”." % (src.name, new.name))
    return redirect(url_for(detail_view, ident=new.id))


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------

def _test_problems(t):
    return (specforms.validate("tests", t.type, t.spec or {}) +
            testinfo.problems(t.type, t.spec or {}, t.tools or []))


@ui.route("/tests")
def tests():
    args = request.args
    f = {k: (args.get(k) or "").strip() for k in ("q", "type", "mesh", "tool", "runs", "ipv", "state")}
    all_tests = g.db.query(m.Test).order_by(m.Test.name).all()
    used, enabled_in = {}, {}
    for t in g.db.query(m.MeshTask):
        used.setdefault(t.test_id, set()).add(t.mesh_id)
        if t.enabled:
            enabled_in.setdefault(t.test_id, set()).add(t.mesh_id)
    problems = {t.id: _test_problems(t) for t in all_tests}
    words = f["q"].lower().split()

    def keep(t):
        text = " ".join([t.name, t.description or "", t.type, testinfo.title(t.type)]).lower()
        if any(w not in text for w in words):
            return False
        if f["type"] and t.type != f["type"]:
            return False
        if f["mesh"] and int(f["mesh"]) not in used.get(t.id, set()):
            return False
        if f["tool"] and f["tool"] not in (t.tools or []):
            return False
        if f["runs"] == "continuous" and t.repeat:
            return False
        if f["runs"] and f["runs"] != "continuous" and t.repeat != f["runs"]:
            return False
        if f["ipv"] and str((t.spec or {}).get("ip-version", "any")) != f["ipv"]:
            return False
        state = f["state"]
        if state == "used" and not enabled_in.get(t.id):
            return False
        if state == "disabled" and (enabled_in.get(t.id) or not used.get(t.id)):
            return False
        if state == "unused" and used.get(t.id):
            return False
        if state == "problems" and not problems[t.id]:
            return False
        return True
    rows = [t for t in all_tests if keep(t)]
    ctx = {"tests": rows, "total": len(all_tests), "f": f, "used": used, "enabled_in": enabled_in,
           "problems": problems, "title": testinfo.title,
           "test_types": specforms.available("tests"),
           "types_here": sorted({t.type for t in all_tests}, key=testinfo.title),
           "meshes": g.db.query(m.Mesh).order_by(m.Mesh.name).all(),
           "tools_here": sorted({x for t in all_tests for x in (t.tools or [])}),
           "intervals_here": sorted({t.repeat for t in all_tests if t.repeat}, key=lambda r: specforms.iso_to_seconds(r)),
           "ipv_here": sorted({str((t.spec or {}).get("ip-version", "any")) for t in all_tests}),
           "use_of": lambda name: testinfo.guidance(name).get("use", "special")}
    return render_template("_test_rows.html" if is_htmx() else "tests.html", **ctx)


@ui.route("/test-types")
def test_types():
    hosts = g.db.query(m.Host.id, m.Host.capabilities, m.Host.source).all()
    in_use = {row[0] for row in g.db.query(m.group_members.c.host_id).distinct()}
    described = [h for h in hosts if h.source == "lookup" and h.capabilities]
    advertise = collections.Counter(c for h in described for c in set(h.capabilities))
    advertise_used = collections.Counter(c for h in described if h.id in in_use for c in set(h.capabilities))
    here = collections.Counter(t.type for t in g.db.query(m.Test))
    rows = []
    for name in specforms.available("tests"):
        gd = testinfo.guidance(name)
        rows.append({"name": name, "title": testinfo.title(name), "g": gd, "m": testinfo.measured(name),
                     "advertise": advertise.get(name, 0), "advertise_used": advertise_used.get(name, 0),
                     "here": here.get(name, 0)})
    order = {"mesh": 0, "special": 1, "testing": 2}
    rows.sort(key=lambda r: (order.get(r["g"].get("use"), 1), r["name"] not in specforms.FRIENDLY_TYPES, r["title"]))
    return render_template("test_types.html", rows=rows, described=len(described),
                           described_used=len([h for h in described if h.id in in_use]),
                           AVAILABILITY=testinfo.AVAILABILITY, USE=testinfo.USE,
                           source=testinfo.catalog().get("_source", {}))


@ui.route("/test-types/<name>")
def test_type(name):
    if not specforms.known("tests", name):
        abort(404)
    fields = specforms.fields("tests", name)
    tools = testinfo.tools(name)
    support = {f["name"]: testinfo.option_tools(name, f["name"]) for f in fields}
    hosts = g.db.query(m.Host).filter(m.Host.source == "lookup").all()
    in_use = {row[0] for row in g.db.query(m.group_members.c.host_id).distinct()}
    described = [h for h in hosts if h.capabilities]
    have = [h for h in described if name in h.capabilities]
    return render_template(
        "test_type.html", name=name, title=testinfo.title(name), g=testinfo.guidance(name),
        m=testinfo.measured(name), fields=fields, tools=tools, support=support,
        by_value={f["name"]: testinfo.option_value_tools(name, f["name"]) for f in fields},
        tool_description=testinfo.tool_description,
        AVAILABILITY=testinfo.AVAILABILITY, ADDRESSING=testinfo.ADDRESSING, SCHEDULING=testinfo.SCHEDULING,
        have=len(have), have_used=sorted((h for h in have if h.id in in_use), key=lambda h: h.hostname),
        described=len(described), described_used=len([h for h in described if h.id in in_use]),
        tests_here=g.db.query(m.Test).filter_by(type=name).order_by(m.Test.name).all(),
        source=testinfo.catalog().get("_source", {}))


def _test_form(test, form=None, errors=()):
    fields = specforms.fields("tests", test.type) if specforms.known("tests", test.type) else []
    names = {f["name"] for f in fields}
    spec = test.spec or {}
    extra = {k: v for k, v in spec.items() if k not in names}
    return render_template(
        "test.html", test=test, fields=fields, spec=spec, form=form, errors=errors,
        extra_json=json.dumps(extra, indent=2) if extra else "",
        tools=testinfo.tools(test.type), tool_description=testinfo.tool_description,
        option_note=lambda o: testinfo.option_note(test.type, o), guide=testinfo.guidance(test.type),
        type_title=testinfo.title(test.type), addressing=testinfo.addressing(test.type),
        friendly=specforms.FRIENDLY_TYPES,
        intervals=COMMON_INTERVALS, usage=services.test_usage(g.db, test) if test.id else [],
        problems=_test_problems(test) if test.id else [],
        can_edit=(g.access.can("edit", "test", test) if test.id else g.access.can("create", "test")),
        can_delete=bool(test.id) and g.access.can("delete", "test", test),
        **(access_context("test", test) if test.id else {"grants": [], "can_grant": False}))


def _apply_test_form(test):
    """Read the form into `test`.  Returns a list of problems."""
    form, errors = request.form, []
    spec = {}
    if specforms.known("tests", test.type):
        try:
            spec = specforms.parse_form("tests", test.type, form)
        except specforms.SpecError as e:
            errors += e.errors
    if (form.get("spec_extra") or "").strip():
        try:
            extra = json.loads(form["spec_extra"])
            if not isinstance(extra, dict):
                raise ValueError("must be a JSON object")
            spec.update(extra)
        except ValueError as e:
            errors.append("Additional options: not valid JSON (%s)." % e)
    tools = [t for t in form.getlist("tools") if t]
    tools += [t for t in re.split(r"[\s,]+", form.get("tools_other") or "") if t and t not in tools]
    repeat = "continuous" if form.get("runs") == "continuous" else (form.get("repeat") or "")
    return errors + ops.apply_test(op(), test, form.get("name"), form.get("description"), spec, tools, repeat,
                                   form.get("slip"), validate=not errors)


@ui.route("/tests/new", methods=["GET", "POST"])
def test_new():
    need("create", "test")
    ttype = request.values.get("type") or "throughput"
    test = m.Test(name="", type=ttype, spec={}, tools=[], repeat=None if ttype == "latencybg" else "PT6H")
    if request.method == "POST":
        errors = _apply_test_form(test)
        if errors:
            g.db.expunge_all()
            return _test_form(test, request.form, errors), 400
        ops.add_new(op(), test)
        done("Created test “%s”." % test.name, republish=False)
        return redirect(url_for("ui.test", ident=test.id))
    return _test_form(test)


@ui.route("/tests/<int:ident>", methods=["GET", "POST"])
def test(ident):
    test = find(m.Test, ident)
    if request.method == "POST":
        need("edit", "test", test)
        before = {"spec": dict(test.spec or {}), "repeat": test.repeat, "slip": test.slip,
                  "tools": list(test.tools or []), "name": test.name}
        errors = _apply_test_form(test)
        if errors:
            page = _test_form(test, request.form, errors)
            g.db.rollback()
            return page, 400
        after = {"spec": test.spec, "repeat": test.repeat, "slip": test.slip, "tools": test.tools,
                 "name": test.name}
        n = len(services.test_usage(g.db, test))
        done("Saved “%s”%s." % (test.name, "; %d task(s) republished" % n if n else ""), "edit", test,
             {k: [before[k], after[k]] for k in before if before[k] != after[k]})
        return redirect(url_for("ui.test", ident=test.id))
    return _test_form(test)


# --------------------------------------------------------------------------
# archives
# --------------------------------------------------------------------------

@ui.route("/archives")
def archives():
    rows = g.db.query(m.Archive).order_by(m.Archive.name).all()
    return render_template("archives.html", archives=rows,
                           usage={a.id: services.archive_usage(g.db, a) for a in rows},
                           archiver_types=specforms.available("archivers"))


def _archive_form(archive, form=None, errors=()):
    kind = archive.archiver
    fields = specforms.fields("archivers", kind) if specforms.known("archivers", kind) else []
    names = {f["name"] for f in fields}
    data = (archive.definition or {}).get("data") or {}
    extra = {k: v for k, v in data.items() if k not in names}
    top = {k: v for k, v in (archive.definition or {}).items() if k not in ("archiver", "data")}
    return render_template(
        "archive.html", archive=archive, fields=fields, spec=data, form=form, errors=errors,
        extra_json=json.dumps(extra, indent=2) if extra else "",
        top_json=json.dumps(top, indent=2) if top else "",
        usage=services.archive_usage(g.db, archive) if archive.id else {"meshes": [], "hosts": []},
        can_edit=(g.access.can("edit", "archive", archive) if archive.id else g.access.can("create", "archive")),
        can_delete=bool(archive.id) and g.access.can("delete", "archive", archive),
        **(access_context("archive", archive) if archive.id else {"grants": [], "can_grant": False}))


def _apply_archive_form(archive):
    form, errors = request.form, []
    kind = archive.archiver
    data, top = {}, {}
    if specforms.known("archivers", kind):
        try:
            data = specforms.parse_form("archivers", kind, form)
        except specforms.SpecError as e:
            errors += e.errors
    for label, key, target in (("Additional settings", "spec_extra", data),
                               ("Archive-level settings", "top_extra", top)):
        if (form.get(key) or "").strip():
            try:
                extra = json.loads(form[key])
                if not isinstance(extra, dict):
                    raise ValueError("must be a JSON object")
                target.update({k: v for k, v in extra.items() if k not in ("archiver", "data")})
            except ValueError as e:
                errors.append("%s: not valid JSON (%s)." % (label, e))
    return errors + ops.apply_archive(op(), archive, form.get("name"), form.get("description"), kind, data, top,
                                      validate=not errors)


@ui.route("/archives/new", methods=["GET", "POST"])
def archive_new():
    need("create", "archive")
    kind = request.values.get("type") or "http"
    archive = m.Archive(name="", definition={"archiver": kind, "data": {}})
    if request.method == "POST":
        errors = _apply_archive_form(archive)
        if errors:
            g.db.expunge_all()
            return _archive_form(archive, request.form, errors), 400
        ops.add_new(op(), archive)
        done("Created archive “%s”." % archive.name, republish=False)
        return redirect(url_for("ui.archive", ident=archive.id))
    return _archive_form(archive)


@ui.route("/archives/<int:ident>", methods=["GET", "POST"])
def archive(ident):
    archive = find(m.Archive, ident)
    if request.method == "POST":
        need("edit", "archive", archive)
        before = json.loads(json.dumps(archive.definition))
        errors = _apply_archive_form(archive)
        if errors:
            page = _archive_form(archive, request.form, errors)
            g.db.rollback()
            return page, 400
        # Only the names of what changed: archive settings can hold credentials, and History is open to all.
        done("Saved “%s”." % archive.name, "edit", archive,
             {"settings changed": sorted(ops._changed_keys(before, archive.definition))}
             if before != archive.definition else None)
        return redirect(url_for("ui.archive", ident=archive.id))
    return _archive_form(archive)


# --------------------------------------------------------------------------
# meshes
# --------------------------------------------------------------------------

@ui.route("/meshes")
def meshes():
    rows = g.db.query(m.Mesh).order_by(m.Mesh.name).all()
    pubs = {p.path: p for p in g.db.query(m.Publication).filter(m.Publication.path.like("config/%"))}
    return render_template("meshes.html", meshes=rows, pubs=pubs)


def _apply_mesh_form(mesh):
    form = request.form
    ids = {int(x) for x in form.getlist("archives")}
    return ops.apply_mesh(op(), mesh, form.get("name"), form.get("slug"), form.get("description"),
                          form.get("dashboard"), [a for a in g.db.query(m.Archive) if a.id in ids])


@ui.route("/meshes/new", methods=["GET", "POST"])
def mesh_new():
    need("create", "mesh")
    mesh = m.Mesh(name="", slug="", description="", dashboard="")
    if request.method == "POST":
        with g.db.no_autoflush:
            errors = _apply_mesh_form(mesh)
        if errors:
            for e in errors:
                flash(e, "error")
            g.db.expunge_all()
        else:
            ops.add_new(op(), mesh)
            done("Created mesh “%s”. Now add tasks." % mesh.name)
            return redirect(url_for("ui.mesh", ident=mesh.id))
    return render_template("mesh_new.html", mesh=mesh, form=request.form,
                           archives=g.db.query(m.Archive).order_by(m.Archive.name).all())


def _pairs(task, membership):
    a = len(membership.of(task.group_a))
    if testinfo.addressing(task.test.type) != "pair":
        return a, None, a
    if task.topology == "disjoint":
        return a, len(membership.of(task.group_b)), 2 * a * len(membership.of(task.group_b))
    return a, None, a * (a - 1)


@ui.route("/meshes/<int:ident>", methods=["GET", "POST"])
def mesh(ident):
    mesh = find(m.Mesh, ident)
    if request.method == "POST":
        need("edit", "mesh", mesh)
        old_slug = mesh.slug
        with g.db.no_autoflush:
            errors = _apply_mesh_form(mesh)
        if errors:
            for e in errors:
                flash("Not saved: " + e, "error")
            g.db.rollback()
        else:
            done("Saved “%s”." % mesh.name, "edit", mesh,
                 {"address": [old_slug, mesh.slug]} if old_slug != mesh.slug else None)
        return redirect(url_for("ui.mesh", ident=mesh.id))
    membership = services.Membership(g.db)
    problems, withheld = publisher.mesh_status(g.db, mesh)
    return render_template(
        "mesh.html", mesh=mesh, pairs={t.id: _pairs(t, membership) for t in mesh.tasks},
        addressing={t.id: testinfo.addressing(t.test.type) for t in mesh.tasks},
        problems=problems, withheld={t.id: errs for t, errs in withheld},
        archives=g.db.query(m.Archive).order_by(m.Archive.name).all(),
        publication=g.db.get(m.Publication, "config/" + mesh.slug),
        friendly=specforms.FRIENDLY_TYPES,
        can_edit=g.access.can("edit", "mesh", mesh), can_delete=g.access.can("delete", "mesh", mesh),
        **access_context("mesh", mesh))


@ui.route("/meshes/<int:ident>/preview")
def mesh_preview(ident):
    mesh = find(m.Mesh, ident)
    b = publisher.Builder(g.db)
    good, _ = b.publishable(mesh.tasks)
    return current_app.response_class(json.dumps(b.mesh_template(mesh, good), indent=2),
                                      mimetype="application/json")


@ui.route("/meshes/<int:ident>/tasks/new", methods=["GET", "POST"])
@ui.route("/meshes/<int:ident>/tasks/<int:task_id>", methods=["GET", "POST"])
def task(ident, task_id=None):
    mesh = find(m.Mesh, ident)
    need("edit", "mesh", mesh)
    task = find(m.MeshTask, task_id) if task_id else m.MeshTask(name="", topology="mesh", enabled=True)
    if task_id and task.mesh_id != mesh.id:
        abort(404)
    errors = []
    if request.method == "POST":
        form = request.form
        name = (form.get("name") or "").strip()
        test = g.db.get(m.Test, form.get("test_id", type=int) or 0)
        group_a = g.db.get(m.HostGroup, form.get("group_a_id", type=int) or 0)
        group_b = g.db.get(m.HostGroup, form.get("group_b_id", type=int) or 0)
        topology = "disjoint" if form.get("topology") == "disjoint" else "mesh"
        try:
            ops.save_task(op(), mesh, task if task_id else None, name, test, group_a,
                          group_b if topology == "disjoint" else None, topology, form.get("enabled") == "on")
        except ops.Invalid as e:
            errors = [x.replace("Choose a test.", "Choose a test (start typing its name).") for x in e.errors]
        else:
            done("Saved task “%s”." % name)
            return redirect(url_for("ui.mesh", ident=mesh.id))
        picked = {"test": test, "group_a": group_a, "group_b": group_b, "name": name, "topology": topology,
                  "enabled": form.get("enabled") == "on"}
    else:
        picked = {"test": task.test, "group_a": task.group_a, "group_b": task.group_b, "name": task.name,
                  "topology": task.topology, "enabled": task.enabled}
    return render_template("task.html", mesh=mesh, task=task, picked=picked, errors=errors), (400 if errors else 200)


@ui.route("/meshes/<int:ident>/tasks/<int:task_id>/<action>", methods=["POST"])
def task_action(ident, task_id, action):
    mesh, task = find(m.Mesh, ident), find(m.MeshTask, task_id)
    need("edit", "mesh", mesh)
    if task.mesh_id != mesh.id:
        abort(404)
    if action == "toggle":
        ops.set_task_enabled(op(), mesh, task, not task.enabled)
        done("Task “%s” %s." % (task.name, "enabled" if task.enabled else "disabled"))
    elif action == "delete":
        done("Deleted task “%s”." % ops.delete_task(op(), mesh, task))
    elif action in ("up", "down"):
        i = list(mesh.tasks).index(task)
        j = i - 1 if action == "up" else i + 1
        if 0 <= j < len(mesh.tasks):
            ops.move_task(op(), mesh, task, j)
            done("Moved “%s”." % task.name, republish=False)
    else:
        abort(404)
    return redirect(url_for("ui.mesh", ident=mesh.id))


# --------------------------------------------------------------------------
# branding and the about page
# --------------------------------------------------------------------------

@ui.route("/branding/logo")
def brand_logo():
    found = branding.logo(g.db)
    if not found:
        abort(404)
    mime, data = found
    resp = current_app.response_class(data, mimetype=mime)
    resp.headers["Cache-Control"] = "max-age=300"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    # An SVG opened on its own must not be able to run scripts on this site.
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    return resp


@ui.route("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(current_app.root_path, "static", "brand"), "favicon.ico",
                               mimetype="image/vnd.microsoft.icon", max_age=86400)


@ui.route("/help")
def help_page():
    return render_template("help.html")


@ui.route("/about")
def about():
    counts = {"meshes": g.db.query(m.Mesh).count(), "groups": g.db.query(m.HostGroup).count(),
              "tests": g.db.query(m.Test).count()}
    admins = g.db.query(m.User).filter(m.User.is_admin.is_(True), m.User.active.is_(True),
                                       ~m.User.subject.like("pwa:%")).order_by(m.User.name).all()
    return render_template("about.html", counts=counts, admins=admins)


@ui.route("/settings/branding", methods=["GET", "POST"])
def branding_settings():
    if not g.user.is_admin:
        abort(403, "Only service administrators can change the branding.")
    if request.method == "POST":
        action = request.form.get("action")
        if action == "remove-logo":
            branding.remove_logo(g.db)
            done("Logo removed.", "branding", object_type="system", label="logo", republish=False)
            return redirect(url_for("ui.branding_settings"))
        value, errors = branding.validate(request.form)
        upload = request.files.get("logo")
        if upload and upload.filename:
            data = upload.read()
            try:
                branding.save_logo(g.db, branding.check_logo(data), data)
            except ValueError as e:
                errors.append(str(e))
        if errors:
            g.db.rollback()
            for e in errors:
                flash("Not saved: " + e, "error")
            return render_template("branding.html", form=request.form, value=value), 400
        before = branding.get(g.db, current_app.config["SITE_NAME"])
        branding.save(g.db, value)
        changed = sorted(k for k in value if before.get(k) != value[k])
        done("Branding saved.", "branding", object_type="system", label="branding",
             detail={"changed": changed + (["logo"] if upload and upload.filename else [])}, republish=False)
        return redirect(url_for("ui.branding_settings"))
    return render_template("branding.html", form=None, value=branding.get(g.db, current_app.config["SITE_NAME"]))


# --------------------------------------------------------------------------
# reports
# --------------------------------------------------------------------------

@ui.route("/reports")
def reports_page():
    all_tasks = reports.tasks(g.db)
    load = reports.host_load(all_tasks)
    busiest = sorted(load, key=lambda e: (-e["throughput_seconds"], -e["streams"]))[:25]
    return render_template("reports.html", meshes=reports.mesh_summary(all_tasks), busiest=busiest,
                           hosts_in_use=len(load), overlaps=reports.overlaps(all_tasks),
                           gaps=reports.capability_gaps(all_tasks), versions=reports.versions(all_tasks),
                           stale=reports.stale(all_tasks), stale_days=reports.STALE_DAYS, title=testinfo.title)


@ui.route("/reports/follow-up")
@ui.route("/reports/follow-up.csv", endpoint="reports_follow_up_csv")
def reports_follow_up():
    from .. import followup, sites
    reg = sites.registry(g.db)
    see = followup.can_see(g.user)          # the follow-up entries themselves: administrators only
    groups = reports.follow_up(reports.tasks(g.db), reg, contacts=followup.contacts_by_site(g.db) if see else None)
    if request.path.endswith(".csv"):
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["site", "country", "tier", "federation", "ngi", "experiments", "how to reach", "gocdb page"] +
                   (["status", "last contacted", "contacted via", "reference"] if see else []) +
                   ["host", "last release", "silent days", "action", "meshes", "cric entry", "matched by"])
        for grp in groups:
            last = grp["contacts"][0] if grp["contacts"] else None
            for x in grp["hosts"]:
                w.writerow([grp["site"], grp["country"] or "", grp["tier"] or "", grp["federation"] or "",
                            grp["ngi"] or "", " ".join(grp["experiments"]), " | ".join(grp["reach"]),
                            grp["gocdb"] or ""] +
                           ([followup.STATUSES[last.status] if last else "not contacted yet",
                             last.contacted.isoformat() if last else "", (last.via or "") if last else "",
                             (last.reference or "") if last else ""] if see else []) +
                           [x["host"].hostname, x["release"] or "",
                            "" if x["silent_days"] is None else x["silent_days"], x["action_text"],
                            " ".join(x["meshes"]), x["cric"] or "", x["matched"] or ""])
        return current_app.response_class(buf.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=perfsonar-follow-up-by-site.csv"})
    meshes = {x.slug: x for x in g.db.query(m.Mesh)}
    for grp in groups:
        grp["anchor"] = followup.anchor(grp["site"])
        grp["can_record"] = followup.can_record(g.user, g.access, [meshes[s] for x in grp["hosts"]
                                                                    for s in x["meshes"] if s in meshes])
    states = collections.Counter(grp["status"] or "none" for grp in groups)
    return render_template("follow_up.html", groups=groups, registry=reg, stale_days=reports.STALE_DAYS,
                           hosts=sum(len(x["hosts"]) for x in groups),
                           actions=collections.Counter(x["action"] for grp in groups for x in grp["hosts"]),
                           action_text=reports.ACTIONS, statuses=followup.STATUSES, vias=followup.VIAS,
                           states=states, today=datetime.date.today().isoformat(), see_entries=see)


@ui.route("/reports/follow-up/contacts", methods=["POST"])
def follow_up_record():
    from .. import followup
    site = request.form.get("site") or ""
    group = next((x for x in reports.follow_up(reports.tasks(g.db), None) if x["site"] == site), None)
    meshes = {x.slug: x for x in g.db.query(m.Mesh)}
    site_meshes = [meshes[s] for x in (group or {}).get("hosts", []) for s in x["meshes"] if s in meshes]
    if not followup.can_record(g.user, g.access, site_meshes):
        abort(403)
    try:
        entry = followup.record(g.db, g.user, site, request.form.get("status"), request.form.get("contacted"),
                                request.form.get("via") or None, request.form.get("reference"),
                                request.form.get("note"), request.form.get("hostname"))
    except ValueError as e:
        flash(str(e), "error")
    else:
        done("Recorded for %s: %s." % (entry.site, followup.STATUSES[entry.status].lower()), republish=False)
    return redirect(url_for("ui.reports_follow_up") + "#" + followup.anchor(site))


@ui.route("/reports/follow-up/contacts/<int:ident>/delete", methods=["POST"])
def follow_up_delete(ident):
    from .. import followup
    entry = find(m.SiteContact, ident)
    site = ops.delete_site_contact(op(), entry)
    done("Deleted an entry for %s." % site, republish=False)
    return redirect(url_for("ui.reports_follow_up") + "#" + followup.anchor(site))


@ui.route("/reports/between")
def reports_between():
    a = g.db.get(m.Host, request.args.get("a", type=int) or 0)
    b = g.db.get(m.Host, request.args.get("b", type=int) or 0)
    rows = reports.between(reports.tasks(g.db), a, b) if a else []
    return render_template("between.html", a=a, b=b, rows=rows, title=testinfo.title)


# --------------------------------------------------------------------------
# people, teams, grants
# --------------------------------------------------------------------------

@ui.route("/access")
def access():
    if not g.user.is_admin:
        abort(403, "Only service administrators can see the list of people. "
                   "Your own account is under your name, top right.")
    users = g.db.query(m.User).order_by(m.User.name).all()
    teams = g.db.query(m.Team).order_by(m.Team.name).all()
    wide = {scope: [(gr, p) for gr, p in authz.grants_on(g.db, scope) if gr.scope_id is None]
            for scope in authz.SCOPES}
    counts = dict(g.db.query(m.Grant.principal_id, func.count())
                  .filter(m.Grant.principal_type == "user").group_by(m.Grant.principal_id).all())
    api_tokens = None
    if g.user.is_admin:
        api_tokens = [tk for tk in g.db.query(m.ApiToken).order_by(m.ApiToken.created.desc()) if tk.active]
    return render_template("access.html", users=users, teams=teams, wide=wide, grant_counts=counts,
                           api_tokens=api_tokens,
                           roles={s: authz.roles_for(s, True) for s in authz.SCOPES},
                           role_help=authz.ROLE_HELP)


def _principal(value):
    kind, _, ident = (value or "").partition(":")
    model = {"user": m.User, "team": m.Team}.get(kind)
    return g.db.get(model, int(ident)) if model and ident.isdigit() else None


@ui.route("/access/grants", methods=["POST"])
def grant_add():
    form = request.form
    scope_type = form.get("scope_type")
    if scope_type not in authz.SCOPES:
        abort(400)
    obj = None
    if form.get("scope_id"):
        obj = find(m.SCOPE_MODELS[scope_type], form.get("scope_id", type=int))
    if not (g.user.is_admin or (obj is not None and g.access.can("grant", scope_type, obj))):
        abort(403, "Only an owner of this item or a service administrator can change who has access.")
    principal = _principal(form.get("principal"))
    role = form.get("role")
    if principal is None:
        flash("Choose a person or a team (start typing a name).", "error")
    else:
        try:
            ops.grant_access(op(), principal, role, scope_type, obj)
        except ops.Invalid:
            flash("That role does not apply here.", "error")
        else:
            target = obj.label if obj is not None else "all " + authz.SCOPES[scope_type].lower()
            done("%s is now %s of %s." % (getattr(principal, "label", None) or principal.name, role, target),
                 republish=False)
    return back("ui.access")


@ui.route("/access/grants/<int:grant_id>/delete", methods=["POST"])
def grant_delete(grant_id):
    ops.revoke_access(op(), find(m.Grant, grant_id))
    done("Access removed.", republish=False)
    return back("ui.access")


@ui.route("/access/teams", methods=["POST"])
def team_new():
    try:
        team = ops.create_team(op(), request.form.get("name"), request.form.get("description"))
    except ops.Invalid as e:
        flash(str(e), "error")
        return redirect(url_for("ui.access"))
    done("Created team “%s”." % team.name, republish=False)
    return redirect(url_for("ui.team", ident=team.id))


@ui.route("/access/teams/<int:ident>", methods=["GET", "POST"])
def team(ident):
    team = find(m.Team, ident)
    can_manage = g.access.can_manage_team(team)
    if request.method == "POST":
        if not can_manage:
            abort(403)
        action = request.form.get("action")
        target = g.db.get(m.User, request.form.get("user_id", type=int) or 0)
        member = next((tm for tm in team.members if target and tm.user_id == target.id), None)
        if action == "add" and target and not member:
            ops.add_team_member(op(), team, target)
            done("Added %s to %s." % (target.label, team.name), republish=False)
        elif action == "remove" and member:
            ops.remove_team_member(op(), team, target)
            done("Removed %s from %s." % (target.label, team.name), republish=False)
        elif action == "manager" and member:
            ops.set_team_manager(op(), team, target, not member.is_manager)
            done("%s %s manage this team." % (target.label, "can now" if member.is_manager else "can no longer"),
                 republish=False)
        elif action == "delete" and g.user.is_admin:
            done("Deleted team “%s”." % ops.delete_team(op(), team), republish=False)
            return redirect(url_for("ui.access"))
        elif action == "add":
            flash("Choose a person (start typing a name).", "error")
        return redirect(url_for("ui.team", ident=team.id))
    grants = g.db.query(m.Grant).filter_by(principal_type="team", principal_id=team.id).all()
    return render_template("team.html", team=team, can_manage=can_manage, held=_describe(grants))


def _describe(grants):
    out = []
    for gr in grants:
        obj = g.db.get(m.SCOPE_MODELS[gr.scope_type], gr.scope_id) if gr.scope_id else None
        if gr.scope_id and obj is None:
            continue
        out.append((gr, obj))
    out.sort(key=lambda x: (x[0].scope_type, x[1].label if x[1] is not None else ""))
    return out


@ui.route("/access/users/<int:ident>", methods=["GET", "POST"])
def user_page(ident):
    person = find(m.User, ident)
    own_page = person.id == g.user.id
    if not (own_page or g.user.is_admin):
        abort(403, "Only service administrators can see other people's accounts.")
    new_token = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "token-create":
            if not own_page:                    # a token is made by the person who will hold it
                abort(403)
            try:
                tok, new_token = tokens.create(g.db, person, request.form.get("name"),
                                               request.form.get("can_change") == "on",
                                               request.form.get("days", tokens.DEFAULT_DAYS))
            except tokens.TokenError as e:
                g.db.rollback()
                flash(str(e), "error")
                return redirect(url_for("ui.user_page", ident=person.id) + "#tokens")
            g.db.commit()
            # Shown on this response only (never in a cookie or a redirect), then only its hash remains.
            return _user_page(person, new_token=new_token, new_token_obj=tok)
        if action == "token-revoke":
            tok = g.db.get(m.ApiToken, request.form.get("token_id", type=int) or 0)
            if tok is None or tok.user_id != person.id:
                abort(404)
            if not (own_page or g.user.is_admin):
                abort(403)
            tokens.revoke(g.db, tok, g.user)
            done("Revoked the token “%s”." % tok.name, republish=False)
            return redirect(url_for("ui.user_page", ident=person.id) + "#tokens")
        if not g.user.is_admin:
            abort(403)
        if action == "save":
            if person.id == g.user.id and request.form.get("is_admin") != "on":
                flash("You cannot remove your own administrator role.", "error")
            else:
                person.is_admin = request.form.get("is_admin") == "on"
                person.active = request.form.get("active") == "on" or person.id == g.user.id
                done("Saved %s." % person.label, "edit-user", object_type="user", label=None,
                     detail={"user": person.label, "admin": person.is_admin, "active": person.active},
                     republish=False)
        elif action == "merge":
            target = g.db.get(m.User, request.form.get("target_id", type=int) or 0)
            if target is None or target.id == person.id:
                flash("Choose the account to move this access to.", "error")
            else:
                label = _account_label(person)
                try:
                    moved = ops.merge_accounts(op(), person, target)
                except ops.Invalid as e:
                    g.db.rollback()
                    flash(str(e), "error")
                    return redirect(url_for("ui.user_page", ident=person.id))
                done("Moved all access of %s to %s (%d permission%s%s). %s is now one account." % (
                    label, target.label, moved["permissions"], "" if moved["permissions"] == 1 else "s",
                    ", administrator" if moved["administrator"] else "", target.label), republish=False)
                return redirect(url_for("ui.user_page", ident=target.id))
        elif action == "not-same":
            other = g.db.get(m.User, request.form.get("other_id", type=int) or 0)
            try:
                ops.mark_not_same_person(op(), person, other)
            except ops.Invalid as e:
                g.db.rollback()
                flash(str(e), "error")
                return redirect(url_for("ui.user_page", ident=person.id))
            done("%s and %s will not be proposed as the same person again." % (
                _account_label(person), _account_label(other)), republish=False)
            nxt = request.form.get("next") or ""
            return redirect(nxt) if nxt.startswith("/") and not nxt.startswith("//") else back("ui.dashboard")
        elif action == "delete":
            if person.id == g.user.id:
                flash("You cannot delete your own account.", "error")
            else:
                label, subject = person.label, person.subject
                left = [obj.label for _, obj in authz.only_changer_of(g.db, person)]
                removed = authz.delete_user(g.db, person)
                done("Deleted the account of %s." % label, "delete-user", object_type="user", label=label,
                     detail={"user": label, "login": subject, "permissions removed": removed,
                             "left to administrators": left[:50]},
                     republish=False)
                return redirect(url_for("ui.access"))
        return redirect(url_for("ui.user_page", ident=person.id))
    return _user_page(person)


@ui.route("/access/users/<int:ident>/merge")
def user_merge_review(ident):
    """Both accounts side by side before an administrator moves one into the other."""
    if not g.user.is_admin:
        abort(403)
    source = find(m.User, ident)
    target = g.db.get(m.User, request.args.get("target_id", type=int) or 0)
    if target is None or target.id == source.id:
        flash("Choose the account to move this access to (start typing a name or e-mail address).", "error")
        return redirect(url_for("ui.user_page", ident=source.id) + "#merge")
    held = authz.holdings(g.db)
    shared = _shared_names()
    match = next((x for x in authz.link_candidates(g.db, source)
                  if {x.keep.id, x.absorb.id} == {source.id, target.id}), None)
    warnings = []
    if source.id == g.user.id:
        warnings.append("You are signed in with the account that would be deleted. Swap the direction, "
                        "or ask another service administrator.")
    if target.is_placeholder and not source.is_placeholder:
        warnings.append("The account that would be kept has no login of its own: it takes over the other's. "
                        "Usually it is better the other way round.")
    elif source.last_login and (target.last_login is None or source.last_login > target.last_login):
        warnings.append("The account that would be deleted was signed in with more recently. Its login keeps "
                        "working either way, but the account people know may be that one.")
    if authz.normal_email(source.email) != authz.normal_email(target.email):
        warnings.append("The e-mail addresses differ. Make sure these are the same person.")
    if authz.normal_name(source.name) != authz.normal_name(target.name):
        warnings.append("The names differ. Make sure these are the same person.")
    if match is not None and (match.keep.id, match.absorb.id) != (target.id, source.id):
        warnings.append("The usual direction is the other way: keep the account signed in with most recently.")
    return render_template("merge.html", source=source, target=target, match=match, warnings=warnings,
                           accounts=[(source, authz.describe_account(g.db, source, held), _account_label(source, shared)),
                                     (target, authz.describe_account(g.db, target, held), _account_label(target, shared))],
                           source_held=_describe(g.db.query(m.Grant).filter_by(
                               principal_type="user", principal_id=source.id).all()))


def _user_page(person, new_token=None, new_token_obj=None):
    grants = g.db.query(m.Grant).filter_by(principal_type="user", principal_id=person.id).all()
    only_them = authz.only_changer_of(g.db, person) if g.user.is_admin else []
    matches = []
    if g.user.is_admin:
        held = authz.holdings(g.db)
        for x in authz.link_candidates(g.db, person):
            other = x.absorb if x.keep.id == person.id else x.keep
            matches.append({"match": x, "other": other, "info": authz.describe_account(g.db, other, held)})
    show_tokens = person.id == g.user.id or g.user.is_admin
    return render_template("user.html", person=person, held=_describe(grants), only_them=only_them,
                           matches=matches,
                           tokens=tokens.listed_for(g.db, person) if show_tokens else None,
                           token_days=tokens.EXPIRY_CHOICES, token_default=tokens.DEFAULT_DAYS,
                           new_token=new_token, new_token_obj=new_token_obj,
                           mcp_url=url_for("mcp_http.endpoint", _external=True), now=datetime.datetime.utcnow())


# --------------------------------------------------------------------------
# published files (Apache serves these directly in production)
# --------------------------------------------------------------------------

def _published(rel):
    root = current_app.config["PUBLISH_DIR"]
    if not os.path.isfile(os.path.join(root, rel)):
        return jsonify({"error": "not found"}), 404
    return send_from_directory(root, rel, mimetype="application/json", max_age=0)


@pub.route("/config")
def config_index():
    return _published("index.json")


@pub.route("/config/<slug>")
def config(slug):
    return _published("config/" + slug)


@pub.route("/auto/<hostname>")
def auto(hostname):
    return _published("auto/" + hostname)


# --------------------------------------------------------------------------
# development sign-in (PWA_AUTH=dev only)
# --------------------------------------------------------------------------

@dev.route("/login", methods=["GET", "POST"])
def login():
    if current_app.config["AUTH"] != "dev":
        abort(404)
    db = g.db
    if db.query(m.User).filter_by(subject="dev:admin").first() is None:
        db.add(m.User(subject="dev:admin", name="Local administrator", is_admin=True, idp="development"))
        db.commit()
    if request.method == "POST":
        person = db.get(m.User, request.form.get("uid", type=int) or 0)
        if person is not None:
            cookie.clear()
            cookie["uid"] = person.id
            return redirect(url_for("ui.dashboard"))
    q = (request.args.get("q") or "").strip()
    query = db.query(m.User)
    if q:
        query = query.filter(or_(m.User.name.ilike("%" + q + "%"), m.User.subject.ilike("%" + q + "%")))
    return render_template("dev_login.html", people=query.order_by(m.User.is_admin.desc(), m.User.name).limit(60).all(), q=q)
