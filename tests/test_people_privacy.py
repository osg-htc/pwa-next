"""People's accounts are shown only to service administrators and to the person."""
import json

from pwa import mcp, models as m


def _with_addresses(app, db):
    bob = db.get(m.User, app.ids["users"]["bob"])
    bob.email = "bob@example.org"
    bob.idp = "Example University"
    db.commit()
    return bob


def test_people_list_and_accounts_are_for_administrators(app, as_user, db):
    _with_addresses(app, db)
    alice, admin = as_user("alice"), as_user("admin")
    bob_id, alice_id = app.ids["users"]["bob"], app.ids["users"]["alice"]
    assert alice.get("/access").status_code == 403
    assert alice.get("/access/users/%d" % bob_id).status_code == 403
    assert alice.get("/access/users/%d" % alice_id).status_code == 200      # one's own page, for tokens
    assert admin.get("/access").status_code == 200
    assert b"bob@example.org" in admin.get("/access/users/%d" % bob_id).data
    # the navigation offers People to administrators only
    assert b'>People</a>' not in alice.get("/meshes").data
    assert b'>People</a>' in admin.get("/meshes").data


def test_picker_shows_no_addresses_to_others(app, as_user, db):
    _with_addresses(app, db)
    alice, admin = as_user("alice"), as_user("admin")
    page = alice.get("/suggest/principal?_q=bob").data.decode()
    assert "Bob" in page and "bob@example.org" not in page and "permission" not in page
    # part of an address finds nobody; the whole address finds the person
    assert "Bob" not in alice.get("/suggest/user?_q=example.org").data.decode()
    assert "Bob" in alice.get("/suggest/user?_q=bob@example.org").data.decode()
    assert "bob@example.org" in admin.get("/suggest/user?_q=example.org").data.decode()


def test_team_pages_and_history_details(app, as_user, db):
    _with_addresses(app, db)
    admin, alice = as_user("admin"), as_user("alice")
    admin.post("/access/teams", {"name": "Mesh admins"})
    team = db.query(m.Team).one()
    admin.post("/access/teams/%d" % team.id, {"action": "add", "user_id": app.ids["users"]["bob"]})
    page = alice.get("/access/teams/%d" % team.id).data.decode()
    assert "Bob" in page and "bob@example.org" not in page \
        and "/access/users/%d\"" % app.ids["users"]["bob"] not in page
    assert "bob@example.org" in admin.get("/access/teams/%d" % team.id).data.decode()
    # account changes keep their details (logins) for administrators
    db.add(m.AuditLog(actor="Ada Admin", action="link-login", object_type="user", object_label="Bob",
                      detail={"login": "bob@example.org"}))
    db.commit()
    assert "bob@example.org" not in alice.get("/audit").data.decode()
    assert "bob@example.org" in admin.get("/audit").data.decode()


def _call(app, login, tool, **args):
    srv = mcp.Server(app.extensions["pwa_session"], dict(app.config), login)
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    return r["result"]


def test_mcp_keeps_addresses_and_logins_to_administrators(app, db):
    _with_addresses(app, db)
    db.add(m.AuditLog(actor="Ada Admin", action="link-login", object_type="user", object_label="Bob",
                      detail={"login": "bob@example.org"}))
    db.commit()
    as_alice = json.dumps(_call(app, "u:alice", "history", limit=5))
    assert "bob@example.org" not in as_alice
    assert "bob@example.org" in json.dumps(_call(app, "u:admin", "history", limit=5))
    # a near miss is suggested by name, never by e-mail address
    miss = json.dumps(_call(app, "u:alice", "list_access", person="example.org"))
    assert "bob@example.org" not in miss
