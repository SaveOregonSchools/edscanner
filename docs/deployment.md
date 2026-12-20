# Protected EdScanner installations

The application ID is `edscanner`, display name **EdScanner**, and mount
`/edscanner/`. Check for collisions in the live registry before issuing an
invitation. UserMgr alone manages credentials, enrollment, MFA and roles.
A UserMgr manager also needs an EdScanner grant. Admin grants require the
manager's privileged-account enrollment policy. Keep existing grants on all
other applications unchanged.

## Who can do what

| Operation | User | Admin |
| --- | --- | --- |
| Browse districts, shared profile status, board sources, meetings, revisions, public files, snapshots, non-rejected contract archive, help | Yes | Yes |
| Search and export indexed board material | Bounded | Yes |
| Start website searches with simple or structured expressions | Limited public crawler | All methods |
| View, save, archive, restore, reuse, export or cancel personal research | Own only | Own only |
| Guided District Search, AI, Brave, district-native or browser-backed searches, capture or open job diagnostics | No | Own jobs only |
| Discover profiles, contracts, board sources or meetings, run bulk operations | No | Yes, personal job ledgers |
| Review acquired contract packages | No | Own acquisition |
| Edit shared board sources, manage global schedules, inspect or stop scheduled work | No | Yes |
| District imports, provider configuration and credentials | No | Yes |
| Worker control, backups, ownership mapping and database maintenance | No | Offline service operator only |

Standalone has the full local toolset. Protected endpoints use an explicit
method and endpoint allowlist in `access_policy.py`, with separate ownership
checks even for Admins. A missing grant or unavailable manager denies access.
Missing or unreadable workspaces stop requests. Wrong-owner objects return
404. Private fields stay out of the shared directory and ordinary exports.
The account menu displays the verified application role. UserMgr does not
send a display name to the backend.

The User crawler accepts up to 250 characters and one star wildcard. Each
run uses one worker, at most three districts and five HTML/text pages per
district. It skips sitemaps, browser automation, PDFs and paid services.
It checks public addresses and redirects, pins the destination, verifies
TLS, respects robots directives and limits response sizes. The transport
allows 16 requests including redirects per district, four redirects per
request, 512 KiB for robots and 2 MiB per other response. A 90-second
district budget is checked between network operations. DNS resolution or
an in-flight operation can outlast a checkpoint.

Admission in the job transaction limits each User to one active website
search and six starts in a rolling hour, with 30 starts shared by Users.
Per process, each User also gets 120 dynamic requests and five exports
in separate one-minute windows. Filter board exports to at most 25,000
rows and about 16 MiB. The byte check runs every 500 rows. HTTP 429
means wait, and HTTP 413 means narrow the selection. Admins remain
responsible for paid provider budgets and scheduled load.

## State and process model

Set `EDSCANNER_STATE_DIR` in the service environment **before import**. The
default is the source directory. State includes `.env`, `data/`, `downloads/`,
`imports/`, `exports/` and `logs/`. `EDSCANNER_DB_PATH` must be absolute in
protected mode. Retain existing absolute paths for saved files. When separating
code and state on older installations, keep the original state root in place
and install the code elsewhere. Preserve the service HOME, browser cache and
any out-of-tree database or archive. Do not replace the provider settings file
with a sample or put keys in a release tree.

One Gunicorn worker with four request threads starts all EdScanner queues and
the board scheduler. A process lock adjacent to the database prevents a second
worker owner. Never preload, enable reloading, scale out workers, start a
parallel scheduler or run a second copy during a switch. Use a full stop and
start for code changes. `EDSCANNER_DISABLE_WORKER=1` suppresses consumers,
recovery and scheduler startup during isolated tests. It does not make startup
read-only. Schema initialization and existing board source audit can still write.

The job ledger stores the verified UUID, random workspace key, starting app role
and opaque app login handle in the same transaction as the run. Existing IDs,
result rows, evidence and queue references remain in the original database.
Guided children inherit the initiating identity. Continuing a paused stage
requires a verified action by its owner. Worker dispatch and processing
checkpoints revalidate the exact login. On logout, expiry, grant or role
change, workspace damage or failed verification, further work is cancelled
at a checkpoint. In-flight operations may finish. Retain completed work and
review partial results before explicitly starting another run. An interrupted
contract scan reuses the district list and skips stored packages and finished
items. For a pre-upgrade interruption with no recorded cohort, reconcile it
before cutover. Only board syncs with both the system marker and matching
scheduler event operate independently of logins. Schedules are shared
administrative resources. There are no personal schedule controls.

