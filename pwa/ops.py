"""Changes to the configuration, shared by the web pages and the MCP server.

Each operation checks permission (pwa.authz), validates, changes the database
and records an audit entry, exactly once, so the two front ends cannot drift
apart.  Nothing here commits or publishes: the caller does that (the web pages
after a form post, the MCP server after a tool call, or not at all for a dry run).

Problems the person can fix raise Invalid (with a list of messages); missing
permission raises Denied.
"""
import json
import re

from sqlalchemy import func

from . import authz, followup, services, specforms, testinfo
from . import models as m


class Invalid(ValueError):
    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("; ".join(self.errors))


class Denied(PermissionError):
    pass


UNSET = object()          # "leave as it is", as opposed to None ("clear it")

HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.:-]*[a-z0-9])?$")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERBS = {"edit": "change", "members": "change the hosts of", "delete": "delete", "grant": "manage access to",
         "create": "create"}


class Op:
    """Who is acting: the session, the person, their permissions and how History names them."""

    def __init__(self, session, user, access=None, actor=None):
        self.s, self.user = session, user
        self.access = access or authz.Access(session, user)
        self.actor = actor or user

    def need(self, action, scope_type, obj=None):
        if not self.access.can(action, scope_type, obj):
            what = getattr(obj, "label", None) or ("new " + authz.SCOPES.get(scope_type, scope_type).lower()
                                                   if action == "create" else scope_type)
            raise Denied("%s may not %s %s. Ask an owner of it, or a service administrator, for access." % (
                self.user.label, VERBS.get(action, action), what))

    def need_admin(self, what):
        if not self.user.is_admin:
            raise Denied("Only a service administrator can %s." % what)

    def audit(self, action, obj=None, detail=None, **kw):
        services.audit(self.s, self.actor, action, obj, detail, **kw)

    def own(self, obj):
        """Whoever creates something owns it (administrators can change everything anyway)."""
        self.s.flush()
        if not self.user.is_admin:
            authz.grant(self.s, self.user, "owner", obj.object_type, obj, by=self.user)
            self.access._grants = None          # so a later step in the same request sees the new grant

    def unique(self, model, name, ignore_id=None):
        q = self.s.query(model).filter(func.lower(model.name) == name.lower())
        if ignore_id:
            q = q.filter(model.id != ignore_id)
        return q.first() is None


def add_new(op, obj, detail=None):
    """Save something just made: its creator owns it, and History records it."""
    op.s.add(obj)
    op.own(obj)
    op.audit("create", obj, detail)
    return obj


def _diff(before, after):
    return {k: [before[k], after[k]] for k in before if before[k] != after[k]}


def _given(value):
    return value is not UNSET


# --------------------------------------------------------------------------
# hosts
# --------------------------------------------------------------------------

def create_host(op, hostname, display_name=None):
    op.need("create", "host")
    name = (hostname or "").strip().lower()
    if not HOSTNAME_RE.match(name):
        raise Invalid("Enter a host name or IP address.")
    if op.s.query(m.Host).filter_by(hostname=name).first():
        raise Invalid("%s is already in the inventory." % name)
    return add_new(op, m.Host(hostname=name, display_name=(display_name or "").strip() or None, source="manual"))


def update_host(op, host, display_name=UNSET, display_url=UNSET, no_agent=UNSET, archives=UNSET):
    """Change what a person may set on a host.  `archives` is a list of Archive objects."""
    op.need("edit", "host", host)
    before = {"display_name": host.display_name, "display_url": host.display_url,
              "no_agent": host.no_agent, "archives": [a.name for a in host.archives]}
    if _given(display_name):
        host.display_name = (display_name or "").strip() or None
    if _given(display_url):
        host.display_url = (display_url or "").strip() or None
    if _given(no_agent):
        host.no_agent = bool(no_agent)
    if _given(archives):
        host.archives = list(archives or [])
    after = {"display_name": host.display_name, "display_url": host.display_url,
             "no_agent": host.no_agent, "archives": [a.name for a in host.archives]}
    changed = _diff(before, after)
    if changed:
        op.audit("edit", host, changed)
    return changed


