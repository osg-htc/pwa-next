"""One person, two accounts: finding them, telling them apart, and making them one."""
import datetime
import json

from pwa import authz, ops
from pwa import models as m
from pwa.mcp import Server

NOW = datetime.datetime.utcnow()


def _old_and_new(app, db, old_subject="mbabik@cern.ch", new_email="marian.babik@cern.ch"):
    """The production case: an administrator account tied to a password login that is no longer
    offered (with access), and the CILogon account the same person just signed in with (none)."""
    old = m.User(subject=old_subject, idp="password sign-in", name="Marian Babik", email="marian.babik@cern.ch",
                 is_admin=True, last_login=NOW - datetime.timedelta(days=7))
    new = m.User(subject="http://cilogon.org/serverA/users/7789776", idp="CERN", name="Marian Babik",
                 email=new_email, last_login=NOW)
    db.add_all([old, new])
    db.commit()
    authz.grant(db, old, "owner", "mesh", db.get(m.Mesh, app.ids["mesh"]))
    db.commit()
    old.uid, new.uid = old.id, new.id          # still readable after the row is gone
    return old, new


def test_an_old_non_placeholder_account_is_proposed_for_the_new_login(app, db):
    old, new = _old_and_new(app, db)
    found = authz.link_candidates(db)
    assert [(x.keep.id, x.absorb.id, x.reason) for x in found] == [(new.id, old.id, "e-mail")]
    assert [x.absorb.id for x in authz.link_candidates(db, new)] == [old.id]
    # an account that holds nothing is not worth proposing
    authz.merge_users(db, old, new)
    db.commit()
    assert authz.link_candidates(db) == []


def test_same_name_only_is_proposed_but_flagged(app, db, as_user):
    old, new = _old_and_new(app, db, new_email="mbabik@example.org")
    (x,) = authz.link_candidates(db)
    assert x.reason == "name" and x.keep.id == new.id
    page = as_user("admin").get("/").data
    assert b"same name only" in page
    # no one-click confirmation for a name-only match: review first
    assert b'data-confirm="Give Marian Babik' not in page
    assert b"/access/users/%d/merge?target_id=%d" % (old.id, new.id) in page
    # names compare without accents, case or punctuation
    assert authz.normal_name("Babík,  MARIAN.") == authz.normal_name("babik marian")


def test_picker_tells_same_named_accounts_apart(app, db, as_user):
    old, new = _old_and_new(app, db)
    html = as_user("admin").get("/suggest/user?_q=marian").data.decode()
    assert 'data-label="Marian Babik #%d"' % old.id in html and 'data-label="Marian Babik #%d"' % new.id in html
    assert "password sign-in · marian.babik@cern.ch · 1 permission · administrator" in html
    assert "CERN · marian.babik@cern.ch · 0 permissions · signed in just now" in html
    assert "#%d #%d" % (old.uid, old.uid) not in html
    # by account number, and leaving out the account the page is about
    assert html.count('class="pick"') == 2
    only = as_user("admin").get("/suggest/user?_q=%%23%d" % old.id).data.decode()
    assert only.count('class="pick"') == 1 and "#%d" % old.id in only
    assert as_user("admin").get("/suggest/user?_q=marian&not=%d" % old.id).data.decode().count('class="pick"') == 1
    # a unique name stays as it was
    alice = as_user("admin").get("/suggest/user?_q=alice").data.decode()
    assert 'data-label="Alice"' in alice and "#%d · unknown" % app.ids["users"]["alice"] in alice


def test_review_page_then_merge(app, db, as_user):
    old, new = _old_and_new(app, db)
    admin = as_user("admin")
    page = admin.get("/access/users/%d/merge?target_id=%d" % (old.id, new.id)).data.decode()
    assert "Moves from (deleted afterwards)" in page and "password sign-in" in page and "CERN" in page
    assert "Proposed because they have the same e-mail address" in page
    assert "usual direction" not in page
    swapped = admin.get("/access/users/%d/merge?target_id=%d" % (new.id, old.id)).data.decode()
    assert "usual direction is the other way" in swapped
    assert as_user("alice").get("/access/users/%d/merge?target_id=%d" % (old.id, new.id)).status_code == 403
    r = admin.post("/access/users/%d" % old.id, {"action": "merge", "target_id": new.id})
    assert r.status_code == 302 and r.headers["Location"].endswith("/access/users/%d" % new.id)
    db.expire_all()
    assert db.get(m.User, old.uid) is None
    kept = db.get(m.User, new.uid)
    assert kept.is_admin and db.get(m.UserIdentity, "mbabik@cern.ch").user_id == new.id
    entry = db.query(m.AuditLog).filter_by(action="merge-user").one()
    assert entry.detail["permissions"] == 1 and entry.detail["administrator"] is True
    assert entry.detail["from"].startswith("Marian Babik (#%d, password sign-in)" % old.uid)


