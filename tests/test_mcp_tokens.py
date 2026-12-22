"""Personal access tokens, the MCP server over HTTP, the full set of change tools, and dry runs."""
import datetime
import json
import os
import re

import pytest

from pwa import mcp, models as m, tokens


def server(app, login="u:admin"):
    return mcp.Server(app.extensions["pwa_session"], dict(app.config), login, allow_changes=True)


def call(srv, _tool, **args):
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": _tool, "arguments": args}})
    assert "result" in r, r
    return r["result"]


def ok(srv, _tool, **args):
    res = call(srv, _tool, **args)
    assert res["isError"] is False, res["structuredContent"]
    return res["structuredContent"]


def err(srv, _tool, **args):
    res = call(srv, _tool, **args)
    assert res["isError"] is True, res["structuredContent"]
    return res["structuredContent"]["error"]


def make_token(app, name="alice", can_change=False, days=30, label="laptop"):
    s = app.extensions["pwa_session"]()
    tok, text = tokens.create(s, s.get(m.User, app.ids["users"][name]), label, can_change, days)
    s.commit()
    app.extensions["pwa_session"].remove()
    return text


def rpc(client, token, method, params=None, mid=1, headers=None):
    msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if mid is not None:
        msg["id"] = mid
    h = {"Authorization": "Bearer " + token} if token else {}
    h.update(headers or {})
    return client.post("/mcp", data=json.dumps(msg), content_type="application/json", headers=h)