def remove_host(op, host):
    op.need("delete", "host", host)
    return services.remove_host(op.s, host, op.actor)


def replace_host(op, old, new):
    """Put `new` wherever `old` is listed or excluded by name (a host that was renamed)."""
    if old.id == new.id:
        raise Invalid("Those are the same host.")
    usage = services.host_usage(op.s, old)
    for g in usage["direct"] + usage["excluded_from"]:
        op.need("members", "hostgroup", g)
    groups = []
    for g in usage["direct"]:
        g.members.remove(old)
        if new not in g.members:
            g.members.append(new)
        if new in g.excludes:
            g.excludes.remove(new)
        groups.append(g.name)
    for g in usage["excluded_from"]:
        g.excludes.remove(old)
        if new not in g.excludes and new not in g.members:
            g.excludes.append(new)
    detail = {"with": new.hostname, "groups": groups, "excluded_in": [g.name for g in usage["excluded_from"]],
              "by_rule_unchanged": [g.name for g in usage["by_rule"]]}
    op.audit("replace", old, detail)
    return detail


# --------------------------------------------------------------------------
# host groups
# --------------------------------------------------------------------------

def _check_rule(rule):
    if rule in (None, {}):
        return None, []
    if not isinstance(rule, dict) or not isinstance(rule.get("conditions"), list):
        return rule, ["a rule is {\"match\": \"all\" or \"any\", \"conditions\": [{\"field\", \"op\", \"value\"}]}"]
    conditions = [c for c in rule["conditions"] if isinstance(c, dict) and str(c.get("value", "")).strip()]
    if not conditions:
        return None, []
    rule = {"match": "any" if rule.get("match") == "any" else "all",
            "conditions": [{"field": c.get("field"), "op": c.get("op") or "is", "value": str(c["value"]).strip()}
                           for c in conditions]}
    return rule, services.validate_rule(rule)


def _check_intended(intended_test):
    if intended_test and not specforms.known("tests", intended_test):
        raise Invalid("Unknown test type %r." % intended_test)
    return intended_test or None


def create_group(op, name, description="", intended_test=None, rule=None):
    op.need("create", "hostgroup")
    name = (name or "").strip()
    if not name:
        raise Invalid("Give the group a name.")
    if not op.unique(m.HostGroup, name):
        raise Invalid("There is already a host group called “%s”." % name)
    rule, errors = _check_rule(rule)
    if errors:
        raise Invalid(errors)
    return add_new(op, m.HostGroup(name=name, description=(description or "").strip(),
                                   intended_test=_check_intended(intended_test), rule=rule),
                   {"rule": rule} if rule else None)


def update_group(op, group, name=UNSET, description=UNSET, intended_test=UNSET, rule=UNSET):
    """Returns (hosts before, hosts after, what changed)."""
    op.need("edit", "hostgroup", group)
    errors = []
    new_name = group.name if not _given(name) else (name or "").strip()
    new_rule = group.rule
    if _given(rule):
        new_rule, errors = _check_rule(rule)
    if not new_name:
        errors.append("the group needs a name")
    elif not op.unique(m.HostGroup, new_name, group.id):
        errors.append("another host group is already called “%s”" % new_name)
    if errors:
        raise Invalid(errors)
    before = len(services.Membership(op.s).of(group))
    changed = {}
    if group.rule != new_rule:
        changed["rule"] = [group.rule, new_rule]
    if group.name != new_name:
        changed["name"] = [group.name, new_name]
    group.name, group.rule = new_name, new_rule
    if _given(description):
        group.description = (description or "").strip()
    if _given(intended_test):
        group.intended_test = _check_intended(intended_test)
    op.s.flush()
    after = len(services.Membership(op.s).of(group))
    op.audit("edit", group, changed)
    return before, after, changed