## Freeze and back up

1. Rehearse with isolated copies, test providers and workers disabled. Record
   version, service settings, workload, next schedule times, database row counts
   by status, owner evidence, storage paths, free space and browser version.
   Confirm that no acquisition, backup or publishing process conflicts.
2. Block ingress, drain active jobs and stop the app, provisioning socket
   and helper. Keep a private copy of all code, environment, units, proxy
   configuration, network policy, permissions, complete state, workspace
   directories, ownership databases, journals and browser caches. Protect keys
   separately. Prefer consistent closed SQLite copies. Never discard journals.
   Verify hashes, database checks and a restore in isolation.
3. Coordinate a consistent backup of UserMgr with its administrator before
   any registry or environment change. Keep its encryption key private to that
   service. Protect rollback copies and record all concurrent changes.

## Prepare storage offline

Use private local storage and the service account with `umask 077`. Create
the state and database directories and a separate history directory mode
0700, with files mode 0600. Adapt the following paths to the final installation.
Use the EdScanner environment with `python -m pip install -r requirements-usermgr.txt`.
Preserve compatible installed browser binaries. The UserMgr client is a
byte-for-byte copy from [UserMgr cbc8611](https://github.com/SaveOregonSchools/UserMgr/blob/cbc8611bf9e0911981c79c6ad03a67b6a79b6af2/usermgr_client.py).
The provisioning service adapts [CFOR 80daf58](https://github.com/SaveOregonSchools/CFOR/tree/80daf58/src/cfor).

```sh
export EDSCANNER_STATE_DIR=/var/lib/edscanner
export EDSCANNER_DB_PATH="$EDSCANNER_STATE_DIR/data/edscanner.db"
export EDSCANNER_DISABLE_WORKER=1
DB="$EDSCANNER_DB_PATH"
HISTORY=/var/lib/edscanner-provision/history.db
python -m workspace.migrate prepare --database "$DB" --history "$HISTORY"
python -m workspace.migrate inventory --database "$DB" --history "$HISTORY"
python -m workspace.provisioner verify --database "$DB" --history "$HISTORY"
```

Use `prepare --new` only for an intentionally empty installation with no
existing data. Never rerun prepare to repair missing files. Existing installations
must already have the district, search, Guided Search, contract and board
schemas. Rehearse any necessary earlier schema upgrades on copies first.
Preparation refuses active queues and existing ownership artifacts, marks
the database as protected, retains rows and quarantines unassigned work.
A failure partway through requires reconciliation or a complete restore.

On the first authorized dynamic GET, a private Linux socket helper checks
peer credentials, performs its own UserMgr checks before publication, checks
map/history agreement against recorded job owners and validates personal files. It creates a private
preferences file at `<database>.users/<random-key>.db` and publishes both
bindings in a single rollback-journal transaction. The web process has
read-only access to `<database>.workspaces.db` and no access to the separate
history directory. Existing users keep working during helper downtime if
their bindings and personal files are intact. Removing access keeps the
workspace. New UUIDs never inherit old work. Keep both ownership stores
in SQLite DELETE journal mode and preserve the absolute paths.

### Historical work

Inventory lists unassigned job kinds and IDs. Keep the evidence, source
database fingerprint, job list and independent owner confirmation privately.
Never match by name or assign all history to the first visitor. After the
verified UUID has visited the protected app once, stop both services and the
socket again, refresh backups, and run the following only for a confirmed job.

```sh
python -m workspace.migrate assign --database "$DB" --history "$HISTORY" \
  --kind search_runs --job "$REVIEWED_ID" --confirmed-owner "$VERIFIED_UUID"
python -m workspace.migrate inventory --database "$DB" --history "$HISTORY"
python -m workspace.provisioner verify --database "$DB" --history "$HISTORY"
```

Use `guided_search_sessions` for an entire approved parent and its linked
children. Check ownership for all of them before confirming. The tool refuses
partial child assignments and reassignment. Other supported kinds are
`profile_discovery_runs`, `contract_discovery_runs`, `board_discovery_runs`
and `board_sync_runs`. Do not assign scheduled events. Keep disputed data
unassigned. Standalone preference flags stay in the original database and
are not automatically inherited. Validate representative results, documents
and counts as each verified owner.

## UserMgr and proxy preparation

1. Choose an unused browser-facing HTTPS port on the manager's hostname.
   Preserve all existing network restrictions. In a private copy of
   [the Nginx template](edscanner.nginx.conf), replace every placeholder,
   use the actual private UserMgr backend, and match the site's TLS termination.
   If upstream infrastructure terminates TLS, use a separate loopback-only
   internal listener accessible only through that trusted frontend, retain the
   external Host with port, verify the scheme, and omit duplicate TLS directives.
   Restrict direct local access to trusted proxy processes. Preserve every
   existing host, path and source restriction. Validate syntax before reload.
2. In a private manager terminal use its own server environment to run
   `python -m usermgr recheck-key edscanner /etc/edscanner/recheck.key` in
   a private directory. Merge the printed digest entry into
   `USERMGR_RECHECK_HASHES`. Merge `"/edscanner/":<external-port>` into
   `USERMGR_APP_PORTS`. Preserve every other entry and all sign-ins. Restart
   the manager only during an approved window. No manager secrets enter EdScanner.
3. Create a distinct random 43-character URL-safe proxy key with
   `secrets.token_urlsafe(32)`. Keep it in `/etc/edscanner/proxy.key` and
   the matching root-only Nginx include described in the template. Use
   separate private 0600 files, systemd credentials and a dedicated socket
   group containing only the trusted proxy and app. Keep provider credentials
   separate. Disable request or error logging that exposes headers or queries.
4. Adapt [the environment](../deploy/service.env.example), [web unit](../deploy/edscanner.service.example),
   [socket](../deploy/edscanner-provision.socket.example) and
   [helper](../deploy/edscanner-provision.service.example). Use the corresponding
   names without `.example`. Check writable paths, read-only map, inaccessible
   history, private key copies and permissions. Remove the validation-only worker
   override for normal service. Use socket activation for the helper. Verify
   `systemd-analyze verify`, `nginx -t` and private socket permissions.
5. In the UserMgr registry, invite `edscanner` at `/edscanner/`. Use the
   following one-time registration in a private terminal and enter the invitation
   only at the hidden prompt. If the result is uncertain, inspect the registry
   before retrying.

```sh
python -m usermgr_client --origin "$USERMGR_ORIGIN" --app-id edscanner --name EdScanner --path /edscanner/
```

6. Review and approve the pending registration. Grant only explicitly approved
   roles. No initial EdScanner roles are inferred. Check the account and sign-out
   links, old sessions launching the newly added app, scoped cookies and sibling
   applications before reopening access. The proxy must replace all four identity
   headers, strip browser Authorization and SSO cookies, and forward only the
   EdScanner cookie. The backend requires a Gunicorn Unix socket, private ingress
   key, exact HTTPS origin and prefix, plus fresh UserMgr confirmation. Use no
   other backend route. Expose only the mounted app on its dedicated port.

## Verification

Run the [ordinary tests](../README.md#testing) with isolated state. With UserMgr
source and its SQLCipher dependencies on the test Python path, run
`python -B -m unittest tests.test_edscanner_interop -v`. This creates a disposable
manager, exercises registration, scoped launch, actual EdScanner requests and
grant changes using in-process transports. Linux also runs
`python -B -m unittest tests.test_workspace_socket -v` with a real Unix socket
and simulated grants. With the Linux runtime installed, run
`python -B -m unittest tests.test_protected_service -v` for an empty database,
a real Gunicorn listener, a simulated manager decision, worker startup and
clean shutdown. With Nginx and OpenSSL available, run
`python -B tests/test_edscanner_nginx.py` for private TLS proxy tests using
stub upstreams. Never point tests at live providers or deployment data.

In staging, test two Users and separate Admins. Check direct URLs, method
tampering, CSRF, job ownership, exports, logout, revocation during work,
manager outage, restored ownership, missing files, interrupted recovery,
scheduled events and dashboard navigation. Verify the old backend is closed,
single worker ownership, absence of duplicate due events, preserved file paths
and all neighboring apps before switching traffic.

## Rollback

Block access and stop the app, socket and helper. Save the complete failed
state, including new work, before restoring anything. Prefer a compatible
protected code rollback with current data. Before new writes, a tested
pre-migration backup may be restored as a complete set behind closed ingress.
Never expose protected data through a legacy unrestricted build. After writes,
reconcile new work first. Never overlay just one map, reseed a missing history,
remove unknown files or overwrite newer UserMgr records. Disable the new grant
or route as needed while retaining all other applications and sessions. Recheck
file integrity, service ownership and schedule state before restart.
