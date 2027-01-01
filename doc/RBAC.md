# Roles, permissions and the audit log

Every user of AltaStor Backup & Replication holds exactly one role, and a role
decides which product functions the user may run. The server checks the role
before a function runs, for every interface: the Web UI, the `abr` CLI,
`--output json` automation and direct API calls. Every command, and every user
or role change, is written to the audit log with the role the user held at the
time.

## Functions

A function is one thing the product does, named by a stable function ID of the
form `area.action`: `job.start`, `backup.delete`, `user.edit`. Every API
operation runs exactly one function; the OpenAPI document (`/docs`) names it
on each operation (`x-function-id`), and every `abr` command names it at the
end of its `--help` ("Permission: job.start"). `abr role functions` and
`GET /api/v1/functions` list them all.

Each function has a category: `read`, `operate`, `configure`, `destructive`,
`administer`, or `self-service` (signing in and out and changing one's own
password, which every role may do).

## Roles

Five roles are built in. They live in the server's code
(`python/srv/services/rbac.py`), not in the catalog, so no interface can
change, rename or delete them. Next to them, an Administrator can make
[custom roles](#custom-roles).

| Role | ID | For |
|---|---|---|
| Administrator | `administrator` | Everything, including users, roles, the HTTPS certificate, e-mail notifications, catalog export and import, and support bundles. |
| Backup Administrator | `backup_administrator` | Repositories, inventories, backup jobs and backups. |
| Backup Operator | `backup_operator` | Running and monitoring backup jobs, and verifying backups. |
| Restore Operator | `restore_operator` | Restoring VMs, with the inventory operations a recovery needs (rescan, test). |
| Auditor | `auditor` | Read-only: configuration, operational history, users, roles and the audit log. |

## Permission matrix

A role holds an explicit allowed or disabled permission for every function. A
function a role does not list is disabled, so access is denied unless granted.
The Administrator is allowed every function, including ones added later; every
other role is allowed exactly what it lists.

| Function | Category | Admin | Backup Admin | Backup Op | Restore Op | Auditor |
|---|---|:-:|:-:|:-:|:-:|:-:|
| `auth.login` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.logout` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.whoami` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.change_password` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.extend_session` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.touch_session` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.totp_setup` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.totp_enable` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.totp_disable` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `auth.totp_recovery_codes` | self-service | ✓ | ✓ | ✓ | ✓ | ✓ |
| `dashboard.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `system.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `system.logs` | read | ✓ | ✓ | – | – | ✓ |
| `system.support_bundle` | administer | ✓ | ✓ | – | – | – |
| `system.export` | administer | ✓ | – | – | – | – |
| `system.import` | administer | ✓ | – | – | – | – |
| `system.clock_confirm` | administer | ✓ | – | – | – | – |
| `system.recycle_bin` | administer | ✓ | – | – | – | – |
| `system.history` | administer | ✓ | – | – | – | – |
| `tls.view` | read | ✓ | – | – | – | ✓ |
| `tls.edit` | administer | ✓ | – | – | – | – |
| `notification.view` | read | ✓ | – | – | – | ✓ |
| `notification.edit` | administer | ✓ | – | – | – | – |
| `notification.test` | administer | ✓ | – | – | – | – |
| `user.view` | read | ✓ | – | – | – | ✓ |
| `user.create` | administer | ✓ | – | – | – | – |
| `user.edit` | administer | ✓ | – | – | – | – |
| `user.delete` | administer | ✓ | – | – | – | – |
| `role.view` | read | ✓ | – | – | – | ✓ |
| `role.create` | administer | ✓ | – | – | – | – |
| `role.edit` | administer | ✓ | – | – | – | – |
| `role.delete` | administer | ✓ | – | – | – | – |
| `audit.view` | read | ✓ | – | – | – | ✓ |
| `repository.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `repository.create` | configure | ✓ | ✓ | – | – | – |
| `repository.edit` | configure | ✓ | ✓ | – | – | – |
| `repository.delete` | destructive | ✓ | ✓ | – | – | – |
| `repository.rescan` | operate | ✓ | ✓ | ✓ | – | – |
| `repository.rebuild` | configure | ✓ | ✓ | – | – | – |
| `repository.verify` | operate | ✓ | ✓ | ✓ | – | – |
| `repository.apply_immutability` | configure | ✓ | ✓ | – | – | – |
| `inventory.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `inventory.create` | configure | ✓ | ✓ | – | – | – |
| `inventory.edit` | configure | ✓ | ✓ | – | – | – |
| `inventory.delete` | destructive | ✓ | ✓ | – | – | – |
| `inventory.rescan` | operate | ✓ | ✓ | ✓ | ✓ | – |
| `inventory.test` | operate | ✓ | ✓ | ✓ | ✓ | – |
| `job.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `job.create` | configure | ✓ | ✓ | – | – | – |
| `job.edit` | configure | ✓ | ✓ | – | – | – |
| `job.delete` | destructive | ✓ | ✓ | – | – | – |
| `job.start` | operate | ✓ | ✓ | ✓ | – | – |
| `job.retention` | destructive | ✓ | ✓ | – | – | – |
| `inventory_backup.view` | read | ✓ | – | – | – | – |
| `inventory_backup.open` | administer | ✓ | – | – | – | – |
| `session.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `session.stop` | operate | ✓ | ✓ | ✓ | – | – |
| `backup.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `backup.verify` | operate | ✓ | ✓ | ✓ | ✓ | – |
| `backup.delete` | destructive | ✓ | – | – | – | – |
| `backup.undelete` | configure | ✓ | ✓ | – | – | – |
| `backup.import` | configure | ✓ | ✓ | – | – | – |
| `restore.view` | read | ✓ | ✓ | ✓ | ✓ | ✓ |
| `restore.start` | operate | ✓ | ✓ | – | ✓ | – |
| `restore.cross_platform` | operate | ✓ | ✓ | – | ✓ | – |
| `restore.files_browse` | read | ✓ | ✓ | – | ✓ | – |
| `restore.files_download` | operate | ✓ | ✓ | – | ✓ | – |
| `restore.files_restore` | operate | ✓ | ✓ | – | ✓ | – |

The file-level restore functions go to the roles that restore VMs, since they show the content of the same
restore points. `restore.files_browse` opens a restore point's file systems, lists, searches and closes;
`restore.files_download` downloads files and folders; `restore.files_restore` is reserved for restores into a VM,
which come later. A file-level restore session is seen and used only by its owner and administrators. See
[FileLevelRestore.md](./FileLevelRestore.md).

`restore.cross_platform` is needed besides `restore.start` for a restore to another platform, which changes the guest,
and alone for the report on such a restore. See [CrossPlatformRestore.md](./CrossPlatformRestore.md).

A config-backup job writes the whole catalog, credentials and encryption keys included, under the password it is
given. Creating one therefore needs `system.export`, as `abr system export` does, and changing one needs it besides
`job.edit`; such a job is not copied. Starting and deleting one need `job.start` and `job.delete` like any other job,
since neither changes its password or its repositories.

An inventory backup holds a cluster's configuration, and with it the cluster's keys: the corosync key, the
database of `/etc/pve` with its `priv/` folder, and the nodes' SSH host keys. `inventory_backup.view` lists the
backups and reads their envelopes, which hold no secret (the cluster and node names, the parts, counts and sizes).
`inventory_backup.open` decrypts them: it verifies a backup, lists its files, downloads them, compares two
backups and writes the restore guide from one. Every action on an inventory-backup job needs it besides the right of
the action: creating one besides `job.create`, changing one besides `job.edit`, starting one besides `job.start`,
stopping its run besides `session.stop` and deleting one besides `job.delete`, since the job chooses the password and
the repositories of the backups. Neither right is given to a built-in role but the Administrator's;
a custom role may hold them.

A catalog rebuild given the password of a configuration backup imports the jobs, encryption keys and credentials the
backup holds. It therefore needs `system.import`, as `abr system import` does, besides `repository.rebuild`, and a dry
run with the password needs it too. A rebuild from the manifests alone needs only `repository.rebuild`.

The automated test `python/tests/srv/rbac/test_permission_matrix.py` holds the
same matrix written out, so any change to a role has to be made in both places.

## Custom roles

A custom role has a unique name, an optional description, and the list of
functions it allows, chosen from the same functions as the built-in roles.
Every function the list leaves out is disabled. A user holds a custom role
exactly as they hold a built-in one: one role per user, given with
`abr user add/edit --role` or `role` in `POST`/`PATCH /api/v1/users`, by the
role's ID or its name.

| | CLI | API | Function |
|---|---|---|---|
| List, show | `abr role list`, `abr role info --name "Night Operator"` | `GET /api/v1/roles`, `GET /api/v1/roles/{id or name}` | `role.view` |
| Create | `abr role create --name "Night Operator" --allow "job.view,job.start,session.*"` | `POST /api/v1/roles` `{"name", "description", "allowed_functions": [...]}` | `role.create` |
| Clone | `abr role clone --id backup_operator --new-name "Night Operator"` | `POST /api/v1/roles` `{"clone_from": "backup_operator", "name": ...}` | `role.create` |
| Change | `abr role edit --name "Night Operator" --allow backup.verify --deny job.start` (or `--set` for the whole list, `--new-name`, `--description`) | `PATCH /api/v1/roles/{id}` `{"name", "description", "allowed_functions"}` (the whole list) | `role.edit` |
| Delete | `abr role delete --name "Night Operator"` | `DELETE /api/v1/roles/{id}` | `role.delete` |

- A custom role's ID is `custom-` and eight hex digits, and stays the same when
  the role is renamed. Its name is unique among all roles, built-in ones
  included, in any case and with spaces, hyphens or underscores alike.
- A clone starts with the source role's functions and description (a built-in
  or custom role); without a name it is called "<source> (copy)". It is a
  separate role from then on.
- A change to a custom role applies to every user holding it on their next
  request; nobody signs in again.
- Every role allows the self-service functions (`always_allowed` in
  `GET /api/v1/functions`): `auth.login`, `auth.logout`, `auth.whoami`,
  `auth.change_password`, `auth.extend_session`, `auth.touch_session`,
  `auth.totp_setup`, `auth.totp_enable`, `auth.totp_disable` and
  `auth.totp_recovery_codes`. A custom role
  lists them whatever it was given, so its users can always sign out, keep their
  session, change their password and manage their two-factor sign-in.
- A built-in role cannot be changed or deleted (`409 built_in_role`); clone it
  instead. A custom role that users hold cannot be deleted
  (`409 role_in_use`, naming them): give them another role first.
- Custom roles are part of the catalog (the `roles` collection) and of a
  catalog export. An import adds or replaces custom roles by ID; one with the
  same name as a current role of another ID replaces it, and that role's users
  get the imported one. A record claiming a built-in role's ID is ignored.

### No way up through a role

Only a role that allows `role.create`, `role.edit` or `role.delete` (the
Administrator, or a custom role given them) manages custom roles, and nobody
can use a role to gain access their own role does not give them:

- A role can only be created, cloned or changed to allow functions the
  caller's own role allows, and only a role whose functions all lie within the
  caller's can be changed or deleted.
- Nobody changes or deletes the role they hold, and nobody changes their own
  role (`PATCH /users` with their own ID and a new `role`), the Administrator
  included.
- A role can only be given to a user (on create or edit) if the caller's role
  allows all of its functions, and a user whose role allows more than the
  caller's cannot be changed or deleted at all, so their password cannot be
  reset to sign in as them.

These refusals answer `403 permission_denied` with `reason`
`exceeds_own_permissions` (and `functions`, the ones in question) or
`own_role`, are audited as denied, and change nothing.

## How a request is authorized

1. The session token is checked (`401 unauthorized` without a valid one). A
   disabled user's sessions end when they are disabled.
2. The route's function ID is checked against the user's role: the user must
   be enabled, hold a known role, and the role must allow the function.
3. Only then does the operation read or change anything. A denied request
   changes nothing.

One route takes a one-time link in place of the session token: a file-level restore download
(`GET /api/v1/restore/files/downloads/{token}`), so that a browser can open it. The link names the user who asked
for it, and step 2 is made for that user as the request arrives: a user who was disabled, or whose role no longer
allows `restore.files_download`, is refused with the same `403`. A request that does send a session token is
authorized by it, and the link must be that user's.

A denied request answers `403` with one error shape on every route:

```json
{"error": {"code": "permission_denied",
            "message": "Permission denied: The Auditor role does not allow job.start (start a job).",
            "details": {"function_id": "job.start", "role": "auditor", "reason": "not_permitted"}}}
```

`reason` is `not_permitted`, `no_role` (the user's role is missing or unknown),
`account_disabled`, or `unknown_function`; a request the role allows but a rule
refuses answers the same error with `own_role` or `exceeds_own_permissions`
(see [No way up through a role](#no-way-up-through-a-role)). The CLI exits with code 7 and, with
`--output json`, prints this error on stderr. A disabled user, or one without a
valid role, cannot sign in: `403` with code `account_disabled` or
`role_invalid`.

`GET /api/v1/auth/me` (`abr auth whoami`) answers the signed-in user, their
role and the function IDs it allows; the sign-in answer carries the same list.
The Web UI uses it to hide or disable what the role does not allow and never
requests a read the role does not allow, but it is not what protects anything:
the server refuses the request either way.

### The Appliance console

The administrator of the AltaStor Appliance signs in at its console with the account of the host, not as a user of
the server. The console may therefore run two functions without a session, and no other: it reads the clock
(`system.view`) and confirms it (`system.clock_confirm`), which is what "Reset time shift protection" in Host
configuration does.

It asks over a Unix socket, `/run/altastor-backup/console.sock`, and never over the network. Only root and the
server's own user may open it, which the mode of the socket and its folder ensures and the server checks again for
each connection. The command behind the menu item is `/usr/lib/altastor-backup/appliance-action` of the server
package, with `clock-status` or `clock-confirm`. A confirmation is audited as the user `altastor (local console)`,
a name no user of the server can have, with the interface `console`. The check before it changes nothing and is not
recorded.

A server installed without the Appliance has the socket and the command too. Its root can confirm the clock with
`appliance-action clock-confirm`, and the audit log shows the same name.

## Users and the last Administrator

- `abr user add --role <role>` / `POST /api/v1/users` creates a user; the role
  is required.
- `abr user edit` / `PATCH /api/v1/users/{id}` changes the login name, the
  full name, the role, the enabled state (`enabled: false` disables) or the
  password. A role change applies to the user's next request. A new login name
  keeps the password; a new password (`--reset-password`, `password`) ends the
  user's sessions, and is refused with `409 own_password` for the caller's own,
  which `abr auth change-password` changes with the current one.
- Nobody changes their own role, and nobody assigns a role or changes a user
  allowing functions their own role does not.
- At least one enabled Administrator always remains. Demoting, disabling or
  deleting the last one is refused with `409 last_administrator`, and so is a
  catalog import (`system import`) that would leave none. This holds when two
  Administrators change or delete each other at the same moment too: user
  changes and deletions are applied one at a time, so the second one sees the
  first and is refused (`409 last_administrator`, or `403 permission_denied`
  when the first took its caller's Administrator role). Only the built-in
  Administrator role counts: a custom role that allows every function does not
  stand in for it.
- Users from before roles existed become enabled Administrators when the
  server starts, which is what they could do before, and so do such users in an
  imported catalog.
- Passwords are stored as PBKDF2-HMAC-SHA256 with 600,000 iterations and a
  random 16-byte salt per user (`pbkdf2_sha256$600000$<salt>$<hash>` in the
  user's `passwd`), so a copy of the catalog does not give them away at the
  speed of a plain hash. A user whose password an earlier version stored as a
  plain SHA-256 signs in with it as before, and the server stores it the new
  way at that sign-in (after the second factor, when one is on); nobody has to
  reset a password.

## The audit log

The server writes one record per API request that runs a function, whether it
was allowed, denied, or failed, from every interface. Each record holds:

| Field | |
|---|---|
| `timestamp` | UTC, `2026-10-18T21:05:00.997Z` |
| `user`, `user_id` | Who; for a sign-in, the name that was tried |
| `role` | The role the user held at the time |
| `function_id` | What |
| `target` | What it acted on, when there is one: `{"type": "job", "id": "...", "name": "nightly"}` |
| `result` | `allowed`, `denied` or `failed` |
| `session_id` | The backup, restore, verify or delete session the command started; `details.session_ids` lists them all when there are several |
| `auth_session_id` | A reference to the sign-in session that made the request (not usable to sign in) |
| `interface` | `web`, `cli`, `api`, `scheduler` for what the server started itself, or `console` for the command on the host that the [Appliance console](#the-appliance-console) uses; `command` names the CLI command |
| `status`, `error` | The HTTP status, and the error code and message when not allowed |
| `parameters` | The request, for functions that change something |
| `details` | For a file-level restore request, the volume and path, the search pattern, or a download's `step` (`link` or `download`), restore point, format, `paths_count` and first ten `paths`. For a user change, what changed: `{"changes": {"role": {"from": "auditor", "to": "custom-1a2b3c4d"}}, "roles": {"from": {"id", "name", "built_in"}, "to": {...}}}`; for a new user, its `role`; for a role change, `{"changes": {"name": {...}, "permissions": {"granted": [...], "revoked": [...]}}}`; for a new role, its `allowed_functions` and, for a clone, `cloned_from` |

Passwords, tokens, secret and access keys, encryption keys, passphrases and
other credentials are masked (`********`) before a record is written: by key
name in the parameters, and in any text that reads like one (`password=...`,
`Bearer ...`, `https://user:pass@...`).

Reads that a client repeats on its own are not recorded: the Web UI's
background refresh and the CLI's progress polling send `X-ABR-Refresh: 1`. Such
a read is still recorded when it is denied, and every action is recorded. Only a
GET is taken for a refresh: a POST, such as opening a file-level restore session,
is recorded whatever its headers say. The
Web UI's keep-alive (`auth.touch_session`) is not recorded either.

Records are stored in the catalog's `audit` collection (in memory when the
server runs without MongoDB), and each one is also written as a line to the
server log. Read them with `abr audit list`, `GET /api/v1/audit`, or the Web
UI's Logs page; the `audit.view` function (Administrator, Auditor) is needed.
The line of a denied or failed request ends with its HTTP status and cause, as
the CLI or the Web UI got them (`status=422 error=inventory_unreachable:
root@pve1:22 refused this password (Authentication failed)`), with credentials
masked. It is a WARNING, except a failed read, which stays an INFO.

## Adding a function

1. Add it to `FUNCTIONS` in `python/srv/services/rbac.py` with its category
   (and `starts_session=True` if it starts a session).
2. Grant it to the roles that need it in `_GRANTS`; the Administrator has it
   already. Custom roles do not get it until someone gives it to them.
3. Register the route with the function ID (`register(router, [(path,
   handler, methods, "area.action")])`).
4. Map the CLI command to it in `python/cli/command_functions.py`.
5. Add it to the matrix in `test_permission_matrix.py` and to the table above.