def add_members(op, group, hosts):
    """Add hosts by name (they come off the exclusion list too).  Returns the names added."""
    op.need("members", "hostgroup", group)
    added = []
    for h in hosts:
        if h in group.excludes:
            group.excludes.remove(h)
        if h not in group.members:
            group.members.append(h)
            added.append(h.hostname)
    if added:
        op.audit("add-host", group, {"hosts": added} if len(added) > 1 else {"host": added[0]})
    return added


def remove_members(op, group, hosts, exclude=False):
    """Take listed hosts out; with `exclude`, exclude those that come from a rule or an included group.

    Returns {"removed", "excluded", "not_removed"}."""
    op.need("members", "hostgroup", group)
    effective = {h.id for h in services.Membership(op.s).of(group)}
    out = {"removed": [], "excluded": [], "not_removed": []}
    for h in hosts:
        if h in group.members:
            group.members.remove(h)
            out["removed"].append(h.hostname)
        elif h.id in effective and exclude:
            group.excludes.append(h)
            out["excluded"].append(h.hostname)
        elif h.id in effective:
            out["not_removed"].append(h.hostname + " (comes from a rule or an included group: exclude it instead)")
        else:
            out["not_removed"].append(h.hostname)
    for key, action in (("removed", "remove-host"), ("excluded", "exclude-host")):
        if out[key]:
            op.audit(action, group, {"hosts": out[key]} if len(out[key]) > 1 else {"host": out[key][0]})
    return out


def unexclude_members(op, group, hosts):
    op.need("members", "hostgroup", group)
    back = [h.hostname for h in hosts if h in group.excludes]
    for h in hosts:
        if h in group.excludes:
            group.excludes.remove(h)
    if back:
        op.audit("unexclude-host", group, {"hosts": back} if len(back) > 1 else {"host": back[0]})
    return back


def include_group(op, group, child):
    op.need("edit", "hostgroup", group)
    if services.would_loop(group, child):
        raise Invalid("“%s” already contains “%s”, so including it would make a loop." % (child.name, group.name))
    if child in group.includes:
        return False
    group.includes.append(child)
    op.audit("include-group", group, {"group": child.name})
    return True


def uninclude_group(op, group, child):
    op.need("edit", "hostgroup", group)
    if child not in group.includes:
        return False
    group.includes.remove(child)
    op.audit("uninclude-group", group, {"group": child.name})
    return True


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------

def apply_test(op, test, name, description, spec, tools, repeat, slip=None, validate=True):
    """Put values into `test` and return the problems (empty when it may be saved).

    `repeat` is a duration (6h, PT6H) or None/"continuous"; `slip` (the start window)
    defaults to half the repeat interval.  The spec is checked against pScheduler's
    schema only when everything else is right and `validate` is set."""
    errors = []
    test.name = (name or "").strip()
    test.description = (description or "").strip()
    if not test.name:
        errors.append("Give the test a name.")
    elif not op.unique(m.Test, test.name, test.id):
        errors.append("Another test is already called “%s”." % test.name)
    spec = dict(spec or {})
    for k in specforms.PARTICIPANT_FIELDS:
        spec.pop(k, None)
    test.spec = spec
    test.tools = [t for t in (tools or []) if t]
    test.repeat = test.slip = None
    if repeat is not None and str(repeat).strip().lower() != "continuous":
        try:
            test.repeat = specforms.normalize_duration(str(repeat))
        except ValueError:
            errors.append("“Repeat every” needs a duration such as 6h, 30m or PT6H.")
        if (slip or "").strip():
            try:
                test.slip = specforms.normalize_duration(slip)
            except ValueError:
                errors.append("“Start window” needs a duration such as 3h or PT3H.")
        elif test.repeat:
            test.slip = specforms.seconds_to_iso(specforms.iso_to_seconds(test.repeat) / 2)
    test.sliprand = True
    if validate and not errors:
        errors += specforms.validate("tests", test.type, spec)
        errors += testinfo.problems(test.type, spec, test.tools)
    return errors


