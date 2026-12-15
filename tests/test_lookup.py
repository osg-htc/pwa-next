import datetime

from pwa import lookup, models as m, services


def svc(host_uri, locator, tests=("throughput", "rtt", "trace")):
    return {"type": ["service"], "service-type": ["pscheduler"], "service-host": [host_uri],
            "service-locator": [locator], "pscheduler-tests": list(tests)}


def host(uri, names, site="Site", communities=("WLCG",)):
    return {"type": ["host"], "uri": uri, "host-name": names, "location-sitename": [site],
            "group-communities": list(communities), "pshost-toolkitversion": ["5.2.6"],
            "host-administrators": [""], "location-city": ["Ann Arbor"]}


PTR = {"192.0.2.10": "node10.example.org", "192.0.2.20": "old-name.example.org"}
resolve = lambda addresses: {a: PTR[a] for a in addresses if a in PTR}
FWD = {"ps.example.cl": {"192.0.2.40"}, "hand.example.org": {"192.0.2.50"}, "taken.example.org": {"192.0.2.60"},
       "elsewhere.example.org": {"198.51.100.9"}}
forward = lambda names: {n: FWD[n] for n in names if n in FWD}


def test_names_prefer_what_the_host_advertises():
    s, h = svc("lookup/host/1", "https://ps.example.org/pscheduler"), host("lookup/host/1", ["192.0.2.10"])
    assert lookup.candidate_names(s, h, PTR) == ["ps.example.org", "node10.example.org", "192.0.2.10"]
    by_ip = svc("lookup/host/1", "https://192.0.2.10/pscheduler")
    assert lookup.candidate_names(by_ip, h, PTR)[0] == "node10.example.org"
    assert lookup.candidate_names(by_ip, None, {}) == ["192.0.2.10"]


def test_sync_creates_refreshes_and_keeps_existing_names(app, db):
    records = [
        svc("lookup/host/1", "https://new.example.org/pscheduler"),                    # brand new
        svc("lookup/host/2", "https://192.0.2.20/pscheduler", tests=("latencybg",)),   # known by its PTR name
        svc("lookup/host/3", "https://a.example.org/pscheduler", tests=("throughput", "dns")),
    ]
    hosts = [host("lookup/host/1", ["192.0.2.10"], site="New Site"),
             host("lookup/host/2", ["192.0.2.20"]),
             host("lookup/host/3", ["192.0.2.30", "a.example.org"], site="Renamed A", communities=("WLCG", "OSG"))]
    db.add(m.Host(hostname="old-name.example.org", source="manual"))
    db.commit()
    now = datetime.datetime(2026, 11, 20, 12, 0)
    summary = lookup.sync(db, records, hosts, now=now, resolve=resolve)
    assert summary["created"] == ["new.example.org"] and summary["adopted"] == ["old-name.example.org"]
    new = db.query(m.Host).filter_by(hostname="new.example.org").one()
    assert (new.site, new.source, new.last_seen, new.communities) == ("New Site", "lookup", now, ["WLCG"])
    assert new.info == {"pshost-toolkitversion": "5.2.6", "location-city": "Ann Arbor", "location-sitename": "New Site"}
    assert new.addresses == [{"address": "192.0.2.10", "family": 4}]
    a = db.query(m.Host).filter_by(hostname="a.example.org").one()
    assert a.site == "Renamed A" and a.capabilities == ["dns", "throughput"] and a.communities == ["OSG", "WLCG"]
    adopted = db.query(m.Host).filter_by(hostname="old-name.example.org").one()
    assert adopted.source == "lookup" and adopted.capabilities == ["latencybg"]
    # hosts the Lookup Service no longer lists are kept; they just stop being refreshed
    assert db.query(m.Host).filter_by(hostname="b.example.org").one().last_seen is None


def test_multi_homed_host_keeps_one_entry_per_interface(app, db):
    shared = host("lookup/host/9", ["192.0.2.10"])
    records = [svc("lookup/host/9", "https://ps-a.example.org/pscheduler"),
               svc("lookup/host/9", "https://ps-b.example.org/pscheduler")]
    summary = lookup.sync(db, records, [shared], resolve=resolve)
    assert summary["created"] == ["ps-a.example.org", "ps-b.example.org"]


def test_rule_based_group_picks_up_new_hosts_on_sync(app, db):
    group = m.HostGroup(name="All OSG throughput", rule={"match": "all", "conditions": [
        {"field": "communities", "op": "is", "value": "OSG"},
        {"field": "capabilities", "op": "is", "value": "throughput"}]})
    db.add(group)
    db.commit()
    assert [h.hostname for h in services.Membership(db).of(group)] == ["d.example.org"]
    lookup.sync(db, [svc("lookup/host/1", "https://new.example.org/pscheduler")],
                [host("lookup/host/1", ["192.0.2.10"], communities=("OSG",))], resolve=resolve)
    assert [h.hostname for h in services.Membership(db).of(group)] == ["d.example.org", "new.example.org"]


