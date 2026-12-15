"""Keep the host inventory in step with the perfSONAR Lookup Service.

Three queries against the Lookup Service's search endpoint (every live
pScheduler service, host record and interface record) are joined in memory,
and each host is created or refreshed by name.  A host that stops registering is not
deleted: its `last_seen` simply stops moving, and the UI flags it.

This is the only module that knows the Lookup Service's record format, which
is due to change with the next perfSONAR release.
"""
import concurrent.futures
import datetime
import ipaddress
import json
import socket
import urllib.parse
import urllib.request

from . import models as m

DEFAULT_URL = "http://35.223.142.206/lookup/_search"    # what perfSONAR 5.2.6 itself uses
INFO_PREFIXES = ("host-", "pshost-", "location-")
INFO_SKIP = {"host-administrators", "host-net-interfaces", "host-name"}
# Interface addresses that say nothing about how to reach a host from elsewhere.
LOCAL_NETWORKS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
    "::1/128", "fe80::/10", "fc00::/7")]


def _query(url, must, timeout=60):
    body = json.dumps({"query": {"bool": {"must": must,
                                          "filter": [{"range": {"expires": {"gt": "now"}}}]}},
                       "size": 10000}).encode()
    req = urllib.request.Request(url, data=body, method="GET",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "psconfig-web-admin"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return [hit["_source"] for hit in json.load(resp)["hits"]["hits"]]


def fetch(url=DEFAULT_URL):
    """Return (pScheduler service records, host records) currently registered."""
    services = _query(url, [{"term": {"type": "service"}},
                            {"term": {"service-type.keyword": "pscheduler"}}])
    hosts = _query(url, [{"term": {"type": "host"}}])
    add_interface_addresses(hosts, _query(url, [{"term": {"type": "interface"}}]))
    return services, hosts


def _bare(text):
    return str(text).strip().strip("[]").lower()


def add_interface_addresses(hosts, interfaces):
    """Give each host record the addresses of the interface it goes by ("interface-addresses").

    A host record names only the host's primary address, so a dual-stack host
    looks IPv4-only; its interface records have every address.  A server with
    several interfaces registers one host record per interface, each listing
    all of the server's interfaces: only those that hold a name or address of
    the host record itself count, so one host does not get its neighbour's
    addresses.  When none does, a single interface is still taken.
    """
    by_uri = {_first(i, "uri"): i for i in interfaces if _first(i, "uri")}
    for h in hosts:
        found = [[_bare(a) for a in by_uri[u].get("interface-addresses") or [] if a]
                 for u in dict.fromkeys(h.get("host-net-interfaces") or []) if u in by_uri]
        names = {_bare(n) for n in h.get("host-name") or [] if n}
        own = [addresses for addresses in found if names.intersection(addresses)]
        if not own and len(found) == 1:
            own = found
        h["interface-addresses"] = list(dict.fromkeys(a for addresses in own for a in addresses))


# --------------------------------------------------------------------------
# The next-generation format (perfsonar-pslookup, perfsonar/pslookup-service)
# --------------------------------------------------------------------------
#
# perfSONAR's Python registration client writes one record per network
# interface, each with the whole host embedded, to a new index:
#   {"name": "eth0", "addresses": [...], "pscheduler_tests": [...],
#    "host": {"name": [fqdn, ip, ...], "client_uuid": "...",
#             "location": {"sitename", "country", "city", ...},
#             "group_communities": [...], "perfsonar_version": "...",
#             "perfsonar_bundle": "...", "pscheduler_service": {"urls", "tests", "tools"},
#             "os_name", "os_version", "os_kernel", "vm", "manufacturer", ...}}
# (lookup_service.py build_record() and schema/schema.json in that repository).
# As of perfSONAR 5.3.0 nightlies hosts still register the format above
# (lsregistrationdaemon), and the new index has no public search endpoint, so
# this is used only when PWA_LOOKUP_NEW_URL names one.  The records are turned
# into the (service, host) pairs `sync` already understands.

_NEW_HOST_FIELDS = {          # new-format host field -> current-format host field
    "perfsonar_version": "pshost-toolkitversion", "perfsonar_bundle": "pshost-bundle",
    "role": "pshost-role", "access_policy": "pshost-access-policy", "access_notes": "pshost-access-notes",
    "os_name": "host-os-name", "os_version": "host-os-version", "os_kernel": "host-os-kernel",
    "os_architecture": "host-os-architecture", "vm": "host-vm", "manufacturer": "host-manufacturer",
    "product_name": "host-productname", "memory_bytes": "host-hardware-memory",
    "processor_core_count": "host-hardware-processorcore",
}
_NEW_LOCATION_FIELDS = {"sitename": "location-sitename", "country": "location-country", "city": "location-city",
                        "state_province_region": "location-state", "latitude": "location-latitude",
                        "longitude": "location-longitude"}


def is_new_format(record):
    return isinstance(record.get("host"), dict) and "type" not in record


def from_new_format(records):
    """New-format records -> (pScheduler service records, host records) in the current format.

    Records of one host (one per interface) are put back together by the host's
    client_uuid, or by its names when that is missing.
    """
    by_host = {}
    for r in records:
        if not is_new_format(r):
            continue
        host = r["host"]
        key = host.get("client_uuid") or "|".join(sorted(str(n).lower() for n in host.get("name") or []))
        e = by_host.setdefault(key, {"host": host, "addresses": [], "tests": set()})
        e["addresses"] += [a for a in r.get("addresses") or [] if a not in e["addresses"]]
        e["tests"].update(r.get("pscheduler_tests") or [])
    services, hosts = [], []
    for key, e in by_host.items():
        host, uri = e["host"], "new/host/%s" % key
        meta = host.get("meta") or {}
        v1 = {"uri": uri, "type": ["host"],
              "host-name": list(dict.fromkeys(list(host.get("name") or []) + e["addresses"])),
              "group-communities": list(host.get("group_communities") or [])}
        for new, old in _NEW_HOST_FIELDS.items():
            value = host.get(new) if host.get(new) not in (None, "") else meta.get(new)
            if value not in (None, ""):
                v1[old] = [str(value)]
        for new, old in _NEW_LOCATION_FIELDS.items():
            value = (host.get("location") or {}).get(new)
            if value not in (None, ""):
                v1[old] = [str(value)]
        if "pshost-toolkitversion" in v1:
            v1["pshost-bundle-version"] = v1["pshost-toolkitversion"]
        ps = host.get("pscheduler_service") or {}
        tests = sorted(set(ps.get("tests") or []) | e["tests"])
        if not tests and not ps.get("urls"):
            continue                          # registers no pScheduler: not a measurement host
        hosts.append(v1)
        services.append({"type": ["service"], "service-type": ["pscheduler"], "service-host": [uri],
                         "service-locator": list(ps.get("urls") or []), "pscheduler-tests": tests,
                         "group-communities": list(host.get("group_communities") or [])})
    return services, hosts


def fetch_new(url, timeout=60):
    """(service records, host records) from a search endpoint over the new index."""
    body = json.dumps({"query": {"bool": {"filter": [{"range": {"expires": {"gt": "now"}}}]}},
                       "size": 10000}).encode()
    req = urllib.request.Request(url, data=body, method="GET",
                                 headers={"Content-Type": "application/json", "User-Agent": "pwa-next"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return from_new_format([hit["_source"] for hit in json.load(resp)["hits"]["hits"]])


def _first(record, key):
    v = record.get(key)
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _is_ip(text):
    try:
        ipaddress.ip_address(text.strip("[]"))
        return True
    except ValueError:
        return False


def candidate_names(service, host, ptr=None):
    """Names a registration could go by, best first.

    1. where the host says its pScheduler answers (right for multi-homed
       hosts, which register one service per interface);
    2. reverse DNS of the address it registered (how PWA named hosts);
    3. any host name it listed; 4. the bare address, as a last resort.
    """
    ptr = ptr or {}
    locators = [urllib.parse.urlsplit(l).hostname for l in service.get("service-locator") or []]
    listed = [n for n in (host or {}).get("host-name") or [] if n]
    out = [n for n in locators if n and not _is_ip(n)]
    out += [ptr[n] for n in listed + [l for l in locators if l] if _is_ip(n) and n in ptr]
    out += [n for n in listed if not _is_ip(n)]
    out += [n for n in locators + listed if n and _is_ip(n)]
    seen, unique = set(), []
    for n in out:
        n = n.lower().strip("[]")
        if n not in seen:
            seen.add(n)
            unique.append(n)
    return unique


def own_names(service, host):
    """Host names the registration itself gives (pScheduler URL first, then
    listed names), without reverse DNS: a PTR is often a provider's generic
    name, good enough to name a new host but not to rename a known one."""
    locators = [urllib.parse.urlsplit(l).hostname for l in service.get("service-locator") or []]
    listed = [n for n in (host or {}).get("host-name") or [] if n]
    return list(dict.fromkeys(n.lower().strip("[]") for n in locators + listed if n and not _is_ip(n)))


def addresses_of(service, host):
    locators = [urllib.parse.urlsplit(l).hostname for l in service.get("service-locator") or []]
    return [n for n in ((host or {}).get("host-name") or []) + locators if n and _is_ip(n)]


def reverse_dns(addresses, workers=48):
    """{ip: name} for the addresses that have a PTR record."""
    def one(ip):
        try:
            return ip, socket.gethostbyaddr(ip.strip("[]"))[0].lower().rstrip(".")
        except (OSError, UnicodeError):
            return ip, None
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return {ip: name for ip, name in pool.map(one, sorted(set(addresses))) if name}


def forward_dns(names, workers=48):
    """{name: set of addresses} for the names that resolve."""
    def one(name):
        try:
            return name, {i[4][0] for i in socket.getaddrinfo(name, None)}
        except (OSError, UnicodeError):
            return name, set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return {n: a for n, a in pool.map(one, sorted(set(names))) if a}


def describe(service, host):
    """Inventory fields for one registered pScheduler service."""
    host = host or {}
    addresses = [{"address": n, "family": ipaddress.ip_address(n).version}
                 for n in host.get("host-name") or [] if n and _is_ip(n)]
    known = {ipaddress.ip_address(a["address"]) for a in addresses}
    for n in host.get("interface-addresses") or []:
        ip = ipaddress.ip_address(n) if _is_ip(n) else None
        if ip and ip not in known and not any(ip in net for net in LOCAL_NETWORKS):
            known.add(ip)
            addresses.append({"address": n, "family": ip.version})
    info = {}
    for key, value in host.items():
        if key in INFO_SKIP or not key.startswith(INFO_PREFIXES):
            continue
        v = _first(host, key)
        if v not in (None, ""):
            info[key] = v
    return {"site": _first(host, "location-sitename"),
            "communities": sorted(set((host.get("group-communities") or []) +
                                      (service.get("group-communities") or []))),
            "capabilities": sorted(set(service.get("pscheduler-tests") or [])),
            "addresses": addresses, "info": info}


def sync(session, services, hosts, now=None, dry_run=False, resolve=reverse_dns, forward=forward_dns):
    """Create or refresh inventory hosts.  Returns a summary dict.

    A registration refreshes the inventory host that already goes by one of
    its names (see candidate_names); only when none does is a new host
    created.  `resolve` maps a list of addresses to {address: name}.

    A host this sync once created under its bare address (it registered
    before it had a name) is renamed when its registration now gives a host
    name of its own that resolves to that address and that no other
    inventory host uses (`forward` maps names to {name: addresses}): its agent asks for
    /pub/auto/<name>, so under the address it could never get its tests.
    The row keeps its id, so its groups and grants stay.  Hosts added by
    hand under an address keep that name.
    """
    now = now or datetime.datetime.utcnow()
    by_uri = {h.get("uri"): h for h in hosts if h.get("uri")}
    pairs = [(s, by_uri.get(_first(s, "service-host"))) for s in services]
    ptr = resolve([a for s, h in pairs for a in addresses_of(s, h)]) if resolve else {}
    existing = {h.hostname: h for h in session.query(m.Host)}
    # First pass: hosts this sync created under an address that now register a name of their own.
    # A self-reported name only counts if it resolves to the address the host goes by: hosts list
    # unqualified names, container and VPN names, and other hosts' names.
    stuck = []
    for service, host in pairs:
        names = candidate_names(service, host, ptr)
        name = next((n for n in names if n in existing), names[0] if names else None)
        row = existing.get(name)
        if row is not None and _is_ip(name) and row.source == "lookup":
            stuck.append((name, [n for n in own_names(service, host) if n not in existing]))
    resolved = forward([n for _, offered in stuck for n in offered]) if forward and stuck else {}
    renames = {}                             # new name -> the address the row goes by now
    for name, offered in stuck:
        if name in renames.values():
            continue
        better = next((n for n in offered if n not in renames and name in resolved.get(n, ())), None)
        if better:
            renames[better] = name
    new_name = {old: new for new, old in renames.items()}
    # Named hosts by address, for registrations that give only an address (an older registration
    # made before the host had a name, still listed until it expires): they belong to that host
    # rather than becoming a second, address-named one.  Only when exactly one host has the address.
    by_address = {}
    for h in existing.values():
        if not _is_ip(h.hostname):
            for a in h.addresses or []:
                by_address.setdefault(a.get("address"), set()).add(h.hostname)
    for new, old in renames.items():
        by_address.setdefault(old, set()).add(new)

    seen = {}
    unnamed = 0
    for service, host in pairs:
        names = candidate_names(service, host, ptr)
        if not names:
            unnamed += 1
            continue
        name = next((n for n in names if n in existing), None)
        if name is None and all(_is_ip(n) for n in names):
            owners = set().union(*(by_address.get(n, set()) for n in names))
            name = owners.pop() if len(owners) == 1 else None
        name = name or names[0]
        name = new_name.get(name, name)      # every registration of a renamed host follows the new name
        fields = describe(service, host)
        if name in seen:                     # the same name registered twice: merge what it offers
            before = seen[name]
            merged = dict(before) if not host else {k: (v if v else before.get(k)) for k, v in fields.items()}
            for k in ("capabilities", "communities"):        # lists: everything either registration lists
                merged[k] = sorted(set(fields.get(k) or []) | set(before.get(k) or []))
            merged["addresses"] = list(fields.get("addresses") or [])
            merged["addresses"] += [a for a in before.get("addresses") or [] if a not in merged["addresses"]]
            if host and before.get("info"):                  # later registration wins, but never blanks
                merged["info"] = dict(before["info"], **(fields.get("info") or {}))
            fields = merged
        seen[name] = fields

    summary = {"registered": len(seen), "created": [], "updated": 0, "unchanged": 0,
               "unnamed": unnamed, "adopted": [], "renamed": []}
    for name, fields in sorted(seen.items()):
        row = existing.get(name)
        if row is None and name in renames:
            row = existing[renames[name]]
            summary["renamed"].append((renames[name], name))
            if not dry_run:
                row.hostname = name
        if row is None:
            summary["created"].append(name)
            if not dry_run:
                session.add(m.Host(hostname=name, source="lookup", last_seen=now, **fields))
            continue
        changed = any(getattr(row, k) != v for k, v in fields.items() if v or k in ("capabilities",))
        changed = changed or name in renames
        summary["updated" if changed else "unchanged"] += 1
        if row.source != "lookup":
            summary["adopted"].append(name)      # added by hand earlier, now registering itself
        if not dry_run:
            for k, v in fields.items():
                if v or k == "capabilities":     # never blank out what we knew
                    setattr(row, k, v)
            row.source, row.last_seen = "lookup", now
    if not dry_run:
        session.add(m.AuditLog(actor="lookup-service", action="lookup-sync", object_type="system",
                               detail={k: (len(v) if isinstance(v, list) else v) for k, v in summary.items()}))
        session.commit()
    return summary
