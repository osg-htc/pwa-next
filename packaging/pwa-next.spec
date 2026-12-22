Name:           pwa-next
Version:        0.2.19
Release:        1%{?dist}
Summary:        Web administration for perfSONAR pSConfig meshes

License:        Apache-2.0
URL:            https://github.com/osg-htc/pwa-next
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  python3-devel
BuildRequires:  python3-setuptools
BuildRequires:  systemd-rpm-macros

Requires:       python3-flask >= 2.0
Requires:       python3-sqlalchemy >= 1.4
Requires:       python3-alembic >= 1.7
Requires:       python3-jsonschema >= 3.2
Requires:       python3-psycopg2
Requires:       httpd
Requires:       mod_ssl
Requires:       python3-mod_wsgi
Requires(pre):  shadow-utils
Recommends:     mod_auth_openidc
Recommends:     postgresql-server
%{?systemd_requires}

%description
Define perfSONAR tests, host groups and meshes in a browser and publish them
as pSConfig templates.  A replacement for pSConfig Web Admin (PWA) built on
Flask, PostgreSQL and Apache.

%prep
%autosetup

%build
%py3_build

%install
%py3_install
install -D -m 0644 deploy/pwa.wsgi                     %{buildroot}%{_datadir}/%{name}/pwa.wsgi
install -D -m 0640 packaging/pwa.env                   %{buildroot}%{_sysconfdir}/pwa/pwa.env
install -D -m 0644 packaging/pwa-lookup-sync.service   %{buildroot}%{_unitdir}/pwa-lookup-sync.service
install -D -m 0644 packaging/pwa-lookup-sync.timer     %{buildroot}%{_unitdir}/pwa-lookup-sync.timer
install -D -m 0644 packaging/pwa-site-sync.service     %{buildroot}%{_unitdir}/pwa-site-sync.service
install -D -m 0644 packaging/pwa-site-sync.timer       %{buildroot}%{_unitdir}/pwa-site-sync.timer
install -d -m 0755 %{buildroot}%{_sharedstatedir}/pwa/pub
ln -s %{python3_sitelib}/pwa/web/static %{buildroot}%{_datadir}/%{name}/static
install -D -m 0755 tools/check_import.py   %{buildroot}%{_datadir}/%{name}/tools/check_import.py
install -D -m 0755 tools/fetch_baseline.py %{buildroot}%{_datadir}/%{name}/tools/fetch_baseline.py
install -D -m 0755 tools/export_auth_users.py %{buildroot}%{_datadir}/%{name}/tools/export_auth_users.py

%pre
getent group pwa >/dev/null || groupadd -r pwa
getent passwd pwa >/dev/null || \
    useradd -r -g pwa -d %{_sharedstatedir}/pwa -s /sbin/nologin -c "pSConfig Web Admin" pwa
exit 0

%post
%systemd_post pwa-lookup-sync.timer pwa-site-sync.timer

%preun
%systemd_preun pwa-lookup-sync.timer pwa-site-sync.timer

%postun
%systemd_postun pwa-lookup-sync.timer pwa-site-sync.timer

%files
%license LICENSE
%doc README.md DESIGN.md docs/MIGRATION.md deploy/apache-pwa.conf
%{python3_sitelib}/pwa/
%{python3_sitelib}/pwa_next-%{version}-py%{python3_version}.egg-info/
%{_bindir}/pwa
%{_datadir}/%{name}/
%{_unitdir}/pwa-lookup-sync.service
%{_unitdir}/pwa-lookup-sync.timer
%{_unitdir}/pwa-site-sync.service
%{_unitdir}/pwa-site-sync.timer
%dir %attr(0750,root,pwa) %{_sysconfdir}/pwa
%config(noreplace) %attr(0640,root,pwa) %{_sysconfdir}/pwa/pwa.env
%dir %attr(0755,pwa,pwa) %{_sharedstatedir}/pwa
%dir %attr(0755,pwa,pwa) %{_sharedstatedir}/pwa/pub