def create_test(op, name, test_type, spec=None, tools=None, repeat="PT6H", slip=None, description=""):
    op.need("create", "test")
    if not specforms.known("tests", test_type):
        raise Invalid("Unknown test type %r." % test_type)
    test = m.Test(name="", type=test_type, spec={}, tools=[])
    errors = apply_test(op, test, name, description, spec, tools, repeat, slip)
    if errors:
        raise Invalid(errors)
    return add_new(op, test)


def update_test(op, test, name=UNSET, description=UNSET, options=UNSET, replace_options=False, tools=UNSET,
                repeat=UNSET, slip=UNSET):
    """Change a test.  `options` are merged into its spec (None removes one) unless replace_options."""
    op.need("edit", "test", test)
    before = {"spec": dict(test.spec or {}), "repeat": test.repeat, "slip": test.slip,
              "tools": list(test.tools or []), "name": test.name, "description": test.description}
    spec = dict(test.spec or {})
    if _given(options):
        if not isinstance(options, dict):
            raise Invalid("options must be an object of option names and values (null removes one).")
        bad = [k for k in options if k in specforms.PARTICIPANT_FIELDS]
        if bad:
            raise Invalid("%s set per task from the host groups, not in the test." % ", ".join(bad))
        if replace_options:
            spec = {}
        for k, v in options.items():
            if v is None:
                spec.pop(k, None)
            else:
                spec[k] = v
    new_repeat = test.repeat if not _given(repeat) else repeat
    new_slip = (test.slip if not _given(repeat) else None) if not _given(slip) else slip
    errors = apply_test(op, test, test.name if not _given(name) else name,
                        test.description if not _given(description) else description, spec,
                        test.tools if not _given(tools) else tools, new_repeat or None, new_slip)
    if errors:
        raise Invalid(errors)
    after = {"spec": test.spec, "repeat": test.repeat, "slip": test.slip, "tools": test.tools,
             "name": test.name, "description": test.description}
    changed = _diff(before, after)
    if changed:
        op.audit("edit", test, changed)
    return changed


# --------------------------------------------------------------------------
# archives
# --------------------------------------------------------------------------

def apply_archive(op, archive, name, description, archiver, data, top=None, validate=True):
    """Put values into `archive`; return the problems.  `top` holds archive-level settings (ttl, ...)."""
    errors = []
    archive.name = (name or "").strip()
    archive.description = (description or "").strip()
    if not archive.name:
        errors.append("Give the archive a name.")
    elif not op.unique(m.Archive, archive.name, archive.id):
        errors.append("Another archive is already called “%s”." % archive.name)
    if not isinstance(data, dict):
        errors.append("The archiver settings must be an object.")
        data = {}
    definition = {"archiver": archiver, "data": dict(data)}
    definition.update({k: v for k, v in (top or {}).items() if k not in ("archiver", "data")})
    archive.definition = definition
    if validate and not errors:
        errors += specforms.validate("archivers", archiver, data)
    return errors


def create_archive(op, name, archiver, data, top=None, description=""):
    op.need("create", "archive")
    if not specforms.known("archivers", archiver):
        raise Invalid("Unknown archiver %r; known: %s." % (archiver, ", ".join(specforms.available("archivers"))))
    archive = m.Archive(name="", definition={"archiver": archiver, "data": {}})
    errors = apply_archive(op, archive, name, description, archiver, data, top)
    if errors:
        raise Invalid(errors)
    return add_new(op, archive)


