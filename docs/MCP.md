# pwa-next for AI assistants (MCP)

pwa-next has a [Model Context Protocol](https://modelcontextprotocol.io) server. With it an AI assistant
(Claude Code, Claude Desktop and others) can look at a pwa-next configuration and, if you allow it, change
it. You can then ask things like:

- "Which hosts in the USATLAS mesh have stopped registering, and since when?"
- "What is tested between psb02-gva.cern.ch and t1-ps01-bw.gridpp.rl.ac.uk?"
- "Which host pairs are traced by more than one mesh with the same settings?"
- "Add ps-lat.example.org and ps-bw.example.org to the WLCG LHCb Latency Group."
- "Set up an IPv4 throughput and latency mesh between UTFSM and these five peers."

The assistant can do what you can do on the web pages, and no more. It goes through the same permission
checks, validation and publishing code as the pages. Every change it makes is recorded under History as
"*your name* (via MCP token “*token name*”)" and is published at once.

There are two ways to connect:

| | Remote (most people) | Local (the host's administrators) |
| --- | --- | --- |
| How | HTTPS to `https://<pwa-next host>/mcp` | `pwa mcp` over SSH |
| Who it acts as | The owner of a personal access token | Whichever account `--as` names |
| Changes | Only if the token was made with "can change things" | Only with `--allow-changes` |

## Remote: a personal access token

1. Sign in to pwa-next, open your own page (your name at the top right) and find **Personal access tokens**.
2. Give the token a name that says where it will be used (for example "Claude Code on my laptop") and choose
   how long it lasts (7 to 365 days).
3. Tick **Can change things** only if the assistant should be able to make changes. Otherwise it can only
   look.
4. Copy the token. It is shown once. pwa-next keeps only a fingerprint of it, so a lost token cannot be
   recovered: revoke it and make another.

The page shows the command for Claude Code:

```sh
claude mcp add --transport http pwa-next https://psconfig.example.org/mcp \
    --header "Authorization: Bearer pwa_..."
```

Any MCP client that supports the Streamable HTTP transport and a custom `Authorization` header works the
same way.

Rules for tokens:

- A token acts as you, within your permissions. If you lose access to a mesh, so does the token. If your
  account is disabled, the token stops working.
- You can have up to 20 tokens in use. Each one ends on its expiry date, or as soon as you revoke it.
- Your page shows when each token was last used. Service administrators see every token in use under
  Access and can revoke any of them.
- Treat a token like a password. Do not put one in a shared file, a repository or a chat.
- Signing in to the web pages does not give access to `/mcp`. Only a token does, so a web page cannot use
  the server on your behalf.

## Local: `pwa mcp` on the host

```sh
pwa mcp --as <login> [--allow-changes]
```

- `--as` names the pwa-next account to act as. Give its login (the CILogon subject such as
  `http://cilogon.org/serverA/users/12345`, or a password-file name) or its e-mail address. The account
  must have signed in to the web pages at least once and must not be disabled.
- `--allow-changes` also offers the tools that change things. Without it the assistant can only look.

`--as` does not check who is asking: anyone who can run `pwa mcp` on the host can act as any account.
Local use is therefore only for the people who already administer the host (root or the `pwa` account).

The server must run as the account that runs the web application (`pwa` in the RPM), with the same
settings file. For example, from Claude Code on a machine that can SSH to the host as root:

```sh
claude mcp add pwa-next -- ssh -T root@psconfig-itb.example.org \
  runuser -u pwa -- env PWA_CONFIG=/etc/pwa/pwa.env pwa mcp --as smckee --allow-changes
```

## Trying a change first: `dry_run`

Every tool that changes something takes `dry_run`. With `dry_run` set, pwa-next does the following and then
undoes everything:

1. Makes the change, with all the usual checks.
2. Works out which published files would change:
   - the meshes changed or added;
   - how many per-host feeds would change, and which ones (the first 25);
   - any file that would fail validation;
   - any task that would be withheld, and why.

Nothing is saved, nothing is published, and nothing is recorded in History. Ask the assistant to "try it
first" or "show me what would change", then confirm.

## Tools

Looking (always offered):

| Tool | What it answers |
| --- | --- |
| `overview` | Counts, tasks withheld from publication and why, hosts gone quiet per mesh, esmond archives in use |
| `find_hosts` | Hosts matching words in their name, site or display name; optionally those offering a test type first |
| `host_info` | One host: Lookup Service data, groups, every task and mesh it is in |
| `list_meshes`, `mesh_info` | Meshes; one mesh's tasks, archives, withheld tasks, who can change it |
| `list_groups`, `group_info` | Host groups; one group's rule, included groups, effective hosts and how each got there |
| `list_tests`, `test_info` | Tests; one test's options, problems pScheduler would reject, the tasks using it |
| `test_type_help` | What a pScheduler test type measures, its tools and options |
| `list_archives`, `archive_info` | Archives; one archive's settings (credentials hidden), who uses it |
| `report` | The Reports page: `gone_quiet`, `follow_up_by_site`, `duplicate_measurements`, `busiest_hosts`, `capability_gaps`, `versions`, `meshes` |
| `tested_between` | What is measured between two hosts, or everything one host takes part in |
| `published_config` | The pSConfig JSON of a mesh or of a host's feed (large ones summarised unless `full` is set) |
| `history` | Recent changes: who did what to which item |
| `list_access` | Who holds which role, filtered by kind, item, person or team |
| `account_matches` | Service administrators: pairs of accounts that look like one person's (same e-mail address or name), with which to keep |
| `list_teams`, `team_info` | Teams; one team's members, managers and the access it holds |

Changing (only for a token that can change things, or with `--allow-changes`; always within the
account's permissions):

| Area | Tools |
| --- | --- |
| Hosts | `create_host`, `update_host` (display name and URL, no agent, own archives), `replace_host` (put a new host wherever an old one is listed), `remove_host_everywhere` |
| Host groups | `create_group` (with a rule and hosts), `update_group`, `add_hosts_to_group`, `remove_hosts_from_group` (or exclude), `unexclude_hosts`, `include_group`, `uninclude_group` |
| Tests | `create_test`, `update_test` (options, tools, repeat, start window, name) |
| Archives | `create_archive`, `update_archive` (History records which settings changed, never their values) |
| Meshes and tasks | `create_mesh`, `update_mesh`, `add_task`, `update_task`, `set_task_enabled`, `delete_task`, `move_task` |
| Any group, test, archive or mesh | `clone_item` (a copied mesh's tasks start disabled), `delete_item` (refused while in use), `replace_everywhere` |
| Publishing | `republish` |
| Follow-up with sites | `record_site_contact`, `delete_site_contact` |
| Access | `grant_access`, `revoke_access`, `merge_accounts` (one person's two accounts become one; administrators), `create_team`, `change_team` (members and managers), `delete_team` |

Each tool is marked read-only or not, and the destructive ones (deleting, removing a host or a grant) are
marked as such. That lets assistants that ask before acting know which calls to ask about.

Some things stay on the web pages only: personal access tokens themselves, user accounts (administrator
role, disabling, merging, deleting) and the site's name and logo.

## How it works

- `pwa/ops.py` holds every change. Each change checks permission, validates, edits the database and writes
  the History entry. The web pages and the MCP server both call it, so they cannot behave differently.
- `pwa/mcp.py` is the MCP server: tools, JSON-RPC handling and the stdio transport. It uses the standard
  library only, because the MCP SDK needs a newer Python than EL9 ships.
- `pwa/web/mcp_http.py` is the Streamable HTTP transport. It handles each POST independently, with no
  session and no event stream:
  - GET is answered with 405.
  - A notification gets 202.
  - Requests from other web sites' pages (a foreign `Origin` header) are refused. `PWA_MCP_ORIGINS` can
    allow particular origins.
  - Protocol versions 2025-06-18, 2025-03-26 and 2024-11-05.
- `pwa/tokens.py` handles personal access tokens. They are stored as SHA-256 hashes in the `api_tokens`
  table (migration 0004).
- Apache must let `/mcp` through without its own sign-in and must pass the `Authorization` header on to
  the application: `<Location /mcp>` with `AuthType None` and `WSGIPassAuthorization On`, as in
  `deploy/apache-pwa.conf`.

## What may come next

- **Signing in through CILogon instead of a token**, using MCP's OAuth flow. This needs CILogon to accept
  the dynamic client registration that MCP clients use, which is still to be confirmed with the CILogon team.
- **Resources** (the published files, the History feed) and **prompts** for routine jobs such as the weekly
  check of gone-quiet hosts.
