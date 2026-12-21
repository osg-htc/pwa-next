"""Who may do what.

Identity comes from the federation (CILogon, which also carries eduGAIN
identity providers); this module only decides what a signed-in person may
change.  The configuration is readable by any signed-in user, since the result
is published to the world anyway.  People's accounts (e-mail addresses, logins,
sign-in times) are shown only to service administrators and to the person.

A grant gives a *principal* (a person or a team) a *role* on a *scope*:

    scope      one object ("mesh #12") or every object of a kind ("all tests")
    role       owner        change it, delete it, decide who else has access
               editor       change it
               contributor  host groups only: add and remove hosts
               creator      kind-wide only: create new objects of that kind
                            (the creator becomes the owner of what they make)

Service administrators (User.is_admin) can do everything, including managing
people and teams.  A team manager can add and remove that team's members.
"""
import collections
import datetime
import re
import unicodedata

from . import models as m

SCOPES = {"host": "Hosts", "hostgroup": "Host groups", "test": "Tests",
          "archive": "Archives", "mesh": "Meshes"}

ROLES = {
    "owner": {"edit", "members", "delete", "grant"},
    "editor": {"edit", "members"},
    "contributor": {"members"},
    "creator": {"create"},
}
ROLE_HELP = {
    "owner": "change, delete, and manage access",
    "editor": "change",
    "contributor": "add and remove hosts",
    "creator": "create new ones",
}


def roles_for(scope_type, kind_wide):
    """Roles that make sense for a scope, most powerful first."""
    roles = ["owner", "editor"]
    if scope_type == "hostgroup":
        roles.append("contributor")
    if kind_wide:
        roles.append("creator")
    return roles


class Access:
    """The permissions of one user, loaded once per request."""

    def __init__(self, session, user):
        self.session, self.user = session, user
        self._grants = None

    def principals(self):
        if self.user is None:
            return []
        return [("user", self.user.id)] + [("team", tm.team_id) for tm in self.user.memberships]

    def grants(self):
        if self._grants is None:
            self._grants = []
            for ptype, pid in self.principals():
                self._grants += (self.session.query(m.Grant)
                                 .filter_by(principal_type=ptype, principal_id=pid).all())
        return self._grants

    def can(self, action, scope_type, obj=None):
        user = self.user
        if user is None or not user.active:
            return False
        if action == "view" or user.is_admin:
            return True
        for g in self.grants():
            if g.scope_type != scope_type:
                continue
            if g.scope_id is not None and (obj is None or g.scope_id != getattr(obj, "id", None)):
                continue
            allowed = ROLES.get(g.role, set())
            if action in allowed:
                return True
            # Owning every object of a kind includes creating more of them.
            if action == "create" and g.scope_id is None and g.role == "owner":
                return True
        return False

    def can_change_something(self):
        """A service administrator, or someone holding any grant (their own or a team's)."""
        user = self.user
        return bool(user is not None and user.active and (user.is_admin or self.grants()))

    def can_manage_team(self, team):
        if self.user is None:
            return False
        return self.user.is_admin or any(tm.team_id == team.id and tm.is_manager
                                         for tm in self.user.memberships)


def grant(session, principal, role, scope_type, obj=None, by=None):
    """Add a grant unless an identical one exists.  Returns the Grant."""
    ptype = "team" if isinstance(principal, m.Team) else "user"
    scope_id = getattr(obj, "id", None)
    existing = (session.query(m.Grant)
                .filter_by(principal_type=ptype, principal_id=principal.id, role=role,
                           scope_type=scope_type, scope_id=scope_id).one_or_none())
    if existing:
        return existing
    g = m.Grant(principal_type=ptype, principal_id=principal.id, role=role,
                scope_type=scope_type, scope_id=scope_id, created_by=getattr(by, "label", by))
    session.add(g)
    return g


def grants_on(session, scope_type, obj=None):
    """Grants that apply to an object: its own, then the kind-wide ones."""
    q = session.query(m.Grant).filter_by(scope_type=scope_type)
    rows = [g for g in q if g.scope_id is None or (obj is not None and g.scope_id == obj.id)]
    users = {u.id: u for u in session.query(m.User)}
    teams = {t.id: t for t in session.query(m.Team)}
    out = []
    for g in sorted(rows, key=lambda g: (g.scope_id is None, g.role, g.principal_type)):
        p = (teams if g.principal_type == "team" else users).get(g.principal_id)
        if p is not None:
            out.append((g, p))
    return out