def test_dry_run_changes_nothing(app, db):
    before = db.query(m.Host).count()
    summary = lookup.sync(db, [svc("lookup/host/1", "https://new.example.org/pscheduler")], [], dry_run=True,
                          resolve=resolve)
    assert summary["created"] == ["new.example.org"] and db.query(m.Host).count() == before


def test_host_first_seen_by_address_is_renamed_once_it_registers_a_name(app, db):
    # registered yesterday before its PTR existed, so the inventory knows it by address; it is in a group
    stuck = m.Host(hostname="192.0.2.40", source="lookup")
    group = m.HostGroup(name="Latency hosts")
    group.members.append(stuck)
    db.add_all([stuck, group])
    db.commit()
    ident = stuck.id
    # two registrations of the same host: one gives only the address, one also lists its name
    records = [svc("lookup/host/7", "https://192.0.2.40/pscheduler"),
               svc("lookup/host/8", "https://192.0.2.40/pscheduler")]
    hosts = [host("lookup/host/7", ["192.0.2.40"]), host("lookup/host/8", ["192.0.2.40", "ps.example.cl"])]
    summary = lookup.sync(db, records, hosts, resolve=resolve, forward=forward)
    assert summary["renamed"] == [("192.0.2.40", "ps.example.cl")] and summary["created"] == []
    renamed = db.get(m.Host, ident)
    assert renamed.hostname == "ps.example.cl" and [x.name for x in renamed.groups] == ["Latency hosts"]
    assert db.query(m.Host).filter_by(hostname="192.0.2.40").count() == 0
    # the next sync finds it under its name and changes nothing
    again = lookup.sync(db, records, hosts, resolve=resolve, forward=forward)
    assert again["renamed"] == [] and again["created"] == []


def test_address_names_that_stay(app, db):
    db.add_all([m.Host(hostname="192.0.2.50", source="manual"),      # added by hand under its address
                m.Host(hostname="192.0.2.10", source="lookup"),      # only a PTR name: not reason enough
                m.Host(hostname="192.0.2.60", source="lookup"),      # its name is already taken
                m.Host(hostname="taken.example.org", source="manual"),
                m.Host(hostname="192.0.2.90", source="lookup"),      # its name resolves to another address
                m.Host(hostname="192.0.2.91", source="lookup")])     # it lists a name that does not resolve
    db.commit()
    records = [svc("lookup/host/1", "https://192.0.2.50/pscheduler"),
               svc("lookup/host/2", "https://192.0.2.10/pscheduler"),
               svc("lookup/host/3", "https://192.0.2.60/pscheduler"),
               svc("lookup/host/4", "https://192.0.2.90/pscheduler"),
               svc("lookup/host/5", "https://192.0.2.91/pscheduler")]
    hosts = [host("lookup/host/4", ["192.0.2.90", "elsewhere.example.org"]),
             host("lookup/host/5", ["192.0.2.91", "docker1-atl"]),
             host("lookup/host/1", ["192.0.2.50", "hand.example.org"]),
             host("lookup/host/2", ["192.0.2.10"]),
             host("lookup/host/3", ["192.0.2.60", "taken.example.org"])]
    summary = lookup.sync(db, records, hosts, resolve=resolve, forward=forward)
    assert summary["renamed"] == []
    names = {h.hostname for h in db.query(m.Host)}
    assert {"192.0.2.50", "192.0.2.10", "192.0.2.60", "192.0.2.90", "192.0.2.91"} <= names


def test_dry_run_reports_a_rename_without_making_it(app, db):
    db.add(m.Host(hostname="192.0.2.40", source="lookup"))
    db.commit()
    summary = lookup.sync(db, [svc("lookup/host/8", "https://ps.example.cl/pscheduler")],
                          [host("lookup/host/8", ["192.0.2.40"])], dry_run=True, resolve=resolve,
                          forward=forward)
    assert summary["renamed"] == [("192.0.2.40", "ps.example.cl")]
    assert db.query(m.Host).filter_by(hostname="192.0.2.40").count() == 1