def update_archive(op, archive, name=UNSET, description=UNSET, data=UNSET, top=UNSET):
    """`data` and `top` are merged into the current settings (None removes a setting)."""
    op.need("edit", "archive", archive)
    before = json.loads(json.dumps(archive.definition))
    old_name, old_description = archive.name, archive.description
    cur = archive.definition or {}
    new_data = dict(cur.get("data") or {})
    new_top = {k: v for k, v in cur.items() if k not in ("archiver", "data")}
    for given, target in ((data, new_data), (top, new_top)):
        if _given(given):
            if not isinstance(given, dict):
                raise Invalid("Settings must be an object of names and values (null removes one).")
            for k, v in given.items():
                if v is None:
                    target.pop(k, None)
                else:
                    target[k] = v
    errors = apply_archive(op, archive, archive.name if not _given(name) else name,
                           archive.description if not _given(description) else description,
                           cur.get("archiver"), new_data, new_top)
    if errors:
        raise Invalid(errors)
    changed = sorted(_changed_keys(before, archive.definition))
    detail = {"settings changed": changed} if changed else {}
    if archive.name != old_name:
        detail["name"] = [old_name, archive.name]
    if (archive.description or "") != (old_description or ""):
        detail["description"] = "changed"
    if detail:
        op.audit("edit", archive, detail)
    return changed + [k for k in ("name", "description") if k in detail]


def _changed_keys(a, b):
    a, b = a or {}, b or {}
    keys = {k for k in set(a) | set(b) if k != "data" and a.get(k) != b.get(k)}
    da, dbb = a.get("data") or {}, b.get("data") or {}
    keys |= {"data." + k for k in set(da) | set(dbb) if da.get(k) != dbb.get(k)}
    return keys


# --------------------------------------------------------------------------
# meshes and tasks
# --------------------------------------------------------------------------

def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def apply_mesh(op, mesh, name, slug, description, dashboard, archives):
    errors = []
    mesh.name = (name or "").strip()
    mesh.description = (description or "").strip()
    mesh.dashboard = (dashboard or "").strip()
    slug = (slug or "").strip() or slugify(mesh.name)
    if not mesh.name:
        errors.append("Give the mesh a name.")
    if not SLUG_RE.match(slug or ""):
        errors.append("The address may only contain letters, digits, dots, dashes and underscores.")
    elif op.s.query(m.Mesh).filter(m.Mesh.slug == slug, m.Mesh.id != (mesh.id or 0)).first():
        errors.append("Another mesh is already published at “%s”." % slug)
    mesh.slug = slug
    mesh.archives = list(archives or [])
    return errors


def create_mesh(op, name, slug=None, description="", dashboard="", archives=()):
    op.need("create", "mesh")
    mesh = m.Mesh(name="", slug="", description="", dashboard="")
    with op.s.no_autoflush:
        errors = apply_mesh(op, mesh, name, slug, description, dashboard, archives)
    if errors:
        raise Invalid(errors)
    return add_new(op, mesh)


def update_mesh(op, mesh, name=UNSET, slug=UNSET, description=UNSET, dashboard=UNSET, archives=UNSET):
    op.need("edit", "mesh", mesh)
    old = {"name": mesh.name, "address": mesh.slug, "description": mesh.description, "dashboard": mesh.dashboard,
           "archives": [a.name for a in mesh.archives]}
    with op.s.no_autoflush:
        errors = apply_mesh(op, mesh, mesh.name if not _given(name) else name,
                            mesh.slug if not _given(slug) else slug,
                            mesh.description if not _given(description) else description,
                            mesh.dashboard if not _given(dashboard) else dashboard,
                            mesh.archives if not _given(archives) else archives)
    if errors:
        raise Invalid(errors)
    new = {"name": mesh.name, "address": mesh.slug, "description": mesh.description, "dashboard": mesh.dashboard,
           "archives": [a.name for a in mesh.archives]}
    changed = _diff(old, new)
    op.audit("edit", mesh, {"address": changed["address"]} if "address" in changed else (changed or None))
    return changed


def find_task(mesh, name):
    found = [t for t in mesh.tasks if t.name.lower() == str(name or "").strip().lower()]
    if len(found) != 1:
        raise Invalid("Mesh %s has no task %r; its tasks: %s" % (mesh.slug, name,
                                                                ", ".join(t.name for t in mesh.tasks) or "none"))
    return found[0]