def test_merge_keeps_tokens_and_refuses_deleting_yourself(app, db):
    from pwa import tokens
    old, new = _old_and_new(app, db)
    tok, _ = tokens.create(db, old, "laptop", False, tokens.DEFAULT_DAYS)
    db.commit()
    admin = db.get(m.User, app.ids["users"]["admin"])
    try:
        ops.merge_accounts(ops.Op(db, admin), admin, new)
        raise AssertionError("merged away the signed-in account")
    except ops.Invalid as e:
        assert "signed in with" in str(e)
    db.rollback()
    ops.merge_accounts(ops.Op(db, admin), old, new)
    db.commit()
    assert db.get(m.ApiToken, tok.id).user_id == new.id
    alice = db.get(m.User, app.ids["users"]["alice"])
    try:
        ops.merge_accounts(ops.Op(db, alice), new, alice)
        raise AssertionError("a non-administrator merged accounts")
    except ops.Denied:
        pass


def test_different_people_are_not_proposed_again(app, db, as_user):
    old, new = _old_and_new(app, db)
    page = as_user("admin").get("/access/users/%d" % new.id).data.decode()
    assert "Possibly the same person" in page and "keep #%d, move #%d into it" % (new.id, old.id) in page
    r = as_user("admin").post("/access/users/%d" % old.id, {"action": "not-same", "other_id": new.id,
                                                          "next": "/access/users/%d" % old.id})
    assert r.headers["Location"].endswith("/access/users/%d" % old.id)
    db.expire_all()
    assert authz.link_candidates(db) == []
    assert "Possibly the same person" not in as_user("admin").get("/access/users/%d" % new.id).data.decode()
    assert db.query(m.AuditLog).filter_by(action="not-same-person").count() == 1


def test_signed_in_without_access_is_told_whom_to_ask(app, db, as_user):
    db.add(m.User(subject="pwa:99", name="Someone Imported", email="else@example.org"))
    db.add(m.Setting(key="branding", value={"contact": "pwa-admins@example.org"}))
    db.commit()
    page = as_user("bob").get("/").data.decode()
    assert "under another e-mail address" in page and "mailto:pwa-admins@example.org" in page
    assert "#%d" % app.ids["users"]["bob"] in page


def _mcp(app, login, changes):
    s = Server(app.extensions["pwa_session"], app.config, login, changes)
    def call(name, **args):
        r = s.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return r["result"]["isError"], r["result"]["structuredContent"]
    return call


def test_mcp_matches_and_merge(app, db):
    old, new = _old_and_new(app, db)
    call = _mcp(app, "u:admin", True)
    err, out = call("account_matches")
    assert not err and out["matches"][0]["keep"]["id"] == new.id and out["matches"][0]["move_from"]["id"] == old.id
    json.dumps(out)
    # names are shared, so they are refused; numbers work
    err, out = call("merge_accounts", from_account="Marian Babik", to_account="#%d" % new.id)
    assert err and "use its id" in out["error"]
    o, n = old.uid, new.uid
    err, out = call("merge_accounts", from_account="#%d" % o, to_account=str(n), dry_run=True)
    assert not err and out["dry_run"] and out["moved"]["permissions"] == 1
    db.expire_all()
    assert db.get(m.User, o) is not None
    err, out = call("merge_accounts", from_account="#%d" % o, to_account=str(n))
    assert not err
    db.expire_all()
    assert db.get(m.User, o) is None and db.get(m.User, n).is_admin
    err, out = _mcp(app, "u:alice", False)("account_matches")
    assert err and "service administrator" in out["error"]