%changelog
* Tue Dec 22 2026 Shawn McKee - 0.2.19-1
- pwa mcp (stdio): look the --as login up on every call, so a running server
  follows its login to the surviving account after an account merge instead
  of failing with "removed or disabled" (#25).

* Tue Dec 22 2026 Shawn McKee - 0.2.18-1
- Overview: "hosts gone quiet" lists hosts in enabled tasks (as Reports and
  Follow-up do, including hosts never seen), links to Follow-up, and only
  counts quiet members of groups no enabled task uses (#24).

* Mon Dec 21 2026 Shawn McKee - 0.2.17-1
- Follow-up with sites: statuses, entries, notes and references are seen,
  recorded and deleted by service administrators only (page, CSV, MCP report
  and tools, History details); others still see sites, silent hosts and how
  to reach them (#23).

* Mon Dec 21 2026 Shawn McKee - 0.2.16-1
- "Publish everything again now" and the MCP republish tool need a service
  administrator or someone holding any grant; others no longer see the
  button (#22).

* Mon Dec 21 2026 Shawn McKee - 0.2.15-1
- People's accounts (e-mail addresses, logins, sign-in times) are shown only
  to service administrators and to the person: People list and other people's
  pages are administrators-only, pickers search by name or a full address and
  show no addresses, team pages and History hide account details from others,
  MCP history and person hints follow the same rules (#21).

* Tue Dec 15 2026 Shawn McKee - 0.2.14-1
- Lookup sync: hosts show every registered address, read from their interface
  records; dual-stack hosts looked IPv4-only (#20).

* Wed Dec 09 2026 Shawn McKee - 0.2.13-1
- Follow-up page: the Record and Delete forms send the CSRF token (it was
  empty since 0.2.4, so every submission from the browser got 400) (#19).

* Wed Dec 09 2026 Shawn McKee - 0.2.12-1
- Session cookie named __Host-pwa-next outside dev mode: another cookie
  called "session" made every form fail the CSRF check (#18).
- A form that comes back as GET after an expired sign-in redirects to the
  page with "That form was not saved" instead of a 405 (#18).

* Tue Dec 08 2026 Shawn McKee - 0.2.11-1
- Account linking (#17): the overview proposes accounts that share an
  e-mail address or name with a newer login, not only imported ones;
  account numbers and sign-in details in pickers; side-by-side review
  before moving access; tokens move with a merged account; MCP tools
  account_matches and merge_accounts. No schema change.

* Mon Dec 07 2026 Shawn McKee - 0.2.10-1
- "sign out" link for CILogon sessions, landing on a public signed-out
  page (#16). Deploy notes: loading mod_auth_openidc needs an httpd
  restart, not a reload.

* Mon Dec 07 2026 Shawn McKee - 0.2.9-1
- Reports page links to History from its introduction (#15).

* Mon Dec 07 2026 Shawn McKee - 0.2.8-1
- Overview page no longer shows "Recent changes"; the full change log is
  under History (#14).

* Fri Dec 04 2026 Shawn McKee - 0.2.7-1
- MCP server reachable remotely at POST /mcp with personal access tokens,
  made by each person on their own page (shown once, stored hashed, 1-365
  days, read-only unless made to change things; administrators see and revoke
  all). Schema migration 0004 adds the api_tokens table.
- MCP tools cover hosts, groups, tests, archives, meshes and tasks, clone,
  delete, replace everywhere, republish, follow-up entries, grants and teams;
  every change tool takes dry_run (reports what would be published, changes
  nothing).
- Web pages and MCP share one change layer (pwa/ops.py). Archive edits record
  which settings changed, not their values.
- Apache: <Location /mcp> with AuthType None and WSGIPassAuthorization On is
  needed for the remote MCP server (#13).

* Fri Dec 04 2026 Shawn McKee - 0.2.6-1
- Lookup sync: a host the Lookup Service first listed only by address
  (created as an IP-named host) is renamed once its registration gives a host
  name of its own (pScheduler URL or listed host name, not reverse DNS) that
  is unused and forward-resolves to that address. Its groups, tasks and
  history stay with it. Registrations that give only an address join the one
  named host that has it, instead of re-creating the IP-named duplicate.
  `pwa lookup-sync --dry-run` lists the renames it would make (#12).

* Tue Dec 01 2026 Shawn McKee - 0.2.5-1
- Meshes: an optional dashboard name, published as each task's
  reference.display-task-group (empty = the mesh name, as before). Meshes
  with the same dashboard name share one Grafana/MaDDash dashboard. Schema
  migration 0003 adds the column on the next `pwa init-db`.
- Apache: /pub/config/<slug>/ and /pub/auto/<host>/ (trailing slash) are
  served like the old PWA did.
- Published host links: only perfsonar-toolkit hosts (or hosts whose Lookup
  Service bundle is unknown) get the default https://<host>/toolkit/
  display-url; testpoints and other bundles get none, since that page would
  404 for them. A link set by a person still wins. On upgrade this rewrites
  every published file that lists such a host.

* Thu Nov 26 2026 Shawn McKee - 0.2.4-1
- Database schema migrations (Alembic, python3-alembic from AppStream); a
  database from 0.2.3 or older is upgraded on the next `pwa init-db`.
- Follow-up with sites: record who was contacted, when, how and the outcome;
  status per site, in the CSV and over MCP (record_site_contact).
- PWA_MERGE_DUPLICATES: identical tasks in several meshes measure each shared
  pair once in the per-host feeds (off by default).
- Lookup Service: next-generation (pslookup) records understood
  (PWA_LOOKUP_NEW_URL); hosts registered twice no longer lose fields.

* Thu Nov 26 2026 Shawn McKee - 0.2.3-1
- Reports > Follow-up with sites: silent hosts grouped by the site that runs
  them, what to ask each site, and how to reach it (also as CSV and over MCP).
- `pwa site-sync` and a daily pwa-site-sync.timer: site, tier, federation,
  NGI, experiments and contact route for each host, from WLCG CRIC, GOCDB and
  OSG Topology; PWA_REGISTRY_CA for CRIC's CERN root.

* Thu Nov 26 2026 Shawn McKee - 0.2.2-1
- `pwa mcp`: MCP server for AI assistants over stdio, acting as one account
  with its permissions; read tools, and change tools with --allow-changes
  (docs/MCP.md).

* Thu Nov 26 2026 Shawn McKee - 0.2.1-1
- People: administrators can delete an account (its access, logins and team
  memberships; history kept), after a list of anything nobody else could change.
- Ansible: load mod_auth_openidc only for CILogon (RHEL 9's 2.4.16.11-1 crashes
  httpd workers when it is loaded unconfigured); fail2ban jail for failed web
  sign-ins.

* Thu Nov 26 2026 Shawn McKee - 0.2.0-1
- Help page, test-type help with tool/option support, Tests filters, Reports.
- Branding (settings page and `pwa branding`), pwa-next logo and favicons.
- Single-host test types published as pSConfig list groups.
- Security: no-store pages, framing and sniffing headers, debugger off,
  2 MB request limit; clearer explanations of test problems.
- Fixes: UTF-8 data files under Apache, filter drop-downs, PWA "streams" import.

* Fri Nov 20 2026 Shawn McKee - 0.1.0-1
- First package of the prototype.