def save_task(op, mesh, task, name, test, group_a, group_b=None, topology=None, enabled=True):
    """Add a task (task None) or change one.  Two groups make a disjoint task unless topology says otherwise."""
    op.need("edit", "mesh", mesh)
    name = (name or "").strip()
    topology = topology or ("disjoint" if group_b is not None else "mesh")
    topology = "disjoint" if topology == "disjoint" else "mesh"
    errors = []
    if not name:
        errors.append("Give the task a name.")
    elif any(t.name == name and t is not task for t in mesh.tasks):
        errors.append("This mesh already has a task called “%s”." % name)
    if test is None:
        errors.append("Choose a test.")
    elif testinfo.addressing(test.type) == "none":
        errors.append("%s tests are not addressed by host, so they cannot be used in a task." % testinfo.title(test.type))
    elif testinfo.addressing(test.type) == "each" and topology == "disjoint":
        topology, group_b = "mesh", None        # each host runs it on its own: one group is all it needs
    if group_a is None:
        errors.append("Choose a host group.")
    if topology == "disjoint" and group_b is None:
        errors.append("A two-group task needs a second host group.")
    if errors:
        raise Invalid(errors)
    before = None if task is None else {"test": task.test.name, "a": task.group_a.name,
                                        "b": task.group_b.name if task.group_b else None,
                                        "topology": task.topology, "name": task.name}
    if task is None:
        task = m.MeshTask()
        task.position = max([t.position for t in mesh.tasks] + [-1]) + 1
        mesh.tasks.append(task)
    task.name, task.test, task.topology = name, test, topology
    task.group_a, task.group_b = group_a, group_b if topology == "disjoint" else None
    task.enabled = bool(enabled)
    after = {"test": test.name, "a": group_a.name, "b": task.group_b.name if task.group_b else None,
             "topology": topology, "name": name}
    op.audit("edit-task" if before else "add-task", mesh, {"task": name, "before": before, "after": after})
    return task


def set_task_enabled(op, mesh, task, enabled):
    op.need("edit", "mesh", mesh)
    if task.enabled == bool(enabled):
        return False
    task.enabled = bool(enabled)
    op.audit("enable-task" if task.enabled else "disable-task", mesh, {"task": task.name})
    return True


def delete_task(op, mesh, task):
    op.need("edit", "mesh", mesh)
    name = task.name
    mesh.tasks.remove(task)
    op.audit("delete-task", mesh, {"task": name})
    return name


def move_task(op, mesh, task, position):
    """Move a task to a position (0 = first) in its mesh."""
    op.need("edit", "mesh", mesh)
    ordered = [t for t in mesh.tasks if t is not task]
    position = max(0, min(int(position), len(ordered)))
    ordered.insert(position, task)
    for pos, t in enumerate(ordered):
        t.position = pos
    op.audit("move-task", mesh, {"task": task.name, "position": position})
    return position


# --------------------------------------------------------------------------
# delete, clone, replace (groups, tests, archives, meshes)
# --------------------------------------------------------------------------

KINDS = {"hostgroup": m.HostGroup, "test": m.Test, "archive": m.Archive, "mesh": m.Mesh}


def delete_item(op, obj):
    """Delete a group, test, archive or mesh if nothing uses it.  Raises Invalid with what blocks it."""
    op.need("delete", obj.object_type, obj)
    blockers = services.delete_object(op.s, obj, op.actor)
    if blockers:
        raise Invalid("“%s” is still in use, so it was not deleted: %s." % (
            obj.label, "; ".join(blockers[:6]) + (" …" if len(blockers) > 6 else "")))


