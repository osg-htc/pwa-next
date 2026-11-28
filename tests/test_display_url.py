"""The display-url published for each host: the toolkit page only where there is one."""
from pwa import models as m, publish


def address_meta(db, **host):
    h = m.Host(hostname="ps.example.org", **host)
    db.add(h)
    db.flush()
    return publish.Builder(db).address(h)["_meta"]


def test_toolkits_and_unknown_bundles_link_to_the_toolkit_page(db):
    assert address_meta(db, info={"pshost-bundle": "perfsonar-toolkit"}) == \
        {"display-url": "https://ps.example.org/toolkit/"}


def test_hosts_with_no_bundle_keep_the_toolkit_link(db):
    assert address_meta(db, info={}) == {"display-url": "https://ps.example.org/toolkit/"}


def test_testpoints_get_no_link(db):
    # testpoints answer 404 on /toolkit/
    assert address_meta(db, info={"pshost-bundle": "perfsonar-testpoint"}, site="EXAMPLE") == \
        {"display-name": "EXAMPLE"}


def test_a_link_set_by_a_person_wins(db):
    assert address_meta(db, info={"pshost-bundle": "perfsonar-testpoint"},
                        display_url="https://ps.example.org/pscheduler/") == \
        {"display-url": "https://ps.example.org/pscheduler/"}


def test_the_host_page_shows_why_there_is_no_link(db):
    h = m.Host(hostname="tp.example.org", info={"pshost-bundle": "perfsonar-testpoint"})
    assert h.default_display_url is None and h.bundle == "perfsonar-testpoint"


def test_the_host_page_renders_for_testpoints_and_toolkits(app, as_user, db):
    tp = m.Host(hostname="tp.example.org", info={"pshost-bundle": "perfsonar-testpoint"})
    tk = m.Host(hostname="tk.example.org", info={"pshost-bundle": "perfsonar-toolkit"})
    db.add_all([tp, tk])
    db.commit()
    alice = as_user("alice")
    page = alice.get("/hosts/%d" % tp.id)
    assert page.status_code == 200 and b"none (this perfsonar-testpoint has no web page)" in page.data
    page = alice.get("/hosts/%d" % tk.id)
    assert page.status_code == 200 and b"https://tk.example.org/toolkit/" in page.data