def merge_users(session, source, target):
    """Move one account's access, teams, logins and tokens to another, then delete it.

    Returns what moved, for History.
    """
    moved = {"permissions": 0, "teams": [], "logins": [], "tokens": 0,
             "administrator": bool(source.is_admin and not target.is_admin)}
    for g in session.query(m.Grant).filter_by(principal_type="user", principal_id=source.id).all():
        scope = None
        if g.scope_id is not None:
            scope = session.get(m.SCOPE_MODELS[g.scope_type], g.scope_id)
        if g.scope_id is None or scope is not None:
            grant(session, target, g.role, g.scope_type, scope, by="merge")
            moved["permissions"] += 1
        session.delete(g)
    have = {tm.team_id for tm in target.memberships}
    for tm in list(source.memberships):
        if tm.team_id not in have:
            target.memberships.append(m.TeamMember(team_id=tm.team_id, is_manager=tm.is_manager))
            moved["teams"].append(tm.team.name)
    # Tokens are the person's: without this the database would delete them with the account.
    for tok in session.query(m.ApiToken).filter_by(user_id=source.id).all():
        tok.user_id = target.id
        moved["tokens"] += 1
    target.is_admin = target.is_admin or source.is_admin
    if source.last_login and (target.last_login is None or source.last_login > target.last_login):
        target.last_login = source.last_login
    # Logins that led to the absorbed account now lead to the target.
    subjects = [(i.subject, i.idp) for i in source.identities]
    if not source.is_placeholder:
        subjects.insert(0, (source.subject, source.idp))
    moved["logins"] = [s for s, _ in subjects]
    if target.is_placeholder and subjects:
        # The target was only a placeholder: it takes over the real login.
        (target.subject, target.idp), subjects = subjects[0], subjects[1:]
        target.name, target.email = target.name or source.name, target.email or source.email
    session.flush()
    session.delete(source)
    session.flush()
    for subject, idp in subjects:
        session.add(m.UserIdentity(subject=subject, user_id=target.id, idp=idp))
    return moved


def _principal_active(session, ptype, pid):
    if ptype == "user":
        u = session.get(m.User, pid)
        return u is not None and u.active
    t = session.get(m.Team, pid)
    return t is not None and any(tm.user.active for tm in t.members)


def only_changer_of(session, user):
    """[(grant, object)] for items that nobody but this person can change.

    Service administrators can always change everything, so these are the items
    that would be left to administrators alone if the person went away.
    """
    out, seen = [], set()
    for mine in session.query(m.Grant).filter_by(principal_type="user", principal_id=user.id):
        abilities = ROLES.get(mine.role, set()) - {"create"}
        if mine.scope_id is None or not abilities:
            continue
        obj = session.get(m.SCOPE_MODELS[mine.scope_type], mine.scope_id)
        if obj is None or (mine.scope_type, obj.id) in seen:
            continue
        others = [g for g, _ in grants_on(session, mine.scope_type, obj)
                  if not (g.principal_type == "user" and g.principal_id == user.id)
                  and ROLES.get(g.role, set()) & abilities
                  and _principal_active(session, g.principal_type, g.principal_id)]
        if not others:
            seen.add((mine.scope_type, obj.id))
            out.append((mine, obj))
    out.sort(key=lambda x: (x[0].scope_type, x[1].label))
    return out


def delete_user(session, user):
    """Remove an account, its permissions, logins and team memberships.

    The history keeps its entries: they name people, they do not point at accounts.
    Returns the number of permissions removed.
    """
    n = (session.query(m.Grant).filter_by(principal_type="user", principal_id=user.id)
         .delete(synchronize_session=False))
    session.delete(user)          # identities and team memberships go with it (cascade)
    session.flush()
    return n


# --------------------------------------------------------------------------
# Telling accounts apart, and finding the ones that belong to one person
# --------------------------------------------------------------------------

NOT_SAME_KEY = "people.not-same-person"      # m.Setting: [[id, id], ...] an administrator said are different

Match = collections.namedtuple("Match", "keep absorb reason")
Match.__doc__ = """Two accounts that look like one person's.

keep    the account the person signs in with now (never an imported placeholder)
absorb  the other account, which holds access; merging moves that access to `keep`
reason  "e-mail" (same address) or "name" (same name, different or missing address)
"""