def clone_item(op, src, name=None):
    model = type(src)
    op.need("create", src.object_type)
    if name:
        name = name.strip()
        if not op.unique(model, name):
            raise Invalid("There is already one called “%s”." % name)
    else:
        name, n = src.name + " (copy)", 2
        while not op.unique(model, name):
            name, n = "%s (copy %d)" % (src.name, n), n + 1
    if model is m.HostGroup:
        new = m.HostGroup(name=name, description=src.description, intended_test=src.intended_test,
                          rule=src.rule, members=list(src.members), excludes=list(src.excludes),
                          includes=list(src.includes))
    elif model is m.Test:
        new = m.Test(name=name, description=src.description, type=src.type, spec=dict(src.spec or {}),
                     tools=list(src.tools or []), repeat=src.repeat, slip=src.slip, sliprand=src.sliprand)
    elif model is m.Archive:
        new = m.Archive(name=name, description=src.description, definition=json.loads(json.dumps(src.definition)))
    else:
        slug, k = src.slug + "-copy", 2
        while op.s.query(m.Mesh).filter_by(slug=slug).first():
            slug, k = "%s-copy-%d" % (src.slug, k), k + 1
        new = m.Mesh(name=name, slug=slug, description=src.description, archives=list(src.archives))
        # A copy starts with its tasks switched off so it publishes nothing by surprise.
        new.tasks = [m.MeshTask(position=t.position, name=t.name, topology=t.topology, test=t.test,
                                group_a=t.group_a, group_b=t.group_b, enabled=False) for t in src.tasks]
    op.s.add(new)
    op.own(new)
    op.audit("clone", new, {"from": src.name})
    return new


def replace_everywhere(op, old, new):
    """Point every task (tests, groups) or mesh and host (archives) that uses `old` at `new`."""
    if type(old) is not type(new) or not isinstance(old, (m.Test, m.HostGroup, m.Archive)):
        raise Invalid("Both must be tests, both host groups, or both archives.")
    if old.id == new.id:
        raise Invalid("Those are the same.")
    if isinstance(old, m.Archive):
        u = services.archive_usage(op.s, old)
        for x in u["meshes"]:
            op.need("edit", "mesh", x)
        for h in u["hosts"]:
            op.need("edit", "host", h)
    else:
        tasks = services.test_usage(op.s, old) if isinstance(old, m.Test) else services.tasks_using_group(op.s, old)
        for x in {t.mesh.id: t.mesh for t in tasks}.values():
            op.need("edit", "mesh", x)
    return services.replace_everywhere(op.s, old, new, op.actor)


# --------------------------------------------------------------------------
# access: grants and teams
# --------------------------------------------------------------------------

def grant_access(op, principal, role, scope_type, obj=None):
    if scope_type not in authz.SCOPES:
        raise Invalid("Access applies to: %s." % ", ".join(authz.SCOPES))
    if not (op.user.is_admin or (obj is not None and op.access.can("grant", scope_type, obj))):
        raise Denied("Only an owner of this item or a service administrator can change who has access"
                     + ("; access to every item of a kind is for administrators." if obj is None else "."))
    if role not in authz.roles_for(scope_type, obj is None):
        raise Invalid("Role %r does not apply here; choose one of: %s." % (
            role, ", ".join(authz.roles_for(scope_type, obj is None))))
    g = authz.grant(op.s, principal, role, scope_type, obj, by=op.user)
    target = obj.label if obj is not None else "all " + authz.SCOPES[scope_type].lower()
    who = getattr(principal, "label", None) or principal.name
    op.audit("grant", obj, {"to": who, "role": role, "scope": target},
             object_type=None if obj is not None else scope_type)
    return g


def revoke_access(op, grant):
    obj = op.s.get(m.SCOPE_MODELS[grant.scope_type], grant.scope_id) if grant.scope_id else None
    if not (op.user.is_admin or (obj is not None and op.access.can("grant", grant.scope_type, obj))):
        raise Denied("Only an owner of this item or a service administrator can change who has access.")
    op.audit("revoke", obj, {"role": grant.role, "principal": "%s:%s" % (grant.principal_type, grant.principal_id)},
             object_type=grant.scope_type)
    op.s.delete(grant)


def _account(user):
    return "%s (#%d, %s)" % (user.label, user.id, authz.sign_in_label(user))