def published(app, slug="demo"):
    with open(os.path.join(app.config["PUBLISH_DIR"], "config", slug), encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------
# tokens
# --------------------------------------------------------------------------

def test_tokens_are_stored_as_hashes_and_end(app, db):
    text = make_token(app)
    assert text.startswith("pwa_") and len(text) > 40
    row = db.query(m.ApiToken).one()
    assert text not in (row.token_hash, row.prefix) and text.startswith(row.prefix)
    assert tokens.verify(db, text).user.label == "Alice"
    assert tokens.verify(db, text + "x") is None and tokens.verify(db, "") is None and tokens.verify(db, None) is None
    row.expires = datetime.datetime.utcnow() - datetime.timedelta(seconds=1)
    db.commit()
    assert tokens.verify(db, text) is None                                   # expired
    text2 = make_token(app, label="second")
    tokens.revoke(db, db.query(m.ApiToken).filter_by(name="second").one(), db.get(m.User, app.ids["users"]["alice"]))
    db.commit()
    assert tokens.verify(db, text2) is None                                  # revoked
    assert {e.action for e in db.query(m.AuditLog)} >= {"create-token", "revoke-token"}
    assert text not in json.dumps([e.detail for e in db.query(m.AuditLog)])  # never in History
    alice = db.get(m.User, app.ids["users"]["alice"])
    alice.active = False
    db.commit()
    text3 = make_token(app, name="bob")
    assert tokens.verify(db, text3) is not None
    for bad in ("", " ", "x" * 121):
        with pytest.raises(tokens.TokenError):
            tokens.create(db, alice, bad)
    with pytest.raises(tokens.TokenError):
        tokens.create(db, db.get(m.User, app.ids["users"]["bob"]), "too long", days=400)


def test_people_make_and_revoke_their_own_tokens(app, as_user, db):
    alice, bob, admin = as_user("alice"), as_user("bob"), as_user("admin")
    page = alice.get("/access/users/%d" % app.ids["users"]["alice"]).get_data(as_text=True)
    assert "Make a token" in page
    r = alice.post("/access/users/%d" % app.ids["users"]["alice"],
                   {"action": "token-create", "name": "Claude on laptop", "days": "30", "can_change": "on"})
    assert r.status_code == 200
    page = r.get_data(as_text=True)
    text = re.search(r'<code class="token">(pwa_[^<]+)</code>', page).group(1)
    assert "claude mcp add --transport http" in page and "/mcp" in page
    assert tokens.verify(db, text).can_change is True
    assert text not in alice.get("/access/users/%d" % app.ids["users"]["alice"]).get_data(as_text=True)  # shown once
    # nobody makes a token for someone else, not even an administrator
    assert admin.post("/access/users/%d" % app.ids["users"]["alice"],
                      {"action": "token-create", "name": "x"}).status_code == 403
    tok_id = db.query(m.ApiToken).one().id
    # bob cannot see or revoke alice's tokens; the administrator can
    assert "Claude on laptop" not in bob.get("/access/users/%d" % app.ids["users"]["alice"]).get_data(as_text=True)
    assert bob.post("/access/users/%d" % app.ids["users"]["alice"],
                    {"action": "token-revoke", "token_id": tok_id}).status_code == 403
    assert "Claude on laptop" in admin.get("/access").get_data(as_text=True)
    assert "Claude on laptop" not in alice.get("/access").get_data(as_text=True)
    assert admin.post("/access/users/%d" % app.ids["users"]["alice"],
                      {"action": "token-revoke", "token_id": tok_id}).status_code == 302
    db.expire_all()
    assert tokens.verify(db, text) is None
    r = alice.post("/access/users/%d" % app.ids["users"]["alice"], {"action": "token-create", "name": ""})
    assert r.status_code == 302                                              # flashed: give it a name


# --------------------------------------------------------------------------
# HTTP transport
# --------------------------------------------------------------------------

def test_http_needs_a_token_and_follows_the_spec(app, as_user):
    c = app.test_client()
    r = rpc(c, None, "initialize")
    assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Bearer")
    r = rpc(c, "pwa_nonsense", "initialize")
    assert r.status_code == 401 and "invalid_token" in r.headers["WWW-Authenticate"]
    # a signed-in browser without a token gets nowhere either
    signed_in = as_user("admin").client
    assert rpc(signed_in, None, "tools/list").status_code == 401
    text = make_token(app)
    assert c.get("/mcp", headers={"Authorization": "Bearer " + text}).status_code == 405
    init = rpc(c, text, "initialize", {"protocolVersion": "2025-06-18"}).get_json()["result"]
    assert "Alice" in init["instructions"] and "Read-only" in init["instructions"]
    assert rpc(c, text, "notifications/initialized", mid=None).status_code == 202
    names = [t["name"] for t in rpc(c, text, "tools/list").get_json()["result"]["tools"]]
    assert "list_archives" in names and "create_mesh" not in names            # a read token: no change tools
    r = rpc(c, text, "tools/call", {"name": "mesh_info", "arguments": {"mesh": "demo"}})
    assert r.get_json()["result"]["structuredContent"]["mesh"] == "demo"
    r = c.post("/mcp", data="[]", content_type="application/json", headers={"Authorization": "Bearer " + text})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == -32600
    r = c.post("/mcp", data="{", content_type="application/json", headers={"Authorization": "Bearer " + text})
    assert r.get_json()["error"]["code"] == -32700
    assert rpc(c, text, "ping", headers={"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert rpc(c, text, "ping", headers={"MCP-Protocol-Version": "2025-06-18"}).status_code == 200
    assert rpc(c, text, "ping", headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert rpc(c, text, "ping", headers={"Origin": "http://localhost"}).status_code == 200   # this site's own pages
    app.config["MCP_ORIGINS"] = ("https://friend.example.org",)
    assert rpc(c, text, "ping", headers={"Origin": "https://friend.example.org"}).status_code == 200


def test_http_changes_act_within_the_owners_permissions(app, give, db):
    c = app.test_client()
    text = make_token(app, can_change=True, label="laptop")
    call_ = lambda name, **a: rpc(c, text, "tools/call", {"name": name, "arguments": a}).get_json()["result"]
    r = call_("add_hosts_to_group", group="Throughput hosts", hosts=["d.example.org"])
    assert r["isError"] and "may not" in r["structuredContent"]["error"]
    give("alice", "contributor", "hostgroup", app.ids["g1"])
    r = call_("add_hosts_to_group", group="Throughput hosts", hosts=["d.example.org"])
    assert r["structuredContent"]["added"] == ["d.example.org"]
    assert db.query(m.AuditLog).filter_by(action="add-host").one().actor == "Alice (via MCP token “laptop”)"
    assert "d.example.org" in published(app)
    assert call_("set_task_enabled", mesh="demo", task="Demo throughput", enabled=False)["isError"]


# --------------------------------------------------------------------------
# dry runs
# --------------------------------------------------------------------------

def test_dry_run_reports_and_changes_nothing(app, db):
    srv = server(app)
    before_file, before_log = published(app), db.query(m.AuditLog).count()
    r = ok(srv, "add_hosts_to_group", group="Throughput hosts", hosts=["d.example.org"], dry_run=True)
    assert r["dry_run"] is True and r["added"] == ["d.example.org"]
    assert r["would_publish"]["meshes_changed"] == ["demo"]
    assert "d.example.org" in r["would_publish"]["host_feeds_changed_first"]
    db.expire_all()
    assert "d.example.org" not in [h.hostname for h in db.get(m.HostGroup, app.ids["g1"]).members]
    assert db.query(m.AuditLog).count() == before_log and published(app) == before_file
    r = ok(srv, "create_mesh", name="Second mesh", dry_run=True)
    assert r["would_publish"]["meshes_added"] == ["second-mesh"]
    assert db.query(m.Mesh).count() == 1
    r = ok(srv, "remove_host_everywhere", host="a.example.org", dry_run=True)
    assert r["removed"]["groups"] == ["Throughput hosts"] and db.query(m.Host).filter_by(hostname="a.example.org").count()
    r = ok(srv, "set_task_enabled", mesh="demo", task="Demo throughput", enabled=False, dry_run=True)
    assert r["would_publish"]["meshes_changed"] == ["demo"]
    # every change tool takes dry_run; no read tool does
    tools = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    for t in tools:
        assert ("dry_run" in t["inputSchema"]["properties"]) == (not t["annotations"]["readOnlyHint"]), t["name"]


# --------------------------------------------------------------------------
# configuration tools
# --------------------------------------------------------------------------

def test_hosts_groups_and_tests(app, db):
    srv = server(app)
    ok(srv, "create_host", hostname="New.Example.org", display_name="New one")
    assert "already" in err(srv, "create_host", hostname="new.example.org")
    ok(srv, "update_host", host="new.example.org", display_url="https://new.example.org/toolkit",
       archives=["Central"])
    h = db.query(m.Host).filter_by(hostname="new.example.org").one()
    assert h.display_name == "New one" and [a.name for a in h.archives] == ["Central"]
    g = ok(srv, "create_group", name="Mixed", hosts=["a.example.org", "zzz.example.org"],
           rule={"match": "any", "conditions": [{"field": "site", "op": "is", "value": "Site C"}]})
    assert g["added"] == ["a.example.org"] and g["not_in_inventory"] == ["zzz.example.org"] and g["hosts"] == 2
    u = ok(srv, "update_group", group="Mixed", rule=None, description="now listed only")
    assert u["hosts_before"] == 2 and u["hosts_after"] == 1 and "rule" in u["changed"]
    assert ok(srv, "update_group", group="Mixed", description="now listed only")["changed"] == []
    ok(srv, "include_group", group="Mixed", included_group="Latency hosts")
    assert "loop" in err(srv, "include_group", group="Latency hosts", included_group="Mixed")
    r = ok(srv, "remove_hosts_from_group", group="Mixed", hosts=["c.example.org"], exclude=True)
    assert r["excluded"] == ["c.example.org"]
    assert ok(srv, "unexclude_hosts", group="Mixed", hosts=["c.example.org"])["no_longer_excluded"] == ["c.example.org"]
    assert ok(srv, "uninclude_group", group="Mixed", included_group="Latency hosts")["changed"] is True
    r = ok(srv, "replace_host", old_host="a.example.org", new_host="new.example.org")
    assert sorted(r["groups"]) == ["Mixed", "Throughput hosts"]
    assert "new.example.org" in published(app)
    t = ok(srv, "create_test", name="Hourly latency", test_type="latencybg", options={"packet-interval": 0.1},
           repeat="continuous")
    assert t["created"]["repeat"] == "continuous"
    assert "Not saved" in err(srv, "create_test", name="Broken", test_type="throughput", options={"duration": "soon"})
    assert err(srv, "create_test", name="X", test_type="nonsense")
    r = ok(srv, "update_test", test="Six-hour throughput", name="Four-hour throughput", repeat="4h",
           start_window="1h", tools=["iperf3", "iperf2"])
    assert r["repeat"] == "PT4H" and r["start_window"] == "PT1H" and set(r["changed"]) >= {"name", "repeat", "tools"}
    r = ok(srv, "update_test", test="Four-hour throughput", options={"duration": "PT20S"}, replace_options=True)
    assert r["options"] == {"duration": "PT20S"}
    assert "Nothing to change" in err(srv, "update_test", test="Four-hour throughput")


def test_archives_meshes_and_tasks(app, db):
    srv = server(app)
    a = ok(srv, "create_archive", name="Private ES", archiver="http",
           settings={"_url": "https://es.example.org/x", "op": "put",
                     "_headers": {"Authorization": "Basic c2VjcmV0", "content-type": "application/json"}},
           archive_options={"ttl": "P1D"})
    assert a["created"]["archive"] == "Private ES"
    info = ok(srv, "archive_info", archive="Private ES")
    assert info["settings"]["_headers"]["Authorization"] == "(hidden)" and "c2VjcmV0" not in json.dumps(info)
    assert info["archive_options"] == {"ttl": "P1D"}
    ok(srv, "update_archive", archive="Private ES", settings={"_headers": {"Authorization": "Basic bmV3"}})
    edit = db.query(m.AuditLog).filter_by(action="edit", object_type="archive").one()
    assert "bmV3" not in json.dumps(edit.detail) and edit.detail["settings changed"] == ["data._headers"]
    assert ok(srv, "update_archive", archive="Private ES", name="Private ES")["changed"] == []
    assert [x["archive"] for x in ok(srv, "list_archives")["archives"]] == ["Central", "Private ES"]
    x = ok(srv, "create_mesh", name="Latency mesh", archives=["Private ES"], dashboard="Latency")
    assert x["created"]["mesh"] == "latency-mesh"
    t = ok(srv, "add_task", mesh="latency-mesh", name="Loss", test="Six-hour throughput", group="Throughput hosts",
           second_group="Latency hosts")
    assert t["added"]["topology"] == "disjoint" and t["added"]["hosts"] == 3
    ok(srv, "add_task", mesh="latency-mesh", name="Second", test="Six-hour throughput", group="Latency hosts")
    r = ok(srv, "move_task", mesh="latency-mesh", task="Second", position=1)
    assert r["order"] == ["Second", "Loss"]
    r = ok(srv, "update_task", mesh="latency-mesh", task="Loss", second_group=None, name="Loss, one group")
    assert r["task"]["topology"] == "mesh" and r["task"]["task"] == "Loss, one group"
    assert not r["published"]["not_published"], r["published"]
    assert "Loss, one group" in published(app, "latency-mesh")
    ok(srv, "update_task", mesh="latency-mesh", task="Loss, one group", enabled=False)
    assert "Loss, one group" not in published(app, "latency-mesh")
    ok(srv, "delete_task", mesh="latency-mesh", task="Second")
    assert [t["task"] for t in ok(srv, "mesh_info", mesh="latency-mesh")["tasks"]] == ["Loss, one group"]
    r = ok(srv, "update_mesh", mesh="latency-mesh", slug="lat", archives=["Central"])
    assert r["changed"]["address"] == ["latency-mesh", "lat"] and "lat" in os.listdir(
        os.path.join(app.config["PUBLISH_DIR"], "config"))
    c = ok(srv, "clone_item", kind="mesh", item="demo")
    assert c["copy"]["mesh"] == "demo-copy" and "disabled" in c["note"]
    assert not any(t["enabled"] for t in ok(srv, "mesh_info", mesh="demo-copy")["tasks"])
    assert "still in use" in err(srv, "delete_item", kind="archive", item="Central")
    ok(srv, "clone_item", kind="test", item="Six-hour throughput", name="Copy of six-hour")
    r = ok(srv, "replace_everywhere", kind="test", old="Six-hour throughput", new="Copy of six-hour")
    assert r["places"] == 3
    ok(srv, "delete_item", kind="test", item="Six-hour throughput")
    assert db.query(m.Test).filter_by(name="Six-hour throughput").count() == 0
    assert ok(srv, "republish")["published"]["files_written"] >= 0


# --------------------------------------------------------------------------
# access, teams, follow-up
# --------------------------------------------------------------------------

def test_access_and_teams(app, db, give):
    admin, alice = server(app), server(app, "u:alice")
    assert "may not" in err(alice, "create_group", name="Alice's")
    give("alice", "creator", "hostgroup")
    r = ok(alice, "create_group", name="Alice's", hosts=["a.example.org"])        # owns it, so may add hosts
    assert r["added"] == ["a.example.org"]
    assert any(x["who"] == "Alice" and x["role"] == "owner"
               for x in ok(alice, "list_access", kind="group", item="Alice's")["grants"])
    g = ok(alice, "grant_access", kind="group", item="Alice's", role="contributor", person="Bob")
    assert "only" in err(alice, "grant_access", kind="mesh", role="editor", person="Bob").lower()
    assert "Role" in err(alice, "grant_access", kind="group", item="Alice's", role="creator", person="Bob")
    ok(alice, "revoke_access", grant_id=g["grant_id"])
    assert not ok(alice, "list_access", person="Bob")["grants"]
    assert "administrator" in err(alice, "create_team", name="Ops")
    t = ok(admin, "create_team", name="Ops", members=["Bob"], managers=["Alice"])
    assert {x["who"]: x["manager"] for x in t["members"]} == {"Bob": False, "Alice": True}
    r = ok(alice, "change_team", team="Ops", remove=["Bob"], make_managers=["Ada Admin"])
    assert r["removed"] == ["Bob"] and r["added"] == ["Ada Admin"] and r["managers_now"] == ["Ada Admin"]
    ok(admin, "grant_access", kind="mesh", item="demo", role="editor", team="Ops")
    info = ok(alice, "team_info", team="Ops")
    assert info["access"][0]["item"] == "Demo mesh" and info["can_manage"] is True
    ok(alice, "set_task_enabled", mesh="demo", task="Demo throughput", enabled=False)   # through the team
    ok(admin, "revoke_access", kind="mesh", item="demo", role="editor", team="Ops")
    assert "There is no such grant" in err(admin, "revoke_access", kind="mesh", item="demo", role="editor", team="Ops")
    assert [x["team"] for x in ok(alice, "list_teams")["teams"]] == ["Ops"]
    ok(admin, "delete_team", team="Ops")
    assert db.query(m.Team).count() == 0
    assert {e.actor for e in db.query(m.AuditLog).filter(m.AuditLog.action.in_(("grant", "revoke")))} == \
        {"Alice (via MCP)", "Ada Admin (via MCP)"}


def test_site_follow_up_entries(app, db):
    admin = server(app)
    r = ok(admin, "record_site_contact", site="Site Q", status="asked", via="e-mail", note="first try")
    entry = r["recorded"]["entry_id"]
    assert "published" not in r
    assert "Only a service administrator" in err(server(app, "u:bob"), "delete_site_contact", entry_id=entry)
    assert ok(admin, "delete_site_contact", entry_id=entry)["site"] == "Site Q"
    assert db.query(m.SiteContact).count() == 0
    assert "No follow-up entry" in err(admin, "delete_site_contact", entry_id=entry)


def test_republish_needs_some_right_to_change(app, give):
    assert "Only people who can change" in err(server(app, "u:alice"), "republish")
    give("alice", "editor", "test", app.ids["test"])
    assert ok(server(app, "u:alice"), "republish")["published"]["files_written"] >= 0