def test_address_only_registration_joins_the_one_host_with_that_address(app, db):
    db.add_all([m.Host(hostname="named.example.org", source="lookup",
                       addresses=[{"address": "192.0.2.70", "family": 4}]),
                m.Host(hostname="if-a.example.org", source="lookup",
                       addresses=[{"address": "192.0.2.80", "family": 4}]),
                m.Host(hostname="if-b.example.org", source="lookup",          # multi-homed: same address
                       addresses=[{"address": "192.0.2.80", "family": 4}])])
    db.commit()
    records = [svc("lookup/host/1", "https://192.0.2.70/pscheduler"),
               svc("lookup/host/2", "https://192.0.2.80/pscheduler")]
    hosts = [host("lookup/host/1", ["192.0.2.70"]), host("lookup/host/2", ["192.0.2.80"])]
    summary = lookup.sync(db, records, hosts, resolve=resolve, forward=forward)
    assert summary["created"] == ["192.0.2.80"]        # ambiguous: a separate entry, as before
    assert db.query(m.Host).filter_by(hostname="192.0.2.70").count() == 0


def iface(uri, *addresses):
    return {"type": ["interface"], "uri": uri, "interface-name": ["eth0"], "interface-addresses": list(addresses)}


def listed(db, name):
    return [a["address"] for a in db.query(m.Host).filter_by(hostname=name).one().addresses]


def test_addresses_come_from_the_interface_the_host_goes_by(app, db):
    """One server, two interfaces: each host record names one address and lists both interfaces."""
    both = {"host-net-interfaces": ["lookup/interface/1", "lookup/interface/2"]}
    hosts = [dict(host("lookup/host/1", ["192.0.2.97", "bw.example.org"]), **both),
             dict(host("lookup/host/2", ["192.0.2.101", "lat.example.org"]), **both)]
    lookup.add_interface_addresses(hosts, [iface("lookup/interface/1", "2001:db8:1::2", "192.0.2.97"),
                                           iface("lookup/interface/2", "192.0.2.101", "2001:db8:2::2")])
    records = [svc("lookup/host/1", "https://bw.example.org/pscheduler"),
               svc("lookup/host/2", "https://lat.example.org/pscheduler")]
    lookup.sync(db, records, hosts, resolve=resolve, forward=forward)
    assert listed(db, "bw.example.org") == ["192.0.2.97", "2001:db8:1::2"]
    assert listed(db, "lat.example.org") == ["192.0.2.101", "2001:db8:2::2"]
    assert db.query(m.Host).filter_by(hostname="bw.example.org").one().addresses[1]["family"] == 6
    assert lookup.sync(db, records, hosts, resolve=resolve, forward=forward)["updated"] == 0


def test_interface_addresses_that_are_not_used(app, db):
    h = dict(host("lookup/host/1", ["named.example.org"]), **{"host-net-interfaces": ["lookup/interface/1"]})
    lookup.add_interface_addresses([h], [iface("lookup/interface/1", "fe80::1", "172.17.0.1", "named.example.org",
                                               "2001:db8::7", "2001:DB8::7")])
    assert lookup.describe({}, h)["addresses"] == [{"address": "2001:db8::7", "family": 6}]     # the only interface
    h["host-net-interfaces"] = ["lookup/interface/1", "lookup/interface/2", "lookup/interface/expired"]
    h["host-name"] = ["other.example.org"]
    lookup.add_interface_addresses([h], [iface("lookup/interface/1", "2001:db8::7"),
                                         iface("lookup/interface/2", "2001:db8::8")])
    assert lookup.describe({}, h)["addresses"] == []                                # no telling which is its own


def test_an_older_registration_does_not_drop_addresses(app, db):
    """The same host registered twice: the interface record of the older one has expired."""
    new = dict(host("lookup/host/1", ["192.0.2.5"]), **{"host-net-interfaces": ["lookup/interface/1"]})
    old = dict(host("lookup/host/2", ["192.0.2.5"]), **{"host-net-interfaces": ["lookup/interface/gone"]})
    lookup.add_interface_addresses([new, old], [iface("lookup/interface/1", "192.0.2.5", "2001:db8::5")])
    records = [svc(u, "https://twice.example.org/pscheduler") for u in ("lookup/host/1", "lookup/host/2")]
    lookup.sync(db, records, [new, old], resolve=resolve, forward=forward)
    assert listed(db, "twice.example.org") == ["192.0.2.5", "2001:db8::5"]


def test_fetch_joins_the_three_record_types(monkeypatch):
    answers = {"service": [svc("lookup/host/1", "https://ps.example.org/pscheduler")],
               "host": [dict(host("lookup/host/1", ["192.0.2.5"]), **{"host-net-interfaces": ["lookup/interface/1"]})],
               "interface": [iface("lookup/interface/1", "192.0.2.5", "2001:db8::5")]}
    monkeypatch.setattr(lookup, "_query", lambda url, must, timeout=60: answers[must[0]["term"]["type"]])
    services_, hosts = lookup.fetch("http://ls.example.org/_search")
    assert len(services_) == 1 and hosts[0]["interface-addresses"] == ["192.0.2.5", "2001:db8::5"]