def merge_accounts(op, source, target):
    """Move everything `source` has (access, teams, logins, tokens) to `target`; `source` is deleted.

    For one person with two accounts: typically an account from the previous
    PWA, or one tied to a sign-in method no longer offered, moved to the
    account they sign in with now.
    """
    op.need_admin("move access between accounts")
    if source is None or target is None or source.id == target.id:
        raise Invalid("Choose two different accounts.")
    if source.id == op.user.id:
        raise Invalid("You are signed in with %s, so it cannot be the one deleted. Move access the other way "
                      "(into this account), or ask another service administrator." % _account(source))
    label = _account(source)
    moved = authz.merge_users(op.s, source, target)
    op.audit("merge-user", object_type="user", label=target.label,
             detail={"from": label, "to": _account(target), "permissions": moved["permissions"],
                     "teams": moved["teams"], "logins": moved["logins"], "tokens": moved["tokens"],
                     "administrator": moved["administrator"]})
    return moved


def mark_not_same_person(op, a, b):
    op.need_admin("decide which accounts belong together")
    if a is None or b is None or a.id == b.id:
        raise Invalid("Choose two different accounts.")
    authz.mark_not_same(op.s, a, b)
    op.audit("not-same-person", object_type="user", label=a.label,
             detail={"accounts": [_account(a), _account(b)]})


def create_team(op, name, description=""):
    op.need_admin("create teams")
    name = (name or "").strip()
    if not name or op.s.query(m.Team).filter(func.lower(m.Team.name) == name.lower()).first():
        raise Invalid("Give the team a name that is not already used.")
    team = m.Team(name=name, description=(description or "").strip())
    op.s.add(team)
    op.s.flush()
    op.audit("create-team", object_type="team", label=name)
    return team


def _need_team_manager(op, team):
    if not op.access.can_manage_team(team):
        raise Denied("Only a manager of team “%s” or a service administrator can change its members." % team.name)


def _member(team, user):
    """The membership of `user` in `team`, including one added earlier in this request (not yet flushed)."""
    return next((tm for tm in team.members if tm.user is user or tm.user_id == user.id), None)


def add_team_member(op, team, user):
    _need_team_manager(op, team)
    if _member(team, user) is not None:
        return False
    team.members.append(m.TeamMember(user=user))
    op.audit("team-add", object_type="team", label=team.name, detail={"team": team.name, "user": user.label})
    return True


def remove_team_member(op, team, user):
    _need_team_manager(op, team)
    member = _member(team, user)
    if member is None:
        return False
    team.members.remove(member)
    op.audit("team-remove", object_type="team", label=team.name, detail={"team": team.name, "user": user.label})
    return True


def set_team_manager(op, team, user, manager):
    _need_team_manager(op, team)
    member = _member(team, user)
    if member is None:
        raise Invalid("%s is not a member of %s." % (user.label, team.name))
    if member.is_manager == bool(manager):
        return False
    member.is_manager = bool(manager)
    op.audit("team-manager", object_type="team", label=team.name, detail={"team": team.name, "user": user.label,
                                                                          "manager": member.is_manager})
    return True


def delete_team(op, team):
    op.need_admin("delete teams")
    op.s.query(m.Grant).filter_by(principal_type="team", principal_id=team.id).delete()
    name = team.name
    op.s.delete(team)
    op.audit("delete-team", object_type="team", label=name)
    return name


# --------------------------------------------------------------------------
# follow-up with sites
# --------------------------------------------------------------------------

def _wrote(user, created_by):
    """Was a follow-up entry recorded by this person (on the web or through MCP)?"""
    label = user.label
    return created_by == label or (created_by or "").startswith(label + " (via MCP")


def delete_site_contact(op, entry):
    if not (op.user.is_admin or _wrote(op.user, entry.created_by)):
        raise Denied("Only the person who recorded it or a service administrator can delete this entry.")
    site = entry.site
    followup.delete(op.s, op.actor, entry)
    return site