def normal_name(text):
    """A name for comparing: no accents, case or punctuation (“Babík, M.” ~ “babik m”)."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", t).split())


def normal_email(text):
    return (text or "").strip().lower()


def holdings(session):
    """{user id: {"permissions": n, "teams": n, "tokens": n}} for every account that has any."""
    out = collections.defaultdict(lambda: {"permissions": 0, "teams": 0, "tokens": 0})
    for (uid,) in session.query(m.Grant.principal_id).filter(m.Grant.principal_type == "user"):
        out[uid]["permissions"] += 1
    for (uid,) in session.query(m.TeamMember.user_id):
        out[uid]["teams"] += 1
    for tok in session.query(m.ApiToken):
        if tok.active:
            out[tok.user_id]["tokens"] += 1
    return out


def sign_in_label(user):
    if user.is_placeholder:
        return "imported from the previous PWA, no login"
    return user.idp or "unknown"


def describe_account(session, user, held=None):
    """What an administrator needs to tell two accounts apart."""
    held = (held if held is not None else holdings(session)).get(user.id) or {}
    return {"id": user.id, "name": user.name, "email": user.email, "signs_in_through": sign_in_label(user),
            "logins": ([] if user.is_placeholder else [user.subject]) + [i.subject for i in user.identities],
            "permissions": held.get("permissions", 0), "administrator": bool(user.is_admin),
            "teams": sorted(tm.team.name for tm in user.memberships),
            "tokens": held.get("tokens", 0), "active": bool(user.active),
            "created": user.created, "last_login": user.last_login}


def _holds_something(user, held):
    h = held.get(user.id) or {}
    return bool(user.is_admin or h.get("permissions") or h.get("teams") or h.get("tokens"))


def not_same_pairs(session):
    row = session.get(m.Setting, NOT_SAME_KEY)
    return {frozenset(p) for p in ((row.value if row else None) or []) if len(p) == 2}


def mark_not_same(session, a, b):
    """Record that two accounts belong to different people, so they are not proposed again."""
    pairs = not_same_pairs(session) | {frozenset((a.id, b.id))}
    row = session.get(m.Setting, NOT_SAME_KEY) or m.Setting(key=NOT_SAME_KEY)
    row.value = sorted(sorted(p) for p in pairs)
    session.add(row)


def link_candidates(session, user=None):
    """[Match] accounts that look like the same person's, most certain first.

    A pair is proposed when an account someone signs in with shares an e-mail
    address or a name with another account that holds access: an account
    imported from the previous PWA, one tied to a sign-in method that is no
    longer offered (a password, say), or one from another identity provider.
    The account signed in with most recently keeps everything.

    These are only proposals.  An identity provider asserts the address, and a
    careless or hostile one could assert someone else's, so an administrator
    confirms each link instead of it happening by itself.  With `user`, only
    the pairs that include that account.
    """
    users = session.query(m.User).filter(m.User.active.is_(True)).order_by(m.User.id).all()
    held = holdings(session)
    skip = not_same_pairs(session)
    by_email, by_name = collections.defaultdict(list), collections.defaultdict(list)
    for u in users:
        if normal_email(u.email):
            by_email[normal_email(u.email)].append(u)
        if normal_name(u.name):
            by_name[normal_name(u.name)].append(u)
    never = datetime.datetime.min
    out, seen = [], set()
    for u in users:
        if u.is_placeholder:
            continue
        found = [(p, "e-mail") for p in by_email.get(normal_email(u.email), [])] + \
                [(p, "name") for p in by_name.get(normal_name(u.name), [])]
        for p, reason in found:
            pair = frozenset((u.id, p.id))
            if p.id == u.id or pair in seen or pair in skip or not _holds_something(p, held):
                continue
            if not p.is_placeholder and ((p.last_login or never), p.id) > ((u.last_login or never), u.id):
                continue                       # p is the more recent login: the pair is proposed from its side
            seen.add(pair)
            out.append(Match(u, p, reason))
    if user is not None:
        out = [x for x in out if user.id in (x.keep.id, x.absorb.id)]
    out.sort(key=lambda x: (x.reason != "e-mail", -((x.keep.last_login or never) - never).total_seconds()))
    return out
