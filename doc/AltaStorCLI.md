ABR CLI Command Reference v4.1 

AltaStor Backup & Replication CLI Specification (Job-Centric Schedule Shift) 

OVERVIEW 

abr is the command-line interface for configuring, executing, inspecting, and maintaining backup and recovery workflows. This edition implements a structural design: 

job: defines WHAT to protect (Virtual Machines), WHEN to execute (base scheduling heartbeats), HOW LONG to keep data (rolling operational retention and GFS archival milestones, and explicit rules for Full backup generations (Active or Synthetic Full windows). 

Semantic Model 

auth = session login/logout against the REST API 

user = accounts allowed to authenticate, each holding one role 

role = built-in roles and the functions each allows 

audit = the record of every command and user or role change 

notification = e-mail notifications (SMTP server, sign-in, recipients, events, deliveries), and the messaging platforms (Telegram, Slack, Discord, ntfy) through Apprise 

repo = backup storage targets 

inventory = virtualization discovery sources 

job = binding between workloads (VMs), schedule, operational retention, GFS, and repo 

session = runtime execution tracking of job runs 

backup = physical storage view (chains, sizes, compression, repository placement) 

restore = logical recovery workflows and restore points 

system = platform health, licensing, version 

Global Options 

abr [--output table|json] [--log-level debug|info|warn|error] 

Default output is table. Use --output json for automation and GUI integration. 

Selector Matrix & Canonical Rules 

Configuration Layer: [inventory, repo, job] prefer --name as primary selector; --id is supported for automation. 
Execution & Storage Layer: [session, backup] are primarily ID-based. Restore supports restore-point IDs plus source/target selectors such as --backup, --vm, --inventory, --target-host, and --datastore for full VM recovery workflows. 

CORE RULES (ENGINE MODEL) 

First run of any job always produces a Full backup (Active Full method).  

Subsequent runs default to incremental processing. 

Full backups (Active or Synthetic) occur exclusively on days of the week specified directly within the job configuration parameters. 

Synthetic Full is used when: the current day matches the job configuration for synthetic windows. 

Active Full is used when: the current day matches the job configuration for active windows. 

Rule of Priority: If a specific execution day is accidentally targeted for both Active and Synthetic execution within the job parameters, Active Full always takes priority. 

Admins can override engine selection manually via runtime flags such as --full (`--force-full` is accepted as a compatibility alias). 

Engine Execution & Priority Matrix 

Scenario / Condition 

Resolved Backup Type 

First execution of a job 

Full Backup (Active Full) 

Explicit manual override flag 

Active Full (via --full / --force-full alias) 

Scheduled Day: Active & Synthetic inside Job rules 

Active Full (Active overrides Synthetic) 

Scheduled Day: Synthetic Only 

Synthetic Full 

Standard Scheduled Day (No Full windows active in job) 

Incremental 

 

Retention & GFS Coexistence Model 

retention-days (Operational) manages a short rolling window of daily recovery points (e.g., 14 days). 

GFS (Long-term) flags specific scheduled Full backups to be frozen as Weekly/Monthly/Yearly milestones. A full that has a mark keeps it: a later full of the same week, month or year, a backup copy job's second copied full among them, does not take the mark over, so retention keeps the full that was marked first. In a period with no marked full yet the newest full of the period gets the mark, as before. The week (Monday to Sunday), month and year are those of the time zone of the job's schedule, or of the backup server's own time zone for a job whose schedule names none: a full made at 00:30 on the 1st belongs to the new month. A full keeps its mark when the zone changes (the schedule's time zone edited, or GFS counted in UTC by an older version): a period may then hold two marked fulls, and it still counts as one period. A forced full (abr job start --full or --synthetic) is a full like any other for GFS, but it never takes the mark from a full the job made on its own (its first run, a scheduled active or synthetic full): it gets the mark of a period that has no such full, and loses it when one is made later in the same period. 

Rule of Exclusion: When a Full backup point reaches the end of the operational window, it is NOT deleted if it carries an active GFS archival mark. 

It transitions exclusively to GFS lifecycle tracking. 

Safety Model 

Manual physical deletion of specific chains is executed via the backup layer (backup delete) with mandatory verification checks. GFS protection can be deliberately overridden with backup delete --force, which also releases the repository holding the chain once every protected chain in it is removed this way. 

COMMAND TREE 

abr 
├─ auth 
├─ user 
├─ role 
├─ audit 
├─ repo 
├─ inventory 
├─ job 
├─ inventory-backup 
├─ session 
├─ backup 
├─ restore 
└─ system 

AUTHENTICATION COMMANDS 

Every REST API call requires a session token. A session ends about 5 minutes after the last command ended (ABR_SESSION_TTL_SECONDS); it does not end while a command runs, however long that takes. The token is cached locally per --base-url and used automatically; ABR_TOKEN, if set, always wins over the cache. The cache and the trusted certificates are kept in files readable only by their owner (0600) from the moment they are created, in a configuration directory the CLI creates 0700 (an existing directory keeps its mode). 

abr auth login 

Description: Log in and cache a session token. Prompts for the password (or reads ABR_PASSWORD); --name falls back to ABR_USERNAME. An account with two-factor sign-in is then asked for the 6-digit code from its authenticator app, at a prompt that does not echo it; the code is never taken from a flag or an environment variable, which a shell keeps in its history. Without a terminal the code is read once from standard input, so it can be piped; with nothing there the login is refused with the error alone. An invalid, expired or already used code exits with code 5. Recovery codes, and setting up or turning off two-factor sign-in, are in the Web UI. 

abr auth login [--name <name>] [--print-token] 

Examples: 
abr auth login --name abr 
ABR_USERNAME=<user> ABR_PASSWORD='<password>' abr auth login 

--print-token: print only the token to stdout, for `export ABR_TOKEN=$(abr auth login --print-token)`. The session the CLI has cached is left as it was, so fetching a token for another account does not sign the CLI in as that account. 

abr auth logout 

Description: Invalidate the current session and clear the cached token. 

abr auth logout 

abr auth change-password 

Description: Change your own password. Prompts for the current and new password. The new password follows the same rules as for a new user and must differ from the current one. Invalidates your other sessions; this one stays valid. Without a terminal it reads both passwords from stdin, one line each (only the new one when ABR_PASSWORD gives the current one); with nothing on stdin it refuses (exit 2) and says so, e.g. "No new password: run the command in a terminal, or give the password on its stdin (one line)". 

abr auth change-password 

Note: 
Always acts on the current session's account, never another user's. abr auth login warns if the account is still on its default password. 

abr auth whoami 

Description: Show the signed-in user, their role, whether two-factor sign-in is on, and the function IDs that role allows. 

abr auth whoami [--output json] 

PERMISSIONS 

Every command runs one product function, named by a function ID such as job.start or backup.delete, and each command's --help ends with the one it needs ("Permission: job.start"). The server checks the signed-in user's role before it runs anything, for the CLI, --output json automation, the Web UI and direct API calls alike; see doc/RBAC.md for the roles and what each allows. 

A command the role does not allow is not run, and the CLI exits with code 7: 

Error: Permission denied: The Auditor role does not allow job.start (start a job). 

With --output json, stderr carries the machine-readable error: 

{"error": {"code": "permission_denied", "message": "...", "details": {"function_id": "job.start", "role": "auditor", "reason": "not_permitted"}}} 

A disabled account, or one without a valid role, cannot sign in (exit 7, code account_disabled or role_invalid). 

USER COMMANDS 

Manage accounts allowed to authenticate. Requires an existing session. The first user is created at startup from ABR_BOOTSTRAP_ADMIN_USER / ABR_BOOTSTRAP_ADMIN_PASSWORD, not via this command, and holds the administrator role. Every user holds exactly one role: administrator, backup_administrator, backup_operator, restore_operator or auditor. 

At least one enabled Administrator always remains: the last one cannot be demoted, disabled or deleted (exit 4, code last_administrator), even when two Administrators change each other at the same moment: the later change is refused. 

abr user add 

Description: Add a new user with a role. Prompts for the password; there is no --password flag. Without a terminal it reads the password as one line from stdin, so a script can pipe it in (printf '%s\n' "$PASSWORD" | abr user add --name alice --role auditor); with nothing on stdin, or a password shorter than 8 characters there, it refuses (exit 2) with one Error line and creates nothing. The name is 1 to 64 Latin letters, numbers, spaces, dots, underscores or hyphens and starts with a letter or number. The password is 8 to 128 characters, not only spaces, and not the user name. The full name is one line without control characters, at most 255 characters. 

abr user add --name <name> --role <role> [--full-name <text>] 

Example: 
abr user add --name alice --full-name "Alice Doe" --role backup_operator 

abr user edit 

Description: Change a user's login name, full name, role, enabled state, or password. A role change applies to the user's next request. A new login name keeps the user's password and sessions. --reset-password prompts for a new password (without a terminal: one line from stdin, refused with exit 2 when there is none) and ends the user's sessions; your own password is changed with abr auth change-password, which asks for the current one. Disabling a user ends their sessions and stops them signing in. 

abr user edit --name <name> [--id <id>] [--new-name <name>] [--reset-password] [--role <role>] [--full-name <text>] [--enable | --disable] 

Examples: 
abr user edit --name alice --role restore_operator 
abr user edit --name alice --new-name alice.doe 
abr user edit --name alice --reset-password 
abr user edit --name alice --disable 

abr user info 

Description: Show one user, with their role and whether they are enabled. 

abr user info --name <name> [--id <id>] 

abr user list 

Description: Show all users with their roles. Never includes password hashes. 

abr user list [--output json] 

abr user delete 

Description: Delete a user and invalidate their sessions. 

abr user delete --name <name> [--id <id>] 

ROLE COMMANDS 

The roles are built in and cannot be created, changed or deleted. 

abr role list 

Description: Show the roles, with how many functions each allows. 

abr role list [--output json] 

abr role info 

Description: Show a role's permission, allowed or disabled, on every function. A function a role does not list is disabled. 

abr role info --id <role-id> | --name <role-name> 

Examples: 
abr role info --id backup_operator 
abr role info --name "Restore Operator" 

abr role functions 

Description: Show every product function by function ID, with its category (read, operate, configure, destructive, administer, self-service). 

abr role functions [--output json] 

AUDIT COMMANDS 

abr audit list 

Description: Show the audit log, newest first: the time (UTC), the user and the role they held then, the function ID, the target, the result (allowed, denied or failed), the session the command started, and the interface it came from (cli, web or api). Every command from any interface is recorded, and every user or role change; reads the Web UI repeats in the background are not. A run the server starts on its own is recorded too, as user system with interface scheduler: a scheduled backup, copy or replication run (job.start), a backup copy or replication that follows another job, and each session of a scheduled verify (backup.verify, with the job in details). Its details say what started it (trigger: schedule, immediate, after-job, after-source, copy-backlog or copy-window) and, for a schedule, which one fired (schedule: Incremental, ActiveFull or SyntheticFull). A scheduled backup copy that has no source left is recorded as failed, with the reason. Passwords, keys and tokens are masked before a record is written. Records are kept for 365 days and at most 500,000 records, newest first, until an Administrator changes these limits with abr settings history set (GET/PUT /api/v1/system/history); with both limits off the log is kept for good. Each history clean-up (see abr session list) removes the records beyond either limit, and when it removed any it writes one record of its own (function system.history, user system, interface scheduler, with audit_removed and audit_cutoff in details), so a gap in the log is explained in the log itself. A change of the limits is recorded with the old and the new values. 

abr audit list [--user <name>] [--function <function-id | area.>] [--result allowed|denied|failed] [--since <iso>] [--until <iso>] [--limit <n>] [--offset <n>] 

Examples: 
abr audit list --result denied 
abr audit list --user alice --since 2026-10-01 
abr audit list --user system --function job.start 
abr --output json audit list --function job. --limit 500 

NOTIFICATION COMMANDS 

E-mail notifications: the SMTP server, how the backup server signs in to it (user name and password, or none), the sender and recipients, and the events that send e-mail; and the messaging platforms, Telegram, Slack, Discord and ntfy, sent through Apprise (/usr/bin/apprise, the apprise package), each added on its own with its own events. The Web UI's Settings > Notifications changes the same settings. See doc/Notifications.md. 

abr notification show 

Description: Show the settings (secrets only as set or not set), every event with whether it sends e-mail, and the last delivery. 

abr notification show [--output json] 

abr notification set 

Description: Change the settings; options left out keep their value. The server refuses the whole change, naming every problem by field, when a value is invalid or when notifications are on and a setting delivery needs is missing (exit 2). --password without a value reads ABR_SMTP_PASSWORD, or prompts; an empty value removes the stored password. The sender name (--from-name) is one line of at most 100 characters; --smtp-host is a host name of at most 253 characters or an IP address. 

abr notification set [--enable | --disable] [--smtp-host <host>] [--smtp-port <port>] [--security starttls|ssl|none] [--verify-tls | --no-verify-tls] [--timeout <seconds>] [--auth password|none] [--username <user>] [--password [<pass>]] [--from <address>] [--from-name <name>] [--recipients <a,b> | --add-recipient <a> --remove-recipient <b>] [--space-threshold <percent>] 

Examples: 
abr notification set --smtp-host smtp.example.com --smtp-port 587 --security starttls --auth password --username backup@example.com --password --from backup@example.com --recipients ops@example.com --enable 
abr notification set --disable 

abr notification test 

Description: Send a test e-mail now and report whether the SMTP server took it, or why not: smtp_connection_failed, smtp_tls_failed, smtp_auth_failed, smtp_sender_refused, smtp_recipients_refused or smtp_error, with the stage it reached (exit 1). The set options test a change without saving it. --to sends it to those addresses instead of the recipients, also while no recipients are saved; without --to at least one recipient must be saved. 

abr notification test [--to <addresses>] [any abr notification set option except --enable, --disable and the recipient options] 

abr notification history 

Description: The latest 50 deliveries, newest first: event, status (queued, retrying, sent, failed, cancelled), attempts, recipients and the error. Times are UTC. A delivery still queued or retrying when the server restarts is taken up again when it starts, once; one queued while the server starts, such as the notice of a clock jump, is not taken for one of them and goes out once too. One left waiting by an earlier version ends failed (interrupted). 

abr notification events list 

Description: The events that can send e-mail (job.failed, job.warning, job.succeeded, restore.failed, restore.succeeded, repository.low_space, system.clock_jump, tls.certificate_expiring, and the privileged actions backup.deleted, repository.removed, user.created, user.role_changed and repository.immutability_changed, which are off by default and name the user, the object, the new value and the time), whether each does, and its default. 

abr notification events set --enable <ids> --disable <ids> 

Examples: 
abr notification events set --enable job.succeeded,restore.succeeded --disable repository.low_space 

abr notification platforms 

Description: List the messaging platforms (telegram, slack, discord, ntfy), whether each is set up and on, and its last delivery, and say when Apprise, which sends them, is not installed. 

abr notification platforms [--output json] 

abr notification <platform> show 

Description: Show a platform's settings (the secret only as set or not set: Telegram's bot token with the bot's number, or the webhook or topic URL with its host, and ntfy's access token), whether Apprise is installed and its version, every event with whether it sends a message, and the last delivery. <platform> is telegram, slack, discord or ntfy. 

abr notification <platform> set 

Description: Set the platform up, or change it; options left out keep their value. Telegram takes --bot-token and --chats, the whole list of chats (at most 10): a number such as -1001234567890, or a public channel's @name, with a forum topic after a colon; the bot must be in each chat. Slack and Discord take --webhook-url: a Slack incoming webhook (https://hooks.slack.com/services/...) or a Discord channel webhook (https://discord.com/api/webhooks/...). ntfy takes --topic-url, https://ntfy.sh/<topic> or https://<your server>/<topic> (on ntfy.sh anyone who knows the topic can read it: make it long and hard to guess), and --access-token (tk_...) for a server with access control. A secret flag without a value reads ABR_TELEGRAM_BOT_TOKEN, ABR_SLACK_WEBHOOK_URL, ABR_DISCORD_WEBHOOK_URL, ABR_NTFY_TOPIC_URL or ABR_NTFY_ACCESS_TOKEN, or prompts; an empty value removes it. The server refuses the whole change, naming every problem by field, when a value is invalid, or when the platform is on and a setting or Apprise is missing, or Apprise cannot read the settings (exit 2). Its events are chosen apart from those that send e-mail. 

abr notification telegram set [--enable | --disable] [--bot-token [<token>]] [--chats <ids>] [--event-on <ids>] [--event-off <ids>] 
abr notification slack|discord set [--enable | --disable] [--webhook-url [<url>]] [--event-on <ids>] [--event-off <ids>] 
abr notification ntfy set [--enable | --disable] [--topic-url [<url>]] [--access-token [<token>]] [--event-on <ids>] [--event-off <ids>] 

Examples: 
abr notification telegram set --bot-token --chats -1001234567890 --enable 
abr notification slack set --webhook-url --enable 
abr notification discord set --event-on job.succeeded --event-off repository.low_space 
abr notification ntfy set --topic-url https://ntfy.sh/abr-alerts-7f3k9q2m --enable 

abr notification <platform> test 

Description: Send a test message now and report whether the platform took it, or why not: connection_failed, tls_failed, delivery_refused, delivery_failed, timed_out, apprise_missing, apprise_not_started, apprise_url_refused or apprise_failed, with the stage it reached (exit 1). --bot-token and --chats (Telegram), --webhook-url, or --topic-url and --access-token (ntfy) test a change without saving it. 

abr notification telegram test [--bot-token [<token>]] [--chats <ids>] 
abr notification slack|discord test [--webhook-url [<url>]] 
abr notification ntfy test [--topic-url [<url>]] [--access-token [<token>]] 

abr notification <platform> history 

Description: The platform's latest 50 deliveries, newest first: event, status, attempts, where it went (Telegram: the chats that got it; a retry goes only to the others) and the error. Times are UTC. 

abr notification <platform> remove 

Description: Remove the platform: its settings and secret are deleted and it sends nothing until it is set up again. Its delivery history stays. 

REPOSITORY COMMANDS 

Configure and manage backup storage targets for chains, metadata, and repository state. 

abr repo add 

Description: Create a backup repository. 

abr repo add --name <name> --type <local|smb|s3> [--path <path>] [--server <host/ip>] [--share <name>] [--username <user>] [--password [<pass>]] [--host-user <user> [--host-password [<pass>]]] [--description <text>] [--no-share] [--force] 

There is no nfs type: --type nfs is refused with what to do instead. To keep backups on an NFS export, mount it on this server and add the folder it is mounted at as a local repository (--type local --path <mount point>).

For --type s3: --bucket <name> [--prefix <key-prefix>] --region <region> [--endpoint-url <url>] --access-key <key> [--secret-key [<key>]] [--path-style | --virtual-host-style] [--verify-tls | --no-verify-tls] [--immutable <none|governance|compliance>] [--immutability-days <days>] [--immutability-retention <job|minimum>] [--create-bucket] 

The SMB password comes from ABR_REPO_PASSWORD, the host account's password from ABR_REPO_HOST_PASSWORD and the S3 secret key from ABR_REPO_SECRET_KEY, or is asked for interactively. A value typed after --password or --secret-key is still accepted, but every local user can read it (ps, /proc) while the command runs, and it stays in the shell history. The server stores both encrypted with its credential key (abr-enc:v1:, as inventory passwords) and never returns them: the API and repo info show only has_secret_key for S3. Without a usable credential key, repo add and repo edit refuse a new or changed password or secret key (503 credential_key_unavailable) and store nothing. 

A repository's --description (in repo add and repo edit) is free text in any script, Cyrillic and accented letters included, one line of up to the long-text limit without control characters (invalid_repository otherwise), as for a job; the repository name stays Latin. An inventory's description, set through the API, follows the same rule. 

A location that already holds sessions of a server, or its marker (.abr-catalog/repository, which repo add and repo verify write and which names the repository ID and the server using it), is reported: how many sessions of how many VMs, the server that wrote them and the repository ID; --output json gives it as found, with servers, every server that wrote there and when it last did. The location is searched once, for up to 10 minutes. When the search is cut short or fails, the marker alone still gives the ID and the server, and a warning says to register the backups with abr repo rebuild. The new repository takes that ID when the catalog has no repository with it, so the restore points, chains and jobs of a rebuild come back as they were; the ID is the one the manifests of its sessions name: the marker's only when a manifest names it too or when they name none (none can be read, or sessions of 26.11), the manifests' when they all name one other, and a new ID when they name several others. A location another server wrote into within the last two days is refused (409 repository_used_by_another_server): add it with --force when that server no longer uses it, as when this server replaces it, or when both are to use it. Every server is seen by what it wrote under .abr-catalog, the marker, its job definitions and its configuration backups, also when another one was added with --force since and the marker names that one; a server of 26.11 and earlier writes none of these and is not seen. abr repo verify warns of every other server that wrote into the repository within the last two days. 

An s3 repository signs in with its own access key and secret key, and with nothing else: both are required, and an AWS profile (which 26.12 and earlier took with --profile) or the AWS sign-in of the server's host is not used. A repository that an earlier version added without keys stays in the catalog with its restore points and is shown as unavailable with that reason. Backups, copies, restores, verification, retention and deletion on it fail or wait until it has its keys (409 repository_without_keys); it can still be renamed and described. Give it both keys with abr repo edit --name <name> --access-key <key> --secret-key: they are checked against the bucket, and everything goes on as before. 

Two repositories never share storage: a path inside, around or equal to another repository's is refused (409 repository_path_overlaps), and so is an s3 repository whose bucket and prefix are the same as, inside or around another's on the same endpoint (x/a against x/a, x/a/b or x; a sibling such as x/c or x/ab is fine). repo edit refuses moving onto another repository the same way.

An smb repository without --path is a share this server mounts itself (managed mode): --address `\\server\share` or `\\server\share\folder` (or --server and --share) names it, --username (user, `DOMAIN\user` or `user@domain`) and --password are the account it is mounted with, and the same account is the one Hyper-V hosts and Proxmox VE nodes open it with unless the repository has a host account. The server asks the mounts broker (altastor-backup-mounts.socket, run as root for each request) to mount it at /run/altastor-backup-mounts/<repository id>, with SMB 3.1.1 and encryption (seal), as the service user, and never writes the password to disk: it is kept encrypted in the catalog and handed to mount.cifs through a file descriptor. --username and --password are required, since an encrypted session needs an account; a domain may only hold Latin letters, digits, dots, - and _. A share that cannot be mounted is refused with the reason (for example a wrong user name or password, a folder the share does not have, a server that does not answer) and nothing is added. The share stays mounted while the server restarts. When the server starts, a share still mounted from the same address is kept, one mounted from another address is mounted again, and a missing one is mounted in the background, again after 30 s, 1, 2, 5, 10 and then every 15 minutes; until then repo list and repo info show the repository unavailable with the reason, and a backup or restore that needs it tries to mount it first. They answer at once while an attempt runs (mount.cifs may take up to 90 s for a server that does not answer), with the last attempt's reason and that an attempt to mount it is in progress. While it is not mounted its folder belongs to root and cannot be written to, so nothing lands on the backup server's own disk. Removing the server package unmounts every such share (shares in use are detached once nothing uses them); installing it again mounts them again from the catalog. An smb repository with --path is an SMB share for Hyper-V hosts: --address `\\server\share` (or --server and --share) names it as the hosts reach it, --path is the folder this backup server mounts the same share at, and --username and --password are the account the hosts open it with. Such a share may lack an account, and then only vSphere jobs use it: the inventory's account is never lent to a repository's share, so Hyper-V and Proxmox VE jobs on it are refused when they are added or edited (422 repository_without_account), and a run of an existing one fails at its start, both naming abr repo edit --username --password. --username without --password, and --password without --username, are refused. repo add, repo edit and repo verify check that --path is that share: an SMB (cifs) mount of `//server/share`, or a folder this backup server itself shares under that name in Samba. A folder on the backup server's own disk, or a mount of another share or server, is refused with what is mounted there instead; an NFS export of the same server is accepted with a warning, since it cannot be matched to the share. POST /api/v1/repositories/test-smb runs the same check without adding the repository; without a path it checks a share this server would mount itself, the way repo add does: it mounts the share with the account at a trial point of its own, writes a test file, unmounts it again and answers success, or refuses the share with the error the mount gave (422 share_mount_failed) as repo add does. The API description (/openapi.json) lists these refusals for POST /api/v1/repositories, PATCH /api/v1/repositories/{id} and POST /api/v1/repositories/test-smb: 422 with the error body, validation_error, invalid_repository and share_mount_failed with the mount errors 13, 2, 113 and 111. POST and PATCH also list 422 repository_validation_failed, the refusal of a repository that fails its checks, whose error.details.checks lists each check with its name, status (ok, warning, failed or skipped) and message, and for share_mount the share, the path and what was found there instead; test-smb answers such a share with 200, status error and the same checks. metadata.managed_mount is a documented field of the repository answer. The account is checked where it is used: when the share, --username or --password is set or changed (repo add, repo edit, POST /api/v1/repositories/test-smb), a Hyper-V host (one whose jobs write to the repository first) opens the share with it, and an account or password the host refuses is refused with the host's reason. When no Hyper-V inventory is registered, or no host answers within ALTASTOR_SMB_ACCOUNT_CHECK_SECONDS (20 s by default), the change is saved with a warning that the account was not checked. Adding or editing a repository does not read its stored backups; repo verify does. The same check runs while the repository is in use: when the share is no longer mounted at --path (for example the mount did not come back after a reboot, so the folder is an empty one on the backup server's own disk), repo list and repo info show the repository unavailable with that reason and no capacity, and nothing runs on it. Backups, backup copies, synthetic fulls and restores fail at once with a message that names the share and the folder; backup delete and repo rescan are refused (409 repository_share_not_mounted), so restore points stay in the catalog and are not marked missing; job retention leaves those chains alone and exits non-zero naming the cause; restore points waiting for deletion wait. Once the share is mounted again, everything goes on as before. An smb repository on another server may have a second account, the host account: --host-user and --host-password (or ABR_REPO_HOST_PASSWORD). The hosts then get only the host account, for backups, restores and replicas, while --username stays on this server; the host account needs share permission Change and Read on the repository's folder, must differ from --username (user names that may be one account, such as `CORP\abr` and `abr@corp.example.com`, are refused), and needs the repository's own account with it. Its password is stored encrypted like the other and never returned. Before a host account is taken, the share is checked for locked sessions, all over SMB: repo add, a repo edit that changes the share, an account or a password, POST /api/v1/repositories/test-smb and repo verify make a folder abr-lock-check-<hex> in the repository's folder with a job folder, a VM folder and a session in it as the repository's account, open the session for the host account, which writes a file and a folder into it, and lock it. The host account must not change the permissions of the file it wrote (share permission Full allows that), nor write into the repository's folder, the job folder or the VM folder; after the lock it must read the session and be refused an overwrite, a delete, a rename, a new file, a permission change and a delete with backup intent (an account with backup or restore privileges, such as a member of Administrators or Backup Operators, passes over every lock). The probe folder is deleted at the end, after a failed check too; one that cannot be deleted is named in a warning. A share that fails the check is refused (422) with the first unmet expectation and its fix, and nothing is stored; repo verify reports it as an error. A passed check keeps the SIDs of both accounts in the repository (metadata.lock_sids), which backups use instead of looking them up while the account names stay the same; repo verify renews them. The CLI waits up to 15 minutes, with an elapsed-time indicator when the console is a terminal, for repo add of an smb repository, of a local one added with --no-share and of one with --host-user, and for a repo edit of an smb repository's share, account or password. With a host account each backup session is locked against the hosts once its backup is written; repo info shows session_lock with enabled, the account the hosts use, sessions (how many are locked, pending and failed) and a sentence that says whether they can change the backups. For a Hyper-V or Proxmox VE backup the server makes the session folder, adds an entry that lets the host account modify it and what is written in it, and once the manifest is written takes every right to change the session away from the host account, keeping Read & execute, and takes ownership of each folder and file as the repository's account; it reads everything back and records the session as locked. It works with smbcacls and rpcclient (package smbclient) as the repository's account and never sends an owner it does not set. A lock that fails keeps the backup with a warning (session_lock_failed); the server tries again when it starts and every ALTASTOR_SESSION_LOCK_RETRY_MINUTES (15 by default), and the same pass locks the sessions the repository held before it got its host account and the backup copies and synthetic fulls this server wrote itself. A VMware backup locks its session itself once the manifest is written, and a lock that fails ends its session with the same warning. abr backup info shows the SESSION LOCK of each restore point (locked or failed). When the hosts cannot write into an open session, the backup's error ends with the cause the server finds by writing into the session as the host account: a password the file server refuses, a share the account may not open, a session that is not open, or a share permission that only lets it read. Removing the host account unlocks nothing. A local repository this server shares takes no host account: abr repo share protect on locks its sessions against its share account instead. A local repository is a folder of the backup server and takes no --server or --share; the server shares it over SMB itself right away, as abr repo share add does, so Hyper-V hosts can back up into it, and prints the share and its account. --no-share adds it unshared. When the share cannot be made (no Samba, the shares broker is not running, a folder that does not belong to the service user or whose name holds %), the repository is added unshared with a warning that gives the reason; share it later with abr repo share add. 

Example: 
abr repo add --name MyLocal --type local --path /mnt/backup 
ABR_REPO_PASSWORD='...' abr repo add --name MyNas --type smb --address '\\\\nas\\backups\\vm' --username '<user>@<domain>' --password 
abr repo add --name MySmb --type smb --path /mnt/hv --address '\\\\backup01\\hv' --username 'CORP\\backupsvc' --password 
ABR_REPO_SECRET_KEY='...' abr repo add --name MyWorm --type s3 --bucket backups --region <region> --endpoint-url https://s3.example.com --path-style --access-key <access-key> --immutable governance --immutability-days 30 

Note: a local path that is world-writable is refused - its directory mode is the 
only thing keeping other accounts on the host away from the backup data. Restrict 
it to 750, the mode the product uses for its own storage, and add it again. 
A local folder that the group may write into or others may reach, such as one of mode 
755, is narrowed to 750 by repo add, repo edit, repo verify and repo rescan, which 
say so: abr-vmdk-tool opens no other. A folder the server 
may not change is kept, with a warning that names the chmod. The folder of an smb 
repository that an admin shares by hand keeps the group's write, which its hosts may need, 
and the server tells abr-vmdk-tool so (--group-write), so rescan and rebuild work; with 
disk tools that do not take that option it is warned of as above. Others must have no 
access to it either way. Inventory backups and configuration backups need neither: they go 
into folders of their own, .abr-inventory and .abr-catalog, that the disk tool makes at mode 750. 
abr-vmdk-tool reads a backup only from a folder of mode 0750 or stricter (no write for 
the group, nothing for others), the repository's own folder of such a repository excepted; the server makes every backup folder 0750 itself, but 
on an SMB share every folder gets the mount's dir_mode, so a path on an SMB mount whose 
folders have a wider mode (dir_mode=0770 or 0755) is refused (422 repository_folder_mode) 
at repo add and when repo edit moves a repository there: mount the share with 
dir_mode=0750, as the server does for the shares it mounts itself. 

A repository is checked against its storage before it is registered, and refused if it 
cannot be used: the endpoint has to answer, the credentials have to authenticate, and the 
target has to survive a write, a read-back and a delete. A local path has to exist and be 
readable and writable by the service account (a folder it can only read is added when it holds 
backup sessions, read-only, to rebuild, restore and browse them; see ServerStateRecovery.md), 
and may not be the server's state folder 
(/var/lib/altastor-backup, with the credentials key and the catalog identity), the service 
account's home folder or a folder above either, whatever other repositories exist: repo add, 
and repo edit when it moves a repository there, refuse it (422 repository_path_in_server_state); 
a folder inside, such as the Initial Repo's, is fine. Nothing is created when a check fails, and 
the outcome is kept on the repository - repo list and repo info report a repository whose 
last check failed as unavailable rather than as healthy, until repo verify passes again. 

An s3 repository that is refused names the check that failed and why, the same way in repo add, 
repo edit, repo verify and POST /api/v1/repositories/test-s3 (the web console's Test connection): 
credentials (the S3 server does not know the access key, or the secret key does not belong to it), 
region (the server refused the region; the region it expects is named when it says so), 
endpoint_tls (TLS failed: the endpoint answers in plain HTTP, or its certificate is not trusted), 
bucket_exists (the bucket does not exist), bucket_access (the server denied the key the bucket 
without saying whether the bucket exists; Garage answers a missing bucket this way), 
read_permission and delete_permission (the key may write but not read back or delete; the test 
backup it could not delete is named), and connectivity with the server's own words for anything 
else. When the storage tool gets no reason from the server (an S3 server answers a refused 
HEAD request without a body), the server asks the bucket once more with a signed read-only 
listing under a prefix that does not exist, and takes the reason from that answer. The bucket and region 
checks say ok only after the S3 server accepted them. Test connection checks a bucket without 
creating it and answers HTTP 200 with status error and the failed check; a request it cannot 
run at all (a missing or malformed field) is 422. A bucket name has to follow the S3 naming 
rules (3 to 63 lowercase letters, digits, dots and hyphens, starting and ending with a letter or 
digit, no two dots in a row, not an IP address), and a prefix may not hold an empty, . or .. part 
(a//b); slashes around a prefix are dropped (/lead is lead). Both are refused at once with 422 
invalid_repository; a repository added before these rules keeps its name through repo edit. 

--create-bucket creates the S3 bucket when it does not exist; without it a missing bucket 
is refused. Object Lock can only be turned on while a bucket is being created and --create-bucket 
does not turn it on, so a bucket created this way can never hold immutable backups, and 
--create-bucket is refused together with --immutable. Outside of --create-bucket a bucket is 
never created: a backup written to a repository whose bucket has disappeared fails instead of 
silently starting a new empty one. When the storage refuses to create the bucket, the message gives the 
storage's own reason: a key that may not create buckets fails bucket_access and needs that permission 
(s3:CreateBucket), or the bucket is created in the storage's console and --create-bucket left out. 

S3 OBJECT STORAGE IMMUTABILITY 

--immutable and --immutability-days hold every new backup under S3 Object Lock; both are required together. governance can be lifted with the BypassGovernanceRetention permission, compliance by nobody at all until it expires. 

Object Lock can only be enabled when a bucket is created - never added later, and never on a bucket AltaStor provisions itself. Enabling immutability on a bucket that cannot deliver it is refused, naming the failing check. 

The lock a backup is written under is derived from the job, not from --immutability-days 
alone. A restore point stays valid only while the rest of its chain does, so the lock has to 
reach the moment the whole chain stops being needed: the next full backup, plus the job's 
--retention-days. Every point of one chain therefore lands on the same date, and the chain is 
freed in a single pass. --immutability-days is the floor under that figure, for an environment 
with a fixed minimum of its own; it is not added to it. --immutability-days must be between 1 
and 36500. 

A job with weekly full backups keeping 30 days writes a 37-day lock on the day of the full and 
a 31-day lock on the day before the next one - both expiring on the same date. With monthly 
full backups the same job writes 61 days, because the chain genuinely lives that long. 

The lock is only ever recalculated when the answer grows: a full backup that did not run when 
it was due, a longer --retention-days, a changed full-backup schedule, or a raised 
--immutability-days. A job running to schedule with settings left alone never has its stored 
locks rewritten. ALTASTOR_S3_BLOCK_GENERATION_DAYS is the fallback used in place of the cycle 
when the date of the next full backup cannot be determined. 

--immutability-retention decides what the period counts from. job, the default, uses the 
figure above; minimum ignores both the job retention and its cycle and uses --immutability-days 
alone. A job keeping 13 days with weekly full backups on a repository set to 7 writes a 20-day 
lock under job, and a 7-day lock under minimum. 

The period runs from each backup's own creation, and stored restore points keep the lock they were written with - repo apply-immutability puts them under the current setting - until a newer backup is written into their chain: that backup extends the lock of the points it depends on to its own, under job and minimum alike and also after repo edit changed the period, so a chain is never held shorter than its newest point. The server then reads back how long the storage holds the chain's full backup; when the storage refused the extension, holds the full shorter or cannot be read, the backup still completes with a warning that names the restore point and the repo apply-immutability command, and the catalog keeps the date the storage really holds. Retention can be lengthened, never shortened or removed. An --immutability-days longer than the job's --retention-days locks data past the point the job still needs it and is paid for either way; repo add/edit warn when that happens. 

abr repo share 

Description: Share a local repository's folder over SMB from this server, for example so Hyper-V hosts can back up into it, and list, check or remove those shares. add makes a hidden share (abr-xxxxxxxx$) open only to a Samba account the server generates (abr-smb-xxxxxxxx); its password is kept encrypted and is never printed, and the repository is an SMB repository from then on, whose share, account and password cannot be edited by hand. del removes the share and the account and keeps the backups; it is refused while Hyper-V jobs back up into the repository. add and del are refused while a session uses the repository. show lists every local repository with its share (\\<server>\<share>) or none, by the server Hyper-V hosts are given for the share: the name set in ABR_SHARES_SERVER_NAME (in the server's environment; every Hyper-V host and this server must resolve it), else this server's address toward the first Hyper-V inventory it has a route to, or the address of its default route, so that a host that cannot resolve the server's name still opens the path. abr repo add and abr repo info show the same server. A value of ABR_SHARES_SERVER_NAME that is not a host name or an address is refused with 409 invalid_share_server_name, and Hyper-V backups and restores into the share fail with the same reason. check writes, reads back and deletes a test file through that path with the share's account. A check that fails exits 4 (409 repository_share_check_failed) and names the cause it can tell: a folder that belongs to another account than the service user (for example after a chown -R or a restore from elsewhere), with the owner and the chown -R that gives it back, since Samba writes into the share as the service user and Hyper-V backups into it fail too; an smbd on this server that does not answer; or a share account Samba refuses, by name; smbclient's own message follows in brackets. abr repo remove of a shared repository removes its share too. A local repository is shared when it is added (abr repo add without --no-share), the Initial Repo included. The server never runs as root: the Samba side is done by the shares broker, which systemd starts as root for each request (altastor-backup-shares.socket); it refuses the server's state folder (/var/lib/altastor-backup, with the credentials key and the catalog identity, or the folder ABR_CREDENTIAL_KEY_FILE names in /etc/altastor-backup/server.conf), the service user's home folder and every folder above them, whoever owns them, while a folder inside, such as the Initial Repo's /var/lib/altastor-backup/repository, is shared (share check and repo verify name such a folder on a share made before this refusal; remove it with abr repo share del); a folder that does not belong to the service user, a folder whose path holds a line break or another control character, or ends with a space or backslash (the Samba configuration cannot hold it as one line), or holds two spaces in a row (Samba reads them as one, so the share would serve another folder); a folder whose path holds % (Samba reads it as a macro, such as %U for the connecting account, so the share would serve another folder; share check and repo verify name it on a share made before this refusal), an Active Directory domain controller, a registry configuration, a passdb other than tdbsam, and an smbd that is not running, which it never starts. When the server starts it puts back any share the catalog records but Samba no longer has (after the package was installed again, or the section was removed by hand) with the same name, account and password, after removing a share of the same folder that no repository of the running catalog records (one a start on another catalog made, for example), with its account and the ACL entries that account had on the folder; a share is closed for good only with abr repo share del. It also puts back the line of /etc/samba/smb.conf that includes /etc/altastor-backup/samba-shares.conf when the line is gone (a Samba upgrade answered with the package maintainer's smb.conf, or an administrator's rewrite of the file), since Samba then serves none of the shares and every Hyper-V backup into them fails; the shares broker adds it, validates the configuration with testparm and reloads smbd. abr repo share check and abr repo verify say when Samba no longer serves a share and why (smb.conf no longer includes the shares file, or the shares file has no such share), and that the server puts it back when it starts; a repository whose share is not served stays available to the server itself, so VMware backups into its folder go on. When add fails after the account was made, the Samba configuration is put back and the account removed from Samba (pdbedit, else smbpasswd) and from the system; if Samba does not let it go, the error says the account is left, and its system account is kept so that it can still be removed. del removes the share even then and logs the account it could not remove. Removing the package closes every share and removes the abr-smb-* accounts the server made, after taking their ACL entries off the shared folders; installing it again makes each share and its account again from the catalog, with the same password, and gives a protected share its ACL entries again. protect on moves a share to the protected mode, in which its backup sessions are locked against the hosts: Samba serves the share as the share account itself instead of as the service user (no force user; inherit owner = unix only, inherit acls = yes, create mask 0660, directory mask 0770, map archive = no), so everything the account writes still belongs to the service user, and POSIX ACLs decide what the account may do. It gets Read & execute on the folder and everything in it, which locks every session already there at once (the lost+found of a file system whose root is the repository is left out when it belongs to another account and the service user cannot open it, as in the listing of the repository: it holds no backups), and an entry that only lets it pass on each folder above the repository that belongs to the service user and lets other accounts nothing (the Initial Repo's /var/lib/altastor-backup, for example), since Samba opens the share as that account; a folder above of another owner that other accounts may not pass is refused with the setfacl command that opens it. For each Hyper-V or Proxmox VE backup the server then makes the session folder setgid 2770 with ACL entries that let the share account write into it and into what it makes there, limits the account to Read & execute on the session folder once the hosts have written the backup (2750, as the disk tool wants it for the manifest), and once the manifest is written limits the account to Read on every folder and file of the session and others to nothing, which leaves folders 2750 and files 0640, as it does for the sessions it writes itself (VMware backups, backup copies, synthetic fulls); a lock that fails keeps the backup with a warning and is tried again, as for a repository with a host account. The repository's file system must keep POSIX ACLs (ext4 and XFS do, ZFS with acltype=posixacl); protect on tries first and refuses one that does not (409 repository_share_not_protected). After the move protect on runs the check of a protected share, and puts the share back as it was when the check fails; a protect on refused before the move, for example on a file that belongs to root, takes back the entries it has given the account. That check replaces the test file of check while the share is protected: the server makes a probe folder abr-lock-check-<hex> with a job folder, a VM folder and a session, opens the session, writes a file and a folder into it through the share as its account, makes sure the account may not write into the repository's folder, the job folder or the VM folder and that what it wrote belongs to the service user, locks the session, and the account must then read it and be refused an overwrite, a delete, a rename, a new file and the removal of a folder; the probe is deleted at the end. protect off moves the share back and takes every entry of the share account off the folders again, with a warning that the account may change and delete every backup once more; the restore points no longer show a lock state until protect on locks the sessions again; the folders are left no wider than 0750 and the files than 0640, as del and the package removal leave them too, so the backups written while the share was protected still verify and restore. Both are refused while a session uses the repository (409 repository_share_busy), and the CLI waits up to 15 minutes for them. Over REST both are PUT /api/v1/repositories/{id}/share/protection with {"protected": true} or false; its API description (/openapi.json) lists every refusal with the error body: 404 repository_not_found, 409 repository_not_shared and repository_share_busy (error.details.sessions names the sessions) for both, 409 repository_share_not_protected, repository_share_check_failed and smbclient_missing for true only, 409 repository_share_refused, and 422 validation_error. show has a PROTECTED column, and abr repo info says in session_lock whether the sessions are locked. del, protected or not, and abr repo remove of a shared repository take the account's entries off the folder, everything in it and the folders above it that belong to the service user before the account goes, and the server puts a protected share back in its mode when it starts. Without the broker the command exits non-zero with 503 repository_share_unavailable; a refusal is 409 (exit 4). Permissions: show repository.view, add, del and protect repository.edit, check repository.verify. 

abr repo share show [--output json] 
abr repo share add --name <name> | --id <id> 
abr repo share del --name <name> | --id <id> 
abr repo share check --name <name> | --id <id> 
abr repo share protect on|off --name <name> | --id <id> 

Examples: 
abr repo share show 
abr repo share add --name "Local-Repo-1" 
abr repo share check --name "Local-Repo-1" 
abr repo share protect on --name "Local-Repo-1" 
abr repo share del --name "Local-Repo-1" 

abr repo list 

Description: Show all configured repositories. 

abr repo list [--output json] 

abr repo info 

Description: Display repository details. 

abr repo info --name <name> [--id <id>] 

abr repo edit 

Description: Update repository settings. 

abr repo edit --name <name> [--path <path>] [--server <host/ip>] [--share <name>] [--username <user>] [--password [<pass>]] [--host-user <user> | --no-host-user] [--host-password [<pass>]] [--description <text>] [--default | --no-default] [--new-disk] 

Options left out keep their value. An option given with its current value is accepted and changes nothing, for every repository type, so a script can give the whole desired state each time; an edit with no option at all is refused (invalid_repository, "repo edit requires at least one editable option"). 

--default makes the repository the default one, where abr job create stores when neither --repository nor --repository-id is given; the previous default stops being it. --no-default leaves no default. At most one repository is the default; abr repo list shows which. The server makes the Initial Repo the default when it creates it and no other repository is. 

--new-disk takes the folder of a repository as it is now, after its disk was replaced for good or its backups were moved to another file system (see Disk that is not mounted under abr repo verify). The repository is checked as at repo add and gets its marker, and the restore points whose files are not there are marked missing, so the next backup of their VMs is a full one; the answer says how many. It is refused for a repository that is not a folder of this server, and changes nothing about a repository whose disk is in place. 

--path is refused while backup chains are in the repository (409 repository_has_backups) and while a session uses it or waits to (409 repository_in_use): the session goes on writing into the old folder. So is another --bucket of an s3 repository; another --prefix is accepted, since each restore point keeps its own address. 

A session keeps the repository it was queued for when its job is moved to another one with abr job edit --repository: its backup goes there and is recorded there. Should that repository be gone all the same, the session fails and says so, and nothing is written to the disk of the server instead. 

For an smb repository the server mounts itself, a new --address, --username or --password is first mounted at a separate point (/run/altastor-backup-mounts/<repository id>.trial); only when that works is the share unmounted and mounted again with the new settings, so a typo leaves the repository as it was. The trial mount is unmounted after the check, or detached when something still uses it. A new password that cannot be stored (503 credential_key_unavailable) is refused before the share is touched, and so is a new managed repository. When the edit is refused after the swap (for example an account a Hyper-V host refuses), the share is mounted again with the settings the catalog keeps; if those no longer work, the repository is unavailable with the reason and the server keeps trying. The change is refused while sessions use the repository (409), while the share is in use (409 repository_share_busy), and when the repository holds backups and none of them is on the new share (409 repository_share_mismatch), since the address would then point at other data. Such a repository takes no --path. abr repo remove unmounts its share, and is refused while the share is in use (409 repository_share_busy). An unmount the system refuses as busy is tried again every quarter second for 5 seconds before that, since a share nobody uses can be held for a moment, for example while MongoDB's diagnostics read the size of every mounted file system over a slow link; this holds for repo remove, repo edit and the remount of repo add --force too. For an smb repository, --address or --server and --share change the share Hyper-V hosts reach it by, which it cannot be without, and --username and --password the account that opens it; --username "" removes it, after which only vSphere jobs use the repository. --host-user gives it a host account or another one, which needs its own --host-password; --host-password alone changes the password of the current host account, and --no-host-user removes the host account, after which the hosts get the repository's account again, new sessions are not locked, and the restore points no longer show a lock state; a host account given again, the same or another, locks every session again for it in the background. A changed host account is checked from a Hyper-V host as the account is. A new --username needs its own --password (the stored password belongs to the old account and is not carried over), and --password needs an account; --password alone changes the password of the current account. --path may be changed after the repository is added, but only while it holds no backups (otherwise 409 repository_has_backups), not to a folder inside or above another repository's (409 repository_path_overlaps), and only to a folder that passes the same share check as repo add. A local repository takes no share. 

For an s3 repository: [--bucket <name>] [--prefix <key-prefix>] [--region <region>] [--endpoint-url <url>] [--access-key <key>] [--secret-key [<key>]] [--path-style | --virtual-host-style] [--verify-tls | --no-verify-tls] [--immutable <none|governance|compliance>] [--immutability-days <days>] [--immutability-retention <job|minimum>] 

Example: 
abr repo edit --name MyWorm --immutability-days 60 
abr repo edit --name MyWorm --immutable none 

--immutability-days alone changes the period; --immutable alone switches mode and keeps the period; --immutability-retention alone switches what the period counts from; --immutable none turns it off. A repository holding non-immutable backups can be switched at any time - existing restore points stay unprotected until repo apply-immutability. 

abr repo remove 

Description: Remove a repository reference from management. Rule: repo remove NEVER deletes physical data, it only unlinks it from ABR. It is refused while a job writes into the repository (409 repository_in_use) and while a session uses it or waits to, also when its job was moved to another repository meanwhile (409 repository_in_use, with the sessions in details; wait for them or stop them with abr session stop), while backup chains are in it (409 repository_has_backups), and while a backup copy job reads from it (--source-repo; 409 backup_copy_source_in_use, naming those copy jobs): take it out of their sources with abr job edit --source-repo, or delete them first. 

abr repo remove --name <name> [--id <id>] 

abr repo rescan 

Description: Refresh repository metadata and catalog state. A restore point whose stored data is gone is marked `missing`, in a file repository also one whose disk index (.abri) is left without its data file (.abrd), and every restore point that builds on it is marked `chain_broken`; restore start refuses both. Once the data is back, the next rescan marks them `available` again. An incremental linked to no earlier restore point, as abr repo rebuild registers one whose full backup is lost, stays `chain_broken` (and becomes so when it was marked `available`) until the point it builds on is back: once its session is put back and abr repo rebuild registers it from that session under its own restore point ID, the next rescan links the incremental to it and marks it `available`. Rescan registers no backups by itself: it counts the session folders of the repository that the catalog does not know, as the disk tool lists them in file and S3 repositories alike, and when there are any it says how many and prints the command that registers them ("Note: ... abr repo rebuild --name <name>"); --output json gives them as sessions_not_in_catalog and import_hint. Rescan and verify also save the manifests the repository did not take when their sessions ended (pending_manifests), and give the sessions of 26.11 and earlier their manifest.abrm, which the disk tool writes from their manifest.json (migrated_manifests); the sessions that could not be are named. When the sessions cannot be listed, rescan says why ("Warning: ..."), in warnings with --output json. The CLI waits until the server has gone through the whole repository, however long that takes, with an elapsed-time indicator ("Rescanning repository... Ns elapsed") when the console is a terminal. The server lists the backups of the repository in one run of the disk tool, not one run for each session folder, and looks into a session folder on its own only for a backup that listing does not show.

abr repo rescan --name <name> [--id <id>] 

abr repo show-jobs 

Description: Show the job definitions a repository holds. The server writes them into every repository, as the metadata object .abr-catalog/<server ID>/jobs-<UTC time>: its jobs with their VMs, inventory, repository, schedules, retention and GFS policy, verification, compression and whether they encrypt, its inventories with their kind, address and cluster nodes, its repositories with their location, and the sessions whose restore points carry GFS marks or sit in the recycle bin. They never hold a key, a password, a secret key, a token, a user name or an access key ID. They are written after backups, at most every 15 minutes, and once a day (a last write dated later than the server's clock, as after the clock was set back, counts as long ago), held under Object Lock in an S3 repository that holds its backups so, and the newest 14 of each server are kept; one still held stays until its hold ends and is not tried before. A server without jobs writes none. abr repo rebuild reads them. The command shows the newest document of each server that wrote some (one dated later than the server's clock, as written while the clock was ahead, after the others), a line for each job in the words of its type: the VMs, inventory, repository and retention of a backup job, the inventory, repositories and number kept of an inventory-backup job, the repositories and number kept of a config-backup job; --output json gives them whole. API: GET /api/v1/repositories/{id}/job-definitions. Permission: repository.view. 

abr repo show-jobs --name <name> [--id <id>] 

abr repo rebuild 

Description: Register the sessions of a repository that the catalog does not hold, as after the loss of the catalog database, the restore of an older configuration backup, or a repository moved from another server. The server lists the whole repository with one call of the disk tool and reads the manifests of the new sessions with another (meta_load --recursive); a third (info --recursive) gives the exact size of the disks of sessions whose manifests only round it and, in an S3 repository with Object Lock, until when each point is held. When only a few sessions are new, or with a disk tool without --recursive, the manifests are read one a call, a few at a time (ALTASTOR_REBUILD_READ_THREADS, 4 by default). A repository whose folder is the root of a file system (the mount point of a disk of its own) and holds a lost+found the server cannot open, as ext4 makes it for root, is listed folder by folder without it, and its manifests and disk backups are read so too when the root holds none of its own; any other folder the server cannot open still fails the rebuild with its name. It writes nothing into the repository, and a second run registers only what is still missing. Each restore point keeps the ID, job ID and session ID its manifest names; a session of 26.11 or earlier, whose manifest names no point ID, gets an ID derived from the repository and the session (UUID5), the same in every run. Chains are built by job and VM, never by folder: an incremental links to the restore point its manifest names, else to the session it names as its parent, else to the newest earlier session of its job and VM (named in the report as a link by time), and each link is checked: the parent is older, holds every disk the session continues with the same capacity, and for Proxmox VE was taken of the guest with the same SMBIOS UUID. A session with no checked parent is registered with status chain_broken, a session whose disk backup lacks its index (.abri), or in a file repository its data file (.abrd), as missing and its incrementals as chain_broken (the report says "registered as missing: no index of disk backup(s) ..." or "no data file of disk backup(s) ..." for a session read from its manifest); a folder without a manifest (orphan) or with a manifest the tool cannot read (unreadable) is listed and not registered. Each point gets its backup session back under its own ID, trigger recovered. A job or inventory the points refer to and the catalog lacks comes back from the job definitions the repository holds (abr repo show-jobs), the newest of any server first, those dated later than the clock last: the job with its name, VMs, schedules, retention, GFS and verification policy, and the inventory with its name, kind and address, both without credentials; the sessions they list get their GFS marks and recycle bin states back, a point in the bin kept at least 7 more days. What they do not name comes back as a placeholder from the manifests: the inventory with its name and kind, no address, and when the repository holds an inventory backup of it (abr inventory-backup list), with the name, cluster and nodes the envelope of the newest one gives, which needs no password; the job with its name (or "Recovered job <ID>"), VMs, repository, compression and encryption, and no schedule. Either job is disabled and marked recovered; it does not start (409 recovered_job_not_ready), and its retention deletes nothing, until abr job edit --enabled enables it, which needs the inventory completed with abr inventory edit, for an encrypted job its key, and for a job without definitions a full backup schedule and --retention-days. With --use-config-backup the password of a configuration backup of the repository is asked for, or read from ABR_EXPORT_PASSWORD. It is the newest one of the server, --previous the one before it, or --backup the one of that name (abr system config-backups lists them). The server is this one when it has written one there. A server that holds no restore point, as a new one that replaces a lost server, takes the one of the only other server; in any other case the command is refused (409 config_backup_server_needed, which names the servers, their IDs and their newest) until --from-server names the server by its ID or host name, or --adopt-server does. The restore points, sessions, jobs and inventories it recorded for the session folders still in the repository come back from it as they were, with their keys, GFS marks, recycle bin states and credentials, without reading their manifests, and only the sessions taken after it are read. Jobs that come back from it are disabled; users, roles and server settings are restored by abr system import --repo only. Sessions written by another server are skipped (foreign); a server that holds no restore points yet goes on as the server that wrote them: the one that wrote the configuration backup, or the one --adopt-server names (409 server_has_points otherwise). Points are registered under the ID of this repository record, also when the manifests name another one, which the report lists; such a point's details name this repository and its chain here, and a restore reads its disks where the session lies now, also when the repository was copied to another path, S3 bucket or prefix and the manifests name the folders or keys their writer used. The report gives the sessions by class (complete, partial, orphan, foreign, unreadable), the points registered from the configuration backup and from manifests, the chains, the jobs and inventories recreated with their source, the encrypted chains without a key, the links by time and the sessions without a parent; --dry-run gives it without changing anything. The command exits 4 when a session was unreadable or had no parent, with --output json too. With --all the repositories are rebuilt (or checked with --dry-run) one after another in the order of abr repo list; one that cannot be, such as a repository whose folder is gone or whose share is not mounted, is named with its error and the others still are: the table says "Error: Repository <name> was not rebuilt: ..." and ends with "Rebuilt <n> of <m> repositories; not rebuilt: <names>", and --output json gives the reports on stdout and each error on stderr with its repository_id and repository_name. The command then exits with the code the first such error gives alone. API: POST /api/v1/repositories/{id}/rebuild with {"dry_run", "config_backup_password", "config_backup", "from_server", "adopt_server_id", "wait"}; a rebuild runs as a session of type repository-rebuild whose result holds the report. Permission: repository.rebuild (Administrator, Backup Administrator); with --use-config-backup, --dry-run included, also system.import (Administrator). 

abr repo rebuild --name <name> [--id <id>] [--dry-run] [--use-config-backup [--previous | --backup <name>] [--from-server <server>]] [--adopt-server <server id>] 
abr repo rebuild --all [--dry-run] 

abr repo cleanup 

Description: Remove orphaned sessions from a repository: session folders that hold disk backup data and no manifest, as an interrupted backup leaves them, which a rebuild lists and never registers. A folder is removed only when it is named as a session is (<job ID>/<VM ID>/<session ID> or <VM name>/<session ID>), holds neither manifest.abrm nor manifest.json, no restore point refers to it, no queued or running session writes it, it holds nothing but what the server writes there and nothing in it changed for a day (file repositories). A session whose manifest cannot be read is not an orphan. While another server writes into the repository nothing is removed (409 repository_used_by_another_server). The orphans are listed first and the command asks before it removes them, unless --yes; only those listed are removed. In an S3 repository the folders the listing finds are those with an index or a manifest, and data objects without an index are not seen. API: POST /api/v1/repositories/{id}/cleanup with {"orphans": true, "dry_run", "sessions"}; dry_run is true by default. Permission: backup.delete. 

abr repo cleanup --name <name> [--id <id>] --orphans [--dry-run] [--yes] 

abr repo verify 

Description: Validate filesystem availability, permissions, and block consistency. The permissions check fails, and names the folders and the fix, when a backup folder of the repository has a mode abr-vmdk-tool refuses (anything wider than 0750: write for the group or anything for others), or when the repository is on an SMB mount whose dir_mode gives its folders such a mode; verify and restore of those backups by this server fail until the mode is 0750. Runs as a single synchronous server call (no percentage progress channel), so when the console is an interactive terminal the CLI shows an elapsed-time indicator ("Verifying repository... Ns elapsed") automatically while it waits -- no flag needed, and it's silent when output isn't a terminal (redirected/CI). Exits non-zero when the verdict is not a clean pass, so `abr repo verify --name r1 || alert ...` reacts to it. A local repository folder of such a mode is narrowed to 750 first, and the check warns of one the server may not change.

abr repo verify --name <name> [--id <id>] 

For an smb repository the server mounts itself, verify first mounts its share when it is not mounted; when that fails, the verdict is an error with the reason (check mounted). For an smb repository with a host account, verify also checks the share for locked sessions as repo add does (check session_lock) and renews the SIDs it keeps. For an immutable s3 repository, verify also reports Object Lock state without writing anything. 

Disk that is not mounted: a repository in a folder of this server usually lies on a disk of its own. The server remembers where that disk is mounted, and before every backup, copy, verify, rescan and delete it looks whether the folder is still the repository. It is not when the folder is gone, when it lies on another file system mounted higher up and the newest backups are not there, or when it holds neither the repository's marker (.abr-catalog/repository) nor any of its backups. The operation is then refused at once (409 repository_disk_not_mounted) and writes nothing, so no backup lands on the system disk below the mount point; the repository is shown as unavailable with the reason in abr repo list and on the dashboard. Once the disk is mounted again, everything goes on by itself. After the disk was replaced for good: abr repo edit --name <name> --new-disk. A folder the server may not read (its owner or mode was changed) or whose disk answers with I/O errors is handled the same way: the repository is shown unavailable with "The folder <path> of repository <name> cannot be opened (<reason>)" and what to do, backups into it, scheduled ones included, end as failed sessions with that message, and the other repositories are listed and used as usual. 

Storage that does not answer: when the file server or the disk that holds the folder of a repository hangs, as an NFS server that is down, abr repo list and repo info wait up to 10 seconds for it, then show the repository as unavailable, and repo info gives the reason: "The storage at <path> does not answer. Check the file server or the disk that holds it". The next requests during the same outage get that answer at once, and several such repositories cost one wait. The other repositories are listed and used as usual, and abr inventory-backup list lists their backups. Once the storage answers again, the repository is available by itself. A command that needs that storage, such as repo verify or a backup into it, still waits for it. 

The block check marks the restore points whose data it finds damaged, and the points that build on them, corrupt, as abr backup verify does, and sends the backup.verify_failed event when it fails. 

The manifests check reads the manifests of the restore points the block check covers, the way abr backup verify does: one written again from the catalog's copy adds a warning to the verdict, and one no restore could use fails it (check manifests). 

abr repo verify-immutability 

Description: Validate that an s3 repository can hold immutable backups - Object Lock, versioning and the required permissions - proven by writing a small locked test backup and confirming the storage refuses to delete it. Each check is reported by name, with the storage's own message on failure; exits non-zero unless the verdict is clean. The test backup sits under .abr-immutability-probe, locked for a day; the next run clears expired ones. 

abr repo verify-immutability --name <name> [--id <id>] 

abr repo apply-immutability 

Description: Put stored restore points under the repository's current immutability setting, counted from now. Object Lock cannot be shortened or lifted, so this cannot be undone; a storage that refuses a change is reported per restore point (MinIO refuses any mode change on a held object). Exits non-zero if any point was refused. 

abr repo apply-immutability --name <name> [--id <id>] 

INVENTORY COMMANDS 

Manage virtualization inventory sources so AltaStor can discover and manage protected objects. 

abr inventory add 

Description: Register a new virtualization inventory source. 

abr inventory add --name <name> --type <vsphere|hyper-v|proxmox-ve> --address <host/ip> [--port <int>] [--protocol <https|http>] [--username <user>] [--password [<pass>]] [--token [<token>]] [--insecure] [--api <vddk|soap>] [--vddk-lib <path|librevddk>] [--bypass-vcenter] 

The password comes from ABR_INVENTORY_PASSWORD and the token from ABR_INVENTORY_TOKEN, or the password is asked for interactively. A value typed after --password or --token is still accepted, but every local user can read it (ps, /proc) while the command runs, and it stays in the shell history. 

Example: 
abr inventory add --name Prod-vCenter --type vsphere --address vcenter.example.com --username <user> 

Note:
VM discovery is not required up front. It runs automatically the first time you
reference VM names in job create, so no manual inventory rescan is needed after
inventory add. job create, and job edit with new VMs, waits for that discovery
as long as inventory rescan does (up to 15 minutes), so it reports the outcome
the server reaches instead of failing while the job is still being created.

inventory add waits for the server's setup as long as inventory rescan does (up
to 15 minutes), and inventory edit does too. Setting up a proxmox-ve inventory
installs abr-pve-backup on every node that lacks it, which takes a while on a
new node; the command reports the inventory once the setup is done instead of
failing while the server is still setting the cluster up.

A hyper-v inventory speaks WinRM over HTTPS on port 5986 unless --protocol
http is given (port 5985). --port moves the port and keeps the protocol, so
HTTPS works on any port the host's listener uses. HTTPS is never given up for
HTTP: a host without an HTTPS listener, or with a certificate the server does
not trust, is refused with the reason. --insecure accepts a self-signed
certificate. --protocol applies to hyper-v only.

vSphere API. --api chooses how a vsphere inventory's (hypervisor's) disks are
read and written: vddk (the VMware VDDK) or soap (the vSphere SOAP API, which
needs no VMware library on the server). Without it the inventory uses the
server-wide API (abr settings vsphere show|set); inventory edit --reset-api
goes back to it. --transport is the earlier name of --api and still
works. The server refuses an API it cannot use, with the reason, when it is
chosen and when a backup, restore or replication session starts: vddk when
there is no VDDK library to load, soap when abr-vmdk-tool has no --api soap. A
backup job can override it (job create/edit --transport); a restore and a
replication always use the API of their target inventory.

VDDK library. --vddk-lib names the VDDK library file the inventory's VDDK
sessions load, under whatever name it has: VMware's VDDK
(lib64/libvixDiskLib.so.9.1.0.0) or LibreVDDK, a free drop-in replacement for it. It must be a full
path to a file the backup service can read on the backup server, or librevddk, which
takes the LibreVDDK library the backup server has (as abr settings vsphere set does)
and is refused when it has none; the file must export
VixDiskLib_InitEx; anything else is refused with the reason
(invalid_vddk_library). A VMware VDDK's file has to stay in its bundle's lib64,
where its transport plugins are. Without it, or after inventory edit
--reset-vddk-lib, the inventory uses the server-wide library, and when none is
set the library of the VDDK directory:
<directory>/lib64/libvixDiskLib.so, where the directory is
ABR_VMDK_TOOL_VDDK_DIR in the server's environment or the vddk folder next to
abr-vmdk-tool. It needs abr-disk-tools a14e078 or later, and is refused on an
older abr-vmdk-tool. A library set on a soap inventory is refused.

inventory info shows the inventory's own values (api: vddk, soap or inherit;
vddk_library: a path or null), the values in effect (effective_api,
effective_vddk_library, and vddk_library_file, the file the library resolves to,
e.g. libvixDiskLib.so.9.1.0.0) and where each comes from (api_source and
vddk_library_source: hypervisor, global, or vddk_directory for the fallback).
vddk_library_problem says why the VDDK transport cannot use that library now
(for one, "There is no file ... on the backup server" once the file is gone),
or is null when it can; settings vsphere show gives the same for each
hypervisor's own library, so the problem is seen before a backup fails.

Each session records, when it is created, the API, the library, the file the
library resolves to and where each came from (job, hypervisor, global or
vddk_directory), so changing them never touches a session already created; job
info and session info show them, and the session log says which ones read or
wrote the disks. abr-vmdk-tool then gets exactly one of
ABR_VMDK_TOOL_VDDK_LIB (a library set for the inventory or server-wide) and
ABR_VMDK_TOOL_VDDK_DIR (the VDDK directory), whatever the server's own
environment has, and neither over soap; the server log names the one passed.

Over soap:
- a running VM is backed up through vSphere's export of the backup snapshot,
  which streams the whole disk: an incremental takes as long to read as a full,
  keeps only what changed, and gets the same time budget as a full of that
  disk (its session says so);
- a backup needs vCenter: an ESXi host registered on its own cannot export the
  backup snapshot, so a SOAP backup of its VMs is refused at the start of the
  session with the advice to use vddk (restores to such a host over soap work);
- a restore creates each disk new and thin, through a temporary VM, and the
  server then attaches it to the controller and slot it had and gives it its
  disk UUID back; a disk asked to be thick stays thin, and the session warns
  (soap_thin_disks); a disk is written in one run of its whole chain, and a
  chain that cannot be handed over in one run is refused with the advice to use
  vddk;
- a disk restore into an existing VM needs the VM powered off;
- a replication rebuilds the replica from each new restore point (SOAP cannot
  write into a disk that has a snapshot), and its session says so.

Several disks of vSphere VMs move at once, each with its own abr-vmdk-tool on
the backup server, within these limits (python/srv/defaults.env has the
defaults; set others in the server's environment and restart it):
- ALTASTOR_VSPHERE_PARALLEL_DISKS (2): disks of one VM at a time, in a backup, a
  restore or a run that writes a whole replica; 1 moves them one after another.
  A restore over soap and an update of a replica with incrementals always write
  one disk after another;
- ALTASTOR_VSPHERE_BACKUPS_PER_HOST (2): backups at a time on one ESXi host,
  counted by the host that ran the VM at the inventory's last scan. They do not
  count against MAX_CONCURRENT_BACKUPS, which is for backup copies;
- ALTASTOR_VSPHERE_DISKS_PER_DATASTORE (4): disks at a time on one datastore,
  over all backups, restores and replications;
- ALTASTOR_VSPHERE_DISKS_PER_SERVER (0, the number of CPU cores): disks at a
  time through the backup server, over all of them. Each takes up to a core and
  about 150 MB of memory.
A restore or a replication always has one disk moving, also while backups have
reached the last two limits; its further disks wait like the others.
The backups of all platforms and backup copies together leave one of the
BACKUP_WORKER_COUNT workers (4) free for restores and other tasks. A disk that
waits for one of the limits says so in its session ("Disk 2/3 waits for its turn:
4 disk(s) already move on datastore ds-01"). The session shows the progress of
every disk that moves; a stop, or a disk that fails, ends them all. While they
move, the VM stays blocked from vMotion as with one disk, except for about a
second when one disk ends before the others.

A vsphere inventory can be a vCenter Server or a standalone ESXi host. An ESXi
host that a vCenter manages is reached only through that vCenter, in a cluster
or not and whether that vCenter is registered here or not: through a direct
host connection the server cannot stop vMotion, Storage vMotion and DRS from
moving a VM while its disks are being read, and the host's VMs would be listed
twice. The host itself reports the vCenter that manages it.

inventory add refuses such a host with 409 esx_host_managed_by_vcenter: the
message names the vCenter, error.details.management_server is its address, and
when it is registered here error.details.vcenter_inventory names its inventory
(and the message says why it could not be asked about the host, when it could
not). A host keeps the address of the vCenter it was last managed by, so a host
taken over from a vCenter that no longer exists is refused the same way until
that vCenter releases it; --bypass-vcenter registers it meanwhile.
When that vCenter is registered and answers and keeps the host in a cluster,
the refusal is esx_host_in_cluster instead, with the cluster in
error.details.cluster. inventory test of an ESXi inventory added earlier
answers with the same code; it marks the inventory unavailable only for a
clustered host and otherwise leaves its status as it was, and inventory edit
saves the change and writes the reason to the server log. A backup through
such an inventory is refused before its snapshot when that vCenter says the
host is in a cluster; when the vCenter cannot be asked, the backup goes on and
the server log says why.

--bypass-vcenter (bypass_vcenter in the API) is for disaster recovery, when the
vCenter that manages a host is down: inventory add then registers the host
directly, in a cluster or not, and answers with a warning that names the
vCenter and asks to remove the inventory once it is back; inventory test gives
that warning too. The server does not check that the vCenter is down, and
nothing removes the inventory for you: while it stays the host's VMs are listed
twice, and once the vCenter answers again a backup through it is refused when
the host is in a cluster. It takes a vsphere inventory only and is dropped for
a vCenter and for a host no vCenter manages.

abr inventory list 

Description: Show all registered inventories. 

abr inventory list [--output json] 

abr inventory list-vms 

Description: List the VMs discovered in an inventory. Use the NAME or VM ID shown here as the value for --vm/--vms in job create. 

abr inventory list-vms --name <name> [--id <id>] [--filter <substring>] [--output json] 

Examples: 
abr inventory list-vms --name Prod-vCenter 
abr inventory list-vms --name Prod-vCenter --filter web --output json 

CONNECTION shows a vSphere VM's connection state in vCenter at the last scan. A
VM that is orphaned (no ESXi host has it in its inventory), inaccessible (its
files on the datastore cannot be reached) or invalid (vCenter cannot read its
configuration) cannot be backed up: job create and job edit still take it, with
a warning, and its backup fails before any snapshot, naming the state. The
other VMs of the job are backed up as usual. Re-register such a VM in vCenter,
or remove it from the job.

With --output json a Proxmox VE VM carries proxmox: whether it is a template,
its firmware (efi or bios) and machine type, whether its guest agent is turned
on (guest_agent), its tags, pool and HA state, each network adapter (name,
model, mac, bridge, vlan, connected, firewall) and each disk as a backup takes
it (see ProxmoxBackup.md).

abr inventory info 

Description: Display connection properties and discovery metadata. 

abr inventory info --name <name> [--id <id>] 

abr inventory edit 

Description: Update server connection attributes or credentials. 

abr inventory edit --name <name> [--address <host/ip>] [--port <int>] [--protocol <https|http>] [--username <user>] [--password [<pass>]] [--token [<token>]] [--insecure | --secure] [--api <vddk|soap> | --reset-api] [--vddk-lib <path|librevddk> | --reset-vddk-lib] 

A change of the address, port, protocol, account or TLS verification is checked
against the endpoint before it is saved. --secure, or a new address, port or
protocol of an inventory that verifies certificates, is refused when this
backup server does not trust the endpoint's certificate (422 inventory_unreachable,
reason certificate, as inventory add refuses it), and the inventory is left as
it was; keep it --insecure or give the endpoint a trusted certificate. Any other
failure of the check saves the change and shows the inventory unavailable with
the reason. A proxmox-ve inventory edited with --password is set up again; a
setup that cannot finish (a node SSH cannot reach, a node that refuses root's
password, an API that does not answer) fails the edit with 422
inventory_unreachable, the node and its error, and leaves the inventory as it
was: the API token is replaced only once the nodes have answered, and the API of
the node at the inventory's address answers after their setup. When the check of
the new token fails after that, the edit fails too, but the old token is gone,
so the inventory is saved with the new one and shown unavailable with the
reason. Once the cause is fixed, abr inventory test shows it available again.
A setup that reached the nodes and failed on one of them, such as a package apt
could not install, fails with 422 inventory_setup_failed instead, without a
service or port: details.node names the node, details.failure what failed there
(package_install, package_missing, or api_stopped when the node's API service
stopped in the install and does not start again), and details.apt apt's cause
(lock, repositories, outdated, missing or other). A
node that drops the SSH connection before its banner, as OpenSSH 10 does for a
while after a few failed logins from this backup server, is tried again for about a
minute. For a proxmox-ve inventory the refusal's details name the service that
failed, ssh or api, and its port (details.service, details.port), as abr
inventory add does. Both check, before anything on the cluster changes, that
the address answers over SSH and that the Proxmox VE API answers on the API
port of at least one node (a port where another service answers is refused,
naming what answered); details.unreachable then lists each service and port
that did not answer, both when neither SSH nor the API answers at the address.

Changing --protocol of a hyper-v inventory moves a standard port along with it
(5986 for https, 5985 for http); a port of your own stays as it is.

abr inventory remove 

Description: Remove an inventory source from management. What the server could not clean up, such as the API token and SSH key of a Proxmox VE inventory on a cluster whose nodes did not answer, is printed as a "Warning:" line on standard error, naming what to remove by hand; the inventory is removed all the same. 

abr inventory remove --name <name> [--id <id>] 

abr inventory rescan 

Description: Refresh the discovered object catalog. A job keeps its VM by ID, whatever the VM is called now. Only when a job's VM is gone from the inventory and another VM carries its name does the rescan move the job to that VM; abr job info then shows the move as a warning, and so does the next backup session of that VM. 

abr inventory rescan --name <name> [--id <id>] 

A rescan works with the connection settings the inventory had when it started.
When abr inventory edit saves another address, port, protocol, user name,
password, token or TLS verification while the rescan runs, the rescan keeps
neither its status nor the VMs and counts it found, and fails with 409
inventory_changed_during_rescan, which names the status the edit's check gave
the inventory; that status stays, so a password that does not work keeps the
inventory unavailable with its reason. Rescan it again. An edit that saves the
same values changes nothing for a running rescan. The same holds for the first
scan after abr inventory add, which then logs the refusal, for the scan abr job
create starts for an inventory with no VMs yet, which fails with the same 409,
and for abr inventory test, which answers for the settings it used and leaves
the status to the edit. An inventory removed while it was rescanned answers 404.

Note:
Job create discovers VMs automatically when needed; run this to re-discover the
object catalog on demand.

abr inventory test 

Description: Validate connectivity and authentication. 

abr inventory test --name <name> [--id <id>] 

JOB COMMANDS 

Jobs bind protected workloads (VMs) to a repository. 

abr job create 

Description: Create a backup job for one or more virtual machines and optionally attach an enabled or disabled schedule. Supported schedule types are daily, weekly, monthly, and periodic. A job's --description is free text in any script (Cyrillic included), one line of up to the long-text limit without control characters; the job name stays Latin. --disabled (or --enabled) also works without --schedule, for a job whose only schedule is its full schedule: the job is created switched off, as job edit --disabled would leave it; the same holds for job create-backup-copy and job create-copy. Each VM may be listed once. --retention-days is a whole number from 1 to 3650 (14 when omitted); the GFS counts are whole numbers up to 520 weekly, 120 monthly and 99 yearly; a schedule's time zone, when given through the API, must be an IANA zone name or UTC.  Without --repository and --repository-id the job stores to the default repository (abr repo edit --default); with no default repository the command is refused, naming the options.

abr job create --name <name> [--repository <name> | --repository-id <id>] [--inventory <name> | --inventory-id <id>] (--vm <vm> ... | --vms "<vm1,vm2,...>") [--schedule <daily|weekly|monthly|periodic>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--enabled | --disabled] [--description <text>] [--retention-days <int>] [--retention-min-fulls <0..100>] [--active-full-schedule <daily|weekly|monthly|periodic|none>] [--active-full-time <HH:MM>] [--active-full-days <mon,tue,...>] [--active-full-day-of-month <1..31>] [--active-full-every <15m|1h|6h|1d>] [--active-full-enabled | --active-full-disabled] [--synthetic-full-schedule <daily|weekly|monthly|periodic|none>] [--synthetic-full-time <HH:MM>] [--synthetic-full-days <mon,tue,...>] [--synthetic-full-day-of-month <1..31>] [--synthetic-full-every <15m|1h|6h|1d>] [--synthetic-full-enabled | --synthetic-full-disabled] [--verify-schedule <daily|weekly|monthly|periodic|none>] [--verify-time <HH:MM>] [--verify-days <mon,tue,...>] [--verify-day-of-month <1..31>] [--verify-every <15m|1h|6h|1d>] [--verify-enabled | --verify-disabled] [--verify-whole-chain-every <1..100>] [--on-quiesce-failure <fail|crash-consistent>] [--transport <vddk|soap|inventory>] [--retry-count <0..20>] [--retry-interval <minutes>] 

Examples: 
abr job create --name "Production VMs" --inventory "vcenter-main" --vm "vm-101" --vm "vm-102" --repository "repo-local-01" --schedule daily --time "23:00" --enabled 

abr job create --name "Weekly Backup" --inventory "vcenter-main" --vm "db-01" --repository "repo-01" --schedule weekly --days mon,wed,fri --time "23:00" 

abr job create --name "Monthly Backup" --inventory "vcenter-main" --vm "vm-01" --repository "repo-01" --schedule monthly --day-of-month 1 --time "01:00" 

abr job create --name "Periodic Backup" --inventory "vcenter-main" --vm "critical-01" --repository "repo-01" --schedule periodic --every 6h --disabled 

abr job create --name "Nightly with Fulls" --inventory "vcenter-main" --vm "vm-01" --repository "repo-01" --schedule daily --time "22:00" --retention-days 30 --active-full-schedule monthly --active-full-day-of-month 1 --active-full-time "02:00" --synthetic-full-schedule weekly --synthetic-full-days sun --synthetic-full-time "03:00" 

abr job edit --name "Nightly with Fulls" --synthetic-full-disabled 

abr job edit --name "Nightly with Fulls" --synthetic-full-enabled 

abr job edit --name "Nightly with Fulls" --synthetic-full-schedule none 

abr job edit --name "Nightly with Fulls" --verify-schedule weekly --verify-days sat --verify-time "06:00" --verify-whole-chain-every 4 
 

Notes & Behavior: 
--retention-days = operational rolling retention affecting non-GFS points 
--retention-min-fulls = how many of the newest full backups of each VM, with the incrementals on them, retention keeps whatever their age. A new backup or backup copy job keeps 2 unless the option is given: the newest full and the one before it, each with its incrementals, always stay. So after a pause in backups longer than --retention-days (the job disabled, the VM off, the repository or the server down) the first full that follows keeps the chain from before the pause instead of removing it, and a problem that started during the pause can still be undone. 1 keeps only the newest full and its incrementals, so a VM never loses its last restore point to retention, but right after such a pause the newest full is the one just made; up to 100. 0 keeps nothing beyond --retention-days, as jobs did before the setting: a chain whose points are all older than --retention-days goes entirely, and the first full after such a pause leaves the VM with that one restore point. Jobs created before 2 became the default keep the value they have, 0 included, until abr job edit changes it. It only adds to what --retention-days, GFS and Object Lock already keep. A copied job takes the source job's value unless --retention-min-fulls is given; abr job edit --retention-min-fulls 0 switches it off. 
--gfs-* = extended lifecycle marks enforced during automated block evaluation. 
--retry-count / --retry-interval = a VM whose backup failed is backed up again, up to --retry-count times (0-20), --retry-interval minutes after the attempt before (0-1440). A job made with job create retries 3 times, 10 minutes apart; a job from before backup retries does not retry until job edit sets them, and --retry-count 0 turns them off. Each retry is a new session of that VM only, in the same run (session list shows trigger retry), whose first log line says which attempt it is ("Attempt 2/4 of the backup of <VM>: attempt 1 (session <id>) failed: <reason>"). A session stopped by hand, a refusal before the backup started (failure_kind validation), a failure another attempt cannot fix (failure_kind refused: the hypervisor refused the sign-in, the stored password cannot be read, the license of the ESXi host does not allow backups, the repository folder refuses writes) and a VM that has a newer session already are not retried; a retry that was due while the server was down runs once it is back. The run, its job.failed or job.warning notification and job info's last_run wait for the retries and report the last attempt of each VM. job info shows retry as count and interval_minutes. 
--verify-schedule = when the job's backups are verified, set like a full schedule (--verify-time, --verify-days, --verify-day-of-month, --verify-every, --verify-enabled / --verify-disabled; none removes it). Each run checks the newest restore point of every chain the job wrote (each VM in each repository) together with the points it builds on - its full and the incrementals between them, the data a restore of it reads - so damage in that full is found on the next run; every --verify-whole-chain-every-th run (4 by default, 1 for every run) checks every restore point of each chain, older chains included. A run waits while the job backs up, and a backup the job is due to take waits while it verifies. Each chain gets a verify session of its own in the job's history (abr session list --job <name>), and job info shows the next run (verify_next_run_at) and the last one (last_verify: its number, scope, result and sessions). Like the full schedules it rides along with the job: a disabled job verifies nothing. A backup copy job takes the same options for its own chains; job create-copy copies the source job's verify schedule. A new job has none until one is set. 
A job carries three independent schedules: the base --schedule produces incrementals, --active-full-schedule reads the full VM again, and --synthetic-full-schedule takes an incremental and merges it into a new full on the repository. When more than one is due at the same moment the job runs a single session, with active full taking priority over synthetic full and synthetic full over the incremental. Each full schedule takes either form of switch-off: --active-full-schedule none / --synthetic-full-schedule none removes it and forgets its settings, while --active-full-disabled / --synthetic-full-disabled suspends it and keeps them for a later --active-full-enabled / --synthetic-full-enabled. A periodic active full, synthetic full or verify runs at most once a day: --active-full-every, --synthetic-full-every and --verify-every under 1d are refused on job create, create-backup-copy and job edit, since each of them makes a whole new full, rewrites the whole chain or reads it (a daily, weekly or monthly one has no such limit, and the base --schedule periodic --every for incrementals keeps any interval). 

A disk of a vSphere VM may take as long as it needs, in a backup, a restore or the update of a replica, while its data moves. It is stopped when no data has moved between the server and the ESXi host for BACKUPSERVER_DATA_PATH_STALL_SECONDS (180 s by default). The time in which abr-vmdk-tool waits for the repository, such as a NAS that does not answer, does not count towards it: the repository gets BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS (900 s by default). The session says from 30 s on what the disk waits for, and a disk that is given up fails with the name of the repository or of the host: "Repository <name> did not answer for 900s while backing up disk 1/2 (<disk>), so the backup was stopped. Check the storage that holds it and the network to it". 
A disk that is merged into a synthetic full or copied by a backup copy job may take as long as it needs while its data moves. It is stopped only when no data has moved for BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS, and the session says how far it got: "Merging disk 1/2 (scsi0) failed: backup tool was stopped after moving no data for 900s with the disk 28% done". 
A backup or restore of a Hyper-V VM, or the update of its replica, may take as long as it needs while its disks move on. A disk is stopped only when abr-vhdx-tool reports no further percent for BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS (900 s by default), or for the time in which 1% of the disk moves at 1 MB/s if that is longer, about 3 hours for a disk of 1 TB. The session then says how far the disk got and names the repository: "Backing up disk SCSI0:0 of <VM> failed: abr-vhdx-tool on <node> made no progress for 900 s with the disk 77% done, so it was stopped. Check repository <name>, ...". 
A backup job cannot be created without at least one enabled full backup schedule - an active full, a synthetic full, or the legacy day lists - because operational retention can only free a chain once a newer full starts the next one, and a job that only ever takes incrementals keeps a chain that retention can never prune. The same check runs on edit whenever retention or a full schedule is touched, so the last remaining full schedule cannot be removed or suspended. 
The full schedules ride along with the job: a job whose base schedule is disabled, or which has no base schedule at all, runs nothing until it is enabled again. 
Jobs that already use --active-full-days or --synthetic-full-days keep working: those day lists are read as weekly full schedules at the job's own schedule time. 
--active-full-days and --synthetic-full-days belong to weekly full schedules only: job create and job edit refuse them, none included, with a daily, monthly or periodic one and leave the job as it was. --active-full-schedule none or --synthetic-full-schedule none turns such a schedule off. 
A backup of a VMware VM takes its snapshot with quiescing, so VMware Tools flushes the guest and runs its pre-freeze scripts or VSS writers first. --on-quiesce-failure sets what happens when that fails: fail (the default) ends that VM's session as failed, naming the cause the guest reported and where to look (/etc/vmware-tools/backupScripts.d/ on Linux, 'vssadmin list writers' on Windows); crash-consistent takes the snapshot again without quiescing and completes with a warning. A Hyper-V job honours it too, for its application-consistent checkpoint (see --guest-consistency below): fail ends the session as failed with no restore point, naming the checkpoint error and the Backup (volume shadow copy) integration service to check; crash-consistent takes a crash-consistent checkpoint and completes with a warning. The default is fail for a VMware job and crash-consistent for a Hyper-V job, and job info shows the value in effect. Hyper-V jobs from before Hyper-V honoured the setting were set to crash-consistent once, when the server first started with it, so they keep falling back as they did. Either way the session, abr backup info and abr restore point list show whether each backup is quiesced or crash-consistent, and a crash-consistent backup carries a warning that says why. A powered-off VM has no guest to quiesce and needs none: its backup is consistent, is recorded as crash_consistent with the reason vm_not_running, and carries no warning; the session log says the VM was powered off. 
--transport sets how a backup of a VMware VM reads its disks: vddk or soap overrides the transport of the job's vSphere inventory for this job only, and inventory (the default) hands the choice back to the inventory, so a job created without it keeps working as before. It applies to backup jobs; a replication job uses the transport of its target inventory. job info shows it as transport (vddk, soap or inventory) and effective_transport (what the next session uses), and session info shows the transport each session ran with; the session keeps it even when the setting changes while it runs. A transport the server cannot use is refused with the reason (see inventory add). 

Hyper-V jobs follow the same schedule rules: a full backup, then incrementals from Hyper-V's resilient change tracking, with active and synthetic fulls on their own schedules (see doc/HyperVBackup.md). Their disks are written by abr-vhdx-tool on the Hyper-V host, so their repository must be S3 or SMB (abr repo add --type smb, see doc/HyperVBackup.md), or a local repository this server shares (shared when it is added, or later with abr repo share add). job create, and job edit when it changes the repository or the inventory, refuse any other repository with the reason and exit non-zero; a job made before that check fails with the same reason when it runs. One option is Hyper-V only: 
• --guest-consistency <application|crash> sets the recovery checkpoint's consistency. application (the default) quiesces a running guest through VSS and, when the guest cannot be quiesced, takes a crash-consistent checkpoint and says so in the session, unless --on-quiesce-failure is fail: then the session fails and no restore point is made. crash never involves the guest. A VM that is off, saved or paused always gets a crash-consistent checkpoint, which is consistent since nothing runs inside it. job create and job edit refuse it on a job whose inventory is not Hyper-V; a job that already holds it keeps it and still edits. 

Example: 
abr job create --name "HV nightly" --inventory "hv-cluster" --vms "sql-01,web-01" --repository "repo-01" --schedule daily --time "22:00" --retention-days 14 --guest-consistency application 

Proxmox VE jobs follow the same schedule rules: a full backup, then incrementals from the dirty bitmaps PVE keeps for each disk of a running VM (see doc/ProxmoxBackup.md). A disk whose bitmap PVE lost, after the VM was restarted, stopped or migrated, and the TPM state are backed up in full within the incremental. PVE keeps no bitmap for a stopped VM, so vzdump reads its disks in full every time
• --unchanged-stopped-vm <skip|full> sets what a backup does with a stopped VM that has not run since its previous backup: it was stopped then, is on the same node, its configuration and firewall settings are unchanged, and the node's task history shows only backups of it since. skip (the default) records a restore point without changes, an empty incremental of each disk, instead of reading the disks; full backs it up with vzdump every time. When any of these cannot be shown, the backup runs vzdump
• --bandwidth-limit <MiB/s> caps how fast a backup reads, for the backup as a whole: with a limit the disks are read one at a time, each at the whole limit, so a VM's small volumes (an EFI disk, a TPM state) do not take a share of it, and the session's first line says "reading at most <MiB/s> MiB/s, one disk at a time"; 0 removes the limit, and the disks are read several at a time again. A restore is not limited: PVE applies its datacenter restore limit to its own backups only.

Example: 
abr job create --name "PVE nightly" --inventory "pve-cluster" --vms "101,web-01" --repository "s3-repo" --schedule daily --time "22:00" --retention-days 14 --active-full-schedule monthly --active-full-day-of-month 1 --active-full-time 02:00 --unchanged-stopped-vm skip 

abr job create-copy 

Description: Clone an existing job configuration. The copied job receives a new ID and name while preserving inventory, selected VMs, repository, schedule configuration, schedule enabled/disabled state, and existing backup options. Optional repository, schedule, and retention overrides are still accepted for compatibility. A config-backup job is not copied: create another with abr job create-config-backup. 

abr job create-copy --name <name> (--source <name> | --source-id <id>) [--repository <name> | --repository-id <id>] [--schedule <daily|weekly|monthly|periodic>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--enabled | --disabled] [--retention-days <int>] [--retention-min-fulls <0..100>] 

Example: 
abr job create-copy --name "Copied Job" --source "Existing Job" 

abr job create-backup-copy 

Description: Create a backup copy job. It copies the restore points of its sources - backup jobs (--source-job) or whole repositories, the points of the jobs in them and the chains imported into them with backup import (--source-repo) - into another repository (--repository), where it keeps a chain of its own for each VM with its own retention, GFS, Object Lock dates and encryption key, independently of the sources. It reads stored backups only and never touches the VMs, vCenter or the Hyper-V hosts, so it runs whether a VM is on, off or gone. Copies are restored like any other restore point (abr restore list --job <name>). 

abr job create-backup-copy --name <name> (--source-job <name> ... | --source-job-id <id> ... | --source-repo <name> ... | --source-repo-id <id> ...) (--repository <name> | --repository-id <id>) [--mode <periodic|immediate>] [--vm <vm> ... | --vms "<vm1,vm2,...>"] [--schedule <daily|weekly|monthly|periodic>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--run-after-job <name> | --run-after-job-id <id>] [--copy-window "<[days] HH:MM-HH:MM>" ...] [--retry-count <0..20>] [--retry-interval <minutes>] [--enabled | --disabled] [--description <text>] [--retention-days <int>] [--retention-min-fulls <0..100>] [--gfs-weekly <n>] [--gfs-monthly <n>] [--gfs-yearly <n>] [--active-full-schedule ...] [--synthetic-full-schedule ...] [--verify-schedule ...] [--compression-level <0..9>] [--set-encryption [--encryption-key]] 

Notes: 
• --mode periodic (the default) copies on the job's own schedule (daily, weekly, monthly, periodic or cron, as for backup jobs), by hand with abr job start, or each time a run of another job ends (--run-after-job). Each run copies the newest state of every VM and merges whatever is new since the last copy into one restore point. A --run-after-job copy starts after every run of that job, whatever its result (a stopped or failed run too). A run on the job's schedule, by hand or after another job gives a VM with nothing new a session that completes with "Nothing new to copy" and makes no restore point - its first log line and the session name no backup type, as none is made - and moves last_run_at, so the job's history shows each start. 
• --mode immediate copies every new restore point of a source as soon as the backup that wrote it ends, one at a time; points that piled up (for example while the destination was down) are copied one after another. It takes no --schedule and no --run-after-job. 
• A VM that several source jobs back up (two jobs into one source repository, or two --source-job jobs) is copied from one of them, since the copy keeps one chain per VM: the first --source-job job (in the order given) that backs it up, else the job created first. Once the copy holds a point of that job it stays on it. Each run of such a VM names the other jobs in its log, and "Nothing new to copy" names the job whose newest point is already copied. 
• The first copy of a VM is a full backup of the source's current chain - its newest full and the incrementals on it; older chains are not copied. Later copies are incrementals on it. When the source starts a new chain (an active or a synthetic full), the next copy is a new full too. 
• Without --vm/--vms every VM the sources back up is copied, including VMs added to them later; with them, only those VMs, which must be backed up by the sources. 
• A --source-job can be a backup job or another backup copy job, so a copy can be copied again (for example, a second offsite copy for 3-2-1). A copy job cannot be its own source, neither directly nor through other copy jobs, nor through a --source-repo that another job of such a cycle writes to: job create-backup-copy and job edit refuse it (backup_copy_cycle) and name each step of the cycle. The check is made when the sources or the repository change, so a cycle made before it can still be switched off or broken. 
• The destination must not be a source: neither a --source-repo nor the repository of a --source-job. When the sources hold Hyper-V VMs, it must be a repository the Hyper-V hosts reach (S3, or SMB with its share), since a Hyper-V restore reads it from the host. 
• Encrypted sources need an encryption key of the copy job's own (--set-encryption, read from ABR_ENCRYPTION_KEY or prompted for), so the copies stay encrypted; unencrypted sources may still be copied encrypted. The key is entered, never generated. 
• A full schedule (--active-full-schedule or --synthetic-full-schedule) is required, as for backup jobs, so retention can drop old chains. An active full copies the newest state from the source again; a scheduled synthetic full first copies whatever is new in the source, then merges the copied chain inside the destination without reading the source again. Later copies go on from that synthetic full as incrementals with only the source points not copied yet; it records the source point whose state it holds (copy_source), like any copy. When there is nothing to merge - the newest copy is already a full and the source has nothing new - a synthetic full of the copy job, scheduled or started by hand (abr job start --synthetic), completes with "Nothing to merge" and makes no restore point, without a backup type in its first log line or its session, instead of failing; on a backup job such a manual synthetic full is refused up front (422 chain_cannot_be_merged). 
• --copy-window limits when copies move data. A rule is "[days] HH:MM-HH:MM": days separated by commas in week order (mon,wed,fri), each day once; without days, every day. The end may be past midnight (22:00-06:00 runs from the evening of each day given into the next morning). Repeat the option for more rules; none means any time. A copy started outside the window waits in the queue (its log says when the window opens). A copy still running when the window closes is stopped, what it wrote is discarded, and it is queued again for the next opening. A change of the window takes effect at once, for queued copies and for a copy that is running: when the time is then outside the window, the running copy is stopped the same way, with the same message; a change that keeps the time inside the window, or removes the window, lets it go on. 
• A VM whose copy fails is retried within the same session --retry-count times, --retry-interval minutes apart: 5 times right away for periodic, 3 times 10 minutes apart for immediate, unless set. Configuration errors and a stop are not retried. While it waits for the next attempt (or for its copy window) the session stays running, however long the wait, and the job starts no second run beside it. 
• A source job or repository cannot be deleted or removed while the copy job uses it (see abr job delete and abr repo remove). A copy job whose source or run-after job was deleted before that check existed shows it as "(missing)" in job info (missing: true in --output json). Each of its copy sessions then warns (copy_source_missing), naming what is gone, so the run ends as Warning; when no source is left at all, abr job start is refused (409 backup_copy_no_source, exit 4) and a scheduled run is recorded as Failed with that reason, without sessions. 
• A failed or stopped copy leaves the source and the copies made so far as they were. Each copy session logs the source job and repository, the VM, the destination, the restore points copied, the bytes and the time. 

Examples: 
abr job create-backup-copy --name "SQL-offsite" --source-job "SQL-nightly" --repository "S3-offsite" --schedule daily --time 03:00 --retention-days 90 --active-full-schedule monthly --active-full-day-of-month 1 --active-full-time 04:00 
abr job create-backup-copy --name "All-to-cloud" --mode immediate --source-repo "Local-Repo-1" --repository "S3-offsite" --copy-window "mon,tue,wed,thu,fri 22:00-06:00" --copy-window "sat,sun 00:00-24:00" --active-full-schedule weekly --active-full-days sun --active-full-time 04:00 
abr job create-backup-copy --name "SQL-after-nightly" --source-job "SQL-nightly" --vms "sql-01" --repository "Archive-SMB" --run-after-job "SQL-nightly" --synthetic-full-schedule weekly --synthetic-full-days sat --synthetic-full-time 05:00 

abr job create-replication 

Description: Create a replication job. It keeps a powered-off replica of one VM on a target environment, built from the restore points of an existing backup job: the first run creates the replica VM, every later run updates that same VM to the newest restore point. It reads stored backups only, never the production VM, and never changes the source backups. Creating or updating the replica never powers it on; to use it, power it on by hand as part of the recovery procedure. 

abr job create-replication --name <name> (--source-job <name> | --source-job-id <id>) [--source-vm <vm>] (--target-inventory <name> | --target-inventory-id <id>) --target-host <host> --datastore <datastore> --replica-name <name> [--network-map "<source>=<target>" ...] [--restore-point <id>] [--run-after-source | --no-run-after-source] [--schedule <daily|weekly|monthly|periodic>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--enabled | --disabled] [--description <text>] 

Notes: 
• The source must be a backup job (not a backup copy or replication job) that backs up exactly one VM and has a restore point of it that can be read. --source-vm names that VM when it should be given explicitly. The target must be the same platform as the source: VMware to VMware (vCenter or a standalone ESXi), Hyper-V to Hyper-V. Replicas are kept on VMware and Hyper-V only: a backup job of a Proxmox VE VM is refused as the source when the job is created or edited (422 replication_platform_unsupported). On Hyper-V --datastore is the storage path of the replica's files (for example D:\Replicas), and the repository of the source must be one the Hyper-V host reaches (S3, or SMB with its share). 
• --replica-name is required, and no VM of that name may already be on the target. --network-map sends the source VM's adapters on a source network to a target network (VMware: port group; Hyper-V: virtual switch); a source network with no mapping goes to the target network of the same name. --restore-point picks the point the first run creates the replica from; without it the newest one. 
• Replication jobs have no repository, retention, GFS, full schedules, compression or encryption of their own: those options are refused. An encrypted source is read with the source job's own keys. 
• When it runs: on its --schedule; with --run-after-source, after each run of the source backup job that ends with success or warning and left a new restore point (a failed or stopped backup does not start it); and by hand with abr job start. Both may be set. A trigger that comes while the job is running starts no second run: it is kept as one pending run (shown as run_pending in abr job info) that starts when the current run ends, and that run serves every trigger that came meanwhile. A disabled job runs nothing and drops a pending run. 
• Every run brings the replica to the newest restore point of the source, whichever trigger started it; several new restore points are applied in one run. When the source job is disabled, the replica stays at its newest restore point and the run says so. 
• How a run updates the replica: when the replica's restore point and the newest one are in the same chain with incrementals between them, it takes a snapshot (Hyper-V: a checkpoint) of the replica named abr-replica-<job>-<session>, writes the changed blocks of those incrementals into the replica's disks and removes the snapshot. A synthetic full in the source is followed the same way when the chain it merged is still there. Otherwise (a new active full, a disk added, removed or resized, or restore points between the two that are no longer kept) the run rebuilds the disks: it restores the newest restore point as a temporary VM <replica>-staging-<session> on the same host and datastore, then switches the replica to those disks in one step and deletes the old disks and the temporary VM. The new disks stay in the temporary VM's folder (named ...-staging-...) on the datastore. The datastore needs as much free space again as the replica's disks take while a rebuild runs. 
• At the end of every run the replica's vCPU count and memory (on VMware also its cores per socket, on Hyper-V its dynamic memory settings) are set to the restore point's, and its network adapters follow the source VM's: a new adapter is added, a removed one is removed, and an adapter that moved to another network moves too (Hyper-V: also its VLAN). An adapter whose source network has no mapping and no network of that name on the replica's host is added (or left) disconnected, with a warning. Firmware, Secure Boot, the virtual TPM, DVD drives, the configuration version and the boot order are set when the replica is created and not changed afterwards; when the source's differ, the run warns once. On Hyper-V the integration services are set when the replica is created too; a later run neither changes them nor warns when the source's change. On VMware a new adapter gets the model the restore point records (VMXNET 3 for a point made before models were recorded, or when the replica's host cannot have that model: the run that creates the replica warns, a later run that adds an adapter names it in the server log), and a replica's adapters always get new MAC addresses. A replica gets no vTPM; when the source VM has one, the run warns once. 
• The replica must be left alone between runs. A run refuses to update a replica that was powered on since the last run, has snapshots or checkpoints the job did not take, has other disks, or whose configuration or disks changed, and fails with "Replica was changed: ... Create a new Replication Job". Every later run fails the same way, naming that reason and when it was found, until the job is replaced, also once the change is undone (a snapshot removed, the VM powered off): the job no longer knows what the replica holds. The same happens when the replica VM is gone, or when the source job's VM was replaced by another one. 
• A failed or stopped run leaves the source backups untouched and the replica at the restore point it was at: the snapshot is reverted, or the rebuilt disks are removed before the switch. A run interrupted by a server or host failure is finished or undone by the next run before anything else. A run that fails on a temporary error (the target or the repository cannot be reached, the connection dropped, the storage tool ended unexpectedly) is tried again in the same session, 3 times 10 minutes apart (ALTASTOR_REPLICA_RETRY_COUNT, ALTASTOR_REPLICA_RETRY_INTERVAL_MINUTES); a stop and a check that fails are not retried. A connection error counts as temporary whichever VDDK library the server uses: VMware VDDK's "The server refused connection" and LibreVDDK's "The server refused the connection" alike, and so on for every lost or refused connection to the host; a backup names such an error "Lost the connection to ESXi host <host>" with either library. A run waits up to ALTASTOR_REPLICA_TASK_WAIT_SECONDS (1800) for a task already running on the replica to end. On Hyper-V a stopped or failed update waits as long for Windows to detach the disk of abr-vhdx-tool, which can take some minutes after the tool has ended, before it reverts the checkpoint, so the session may stay "stopping" meanwhile. 
• While a run reads a backup chain of the source, abr backup delete of that chain is refused (409 backup_chain_in_use) and retention skips it, saying so in its log. The source backup job cannot be deleted, nor its VM removed from it, while a replication job uses it (409 replication_source_in_use): delete the replication job first. 
• Each session logs the source backup job and VM, the restore point used, the target environment, host and replica VM, the incrementals applied, the bytes read and written and the duration; abr job info shows the replica, its restore point and the time of the last successful update. 

Examples: 
abr job create-replication --name "SQL-DR" --source-job "SQL-nightly" --target-inventory "vCenter-DR" --target-host "esx-dr-01" --datastore "ds-dr" --network-map "VM Network=DR Network" --replica-name "sql-01-replica" --run-after-source 
abr job create-replication --name "App-DR" --source-job "App-HV" --target-inventory "HV-DR" --target-host "HV-DR-01" --datastore "D:\Replicas" --replica-name "app-01-replica" --schedule daily --time 03:00 

abr job create-config-backup 

Description: Create a config-backup job. Each run exports the catalog and the server configuration, as abr system export does, and stores the encrypted archive in this server's folder of each of its repositories as the metadata object .abr-catalog/<server ID>/config-<UTC time>-job-<job ID>. It never replaces one: in each repository the job keeps the newest --keep it made itself, 14 by default, and removes the older ones. Two jobs of the server never remove each other's, and other servers that use the repository keep theirs in folders of their own. Backups of a job that no longer stores there, such as a deleted one, count for the job while it is this server's only one there. One still under Object Lock stays until its hold ends; any other refusal to delete is a warning of the run with its cause. An hourly job makes 14 in 14 hours, so give it a higher --keep. abr system config-backups lists them, and abr system import --repo brings one back onto a server whose catalog is lost. 

abr job create-config-backup --name <name> (--repo <name> | --repo-id <id>) [--repo <name> ...] [--keep <1-3650>] [--schedule <daily|weekly|monthly|periodic>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--enabled | --disabled] [--description <text>] 

Examples: 
abr job create-config-backup --name "Catalog" --repo "SMB-Main" --repo "S3-Offsite" --schedule daily --time 01:00 
abr job create-config-backup --name "Catalog-hourly" --repo-id <repo-id> --schedule periodic --every 1h --keep 72 

The password the backups are encrypted with comes from ABR_EXPORT_PASSWORD, or is asked for twice, and must be at least 8 characters. The archive holds the credentials and encryption keys of the catalog, protected by this password only. The server keeps it encrypted with its credential key and never shows it; abr job edit --set-password gives it again. A run stores the backup in each repository: a repository that does not take it is named in the session's warnings while the others still get theirs, and the session fails only when none took it. abr job info shows the repositories and the outcome per repository of the last run; with --output json they are in config_backup. abr job start runs the job at once; it takes no --full or --synthetic. abr job edit takes --repo or --repo-id, once for each repository, which together replace the list, --set-password, --keep, the schedule, --enabled/--disabled and --description, and refuses the settings of backup jobs. Creating a config-backup job needs system.export (Administrator), and changing one needs it besides job.edit, since the job writes the whole catalog under its password; job create-copy does not copy it. A repository used by a config-backup job cannot be removed until the job no longer names it. API: POST /api/v1/jobs/config-backup with {"name", "repos" or "repo_ids", "password", "keep", "schedule"}. 

abr job create-inventory-backup 

Description: Create an inventory-backup job, which backs up the configuration of a Proxmox VE cluster, the inventory it names. Each run collects, through the ABR node helper of each node, the cluster part from a quorate node (the cluster's database copied safely and recovered on the server, the files of /etc/pve and the corosync key and configuration) and a node part from every node (its allowlisted files, such as /etc/hosts, /etc/network/interfaces and the SSH host keys, and a report of its storage and hardware). It seals them in one encrypted archive and stores it in the folder .abr-inventory of each of its repositories (a key prefix in S3, a folder of mode 750 the disk tool makes otherwise) as the metadata object abr-inventory-<inventory ID>-<UTC time>-job-<job ID>, next to the VM backups. A node that does not answer makes the backup partial and is named in the session's warnings; without the cluster part there is no backup. 

abr job create-inventory-backup --name <name> (--inventory <name> | --inventory-id <id>) [--repo <name> ...] [--repo-id <id> ...] [--keep <1..3650>] [--recovery-key] [--schedule <daily|weekly|monthly|periodic>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--enabled | --disabled] [--description <text>] 

Examples: 
abr job create-inventory-backup --name "PVE-config" --inventory "PVE-Lab" 
abr job create-inventory-backup --name "PVE-config" --inventory "PVE-Lab" --repo "SMB-Main" --repo "S3-Offsite" --keep 30 --recovery-key --schedule daily --time 01:30 

Without --repo or --repo-id the backups go into the repositories of the inventory's backup jobs, and the job is refused when the inventory has none. Without --schedule the job runs daily at 02:00. In each repository the job keeps the newest --keep backups it made itself (14 by default), whatever other jobs of the inventory store there; a backup that no job storing there made, such as one of a deleted job, counts for the job only while it is the only job of the inventory in that repository. An older one still under S3 Object Lock stays until its hold ends and goes on a later run, and a backup newer than the one just made is never removed. In an S3 repository with Object Lock every backup is held for the repository's retention, as its VM backups are, and a refused hold fails the backup for that repository. The password the backups are encrypted with comes from ABR_INVENTORY_BACKUP_PASSWORD, or is asked for twice, and must be at least 8 characters; the server keeps it encrypted with its credential key and never shows it. --recovery-key makes a second secret, abrk1-..., which is printed once after the job and opens every backup the job makes from then on; the server keeps only its public half, so keep the key apart from the password, where a lost backup server does not take it with it. abr job info shows the inventory, the repositories, whether a recovery key is in use, the number kept and the outcome per repository of the last run; with --output json they are in inventory_backup. abr job start runs the job at once; it takes no --full or --synthetic. abr job edit takes --repo or --repo-id, which together replace the list, --set-password, --keep, --new-recovery-key (a new key, printed once, for the backups from then on) and --no-recovery-key, the schedule, --enabled/--disabled and --description; the inventory does not change. A backup keeps the password and recovery key it was made with. Creating an inventory-backup job needs inventory_backup.open besides job.create (Administrator), changing one needs it besides job.edit, and starting one, stopping its run (abr session stop) and deleting one need it besides job.start, session.stop and job.delete; job create-copy does not copy it. API: POST /api/v1/jobs/inventory-backup with {"name", "inventory" or "inventory_id", "repos" or "repo_ids", "password", "keep", "recovery_key", "schedule"}; the answer holds new_recovery_key when recovery_key is true. 

abr job list 

Description: Show all configured jobs, including inventory, repository, VM count, schedule summary, schedule state, and run timestamps when available. STATE is disabled for a disabled job, whatever schedules it has; for an enabled one it is enabled when it has a regular schedule and manual when it has none (a full schedule still starts it when due). It is invalid when a schedule stored by an older version is one the server refuses now: that schedule does not run, a warning after the table names it and the reason, and abr job edit replaces it; the job's other schedules and abr job start go on. LAST RESULT is how the job's last run went over all of its VMs: Success, Warning, Stopped or Failed, with the number of VMs affected, or Running while any VM is still being backed up. It is empty for a job that has not run since the server was upgraded to report it. TYPE is backup, backup-copy, replication, config-backup or inventory-backup; a backup copy job has no inventory of its own, a replication job shows its target environment, a config-backup job and an inventory-backup job show every repository they write into, - for VMS and COMPRESSION, ENCRYPTED true, since their archives are always encrypted, and a LAST RESULT without a count of VMs; an inventory-backup job also shows its inventory. --output json gives them as the API does. 

abr job list [--output json] 

abr job info 

Description: Display detailed job bindings, tracked virtual machines, schedule configuration, schedule state, execution policy references, and timestamps. last_result summarises the last run, last_run_issues names each VM that failed, stopped or finished with warnings together with the reason and its session, and last_run_id lists that run's sessions with abr session list --run. With --output json the run is in last_run, with the result of every VM. For a backup copy job it also shows copy_mode, source_jobs, source_repositories, run_after_job, copy_window and retry; with --output json they are in backup_copy. For a replication job it shows source_job, source_vm, target_inventory, target_host, target_datastore, network_map, replica_name, run_after_source, replica_vm (not created yet before the first run), replica_point with its date and last_success_at; start_point until the replica is created, pending_rename while a new replica name waits for the next run, and run_pending while a run waits for the current one to end. With --output json they are in replication. 

abr job info --name <name> [--id <id>] 

abr job edit 

Description: Update job configuration binding, scheduling, schedule state, or protected targets. 

abr job edit --name <name> [--vm <vm> ... | --vms "<vm1,vm2,...>"] [--repository <repo_name>] [--inventory <inventory_name>] [--schedule <daily|weekly|monthly|periodic|none>] [--time <HH:MM>] [--days <mon,tue,...>] [--day-of-month <1..31>] [--every <15m|1h|6h|1d>] [--enabled | --disabled] [--description <text>] [--retention-days <int>] [--retention-min-fulls <0..100>] [--active-full-schedule <daily|weekly|monthly|periodic|none>] [--active-full-time <HH:MM>] [--active-full-days <mon,tue,...>] [--active-full-day-of-month <1..31>] [--active-full-every <15m|1h|6h|1d>] [--active-full-enabled | --active-full-disabled] [--synthetic-full-schedule <daily|weekly|monthly|periodic|none>] [--synthetic-full-time <HH:MM>] [--synthetic-full-days <mon,tue,...>] [--synthetic-full-day-of-month <1..31>] [--synthetic-full-every <15m|1h|6h|1d>] [--synthetic-full-enabled | --synthetic-full-disabled] [--verify-schedule <daily|weekly|monthly|periodic|none>] [--verify-time <HH:MM>] [--verify-days <mon,tue,...>] [--verify-day-of-month <1..31>] [--verify-every <15m|1h|6h|1d>] [--verify-enabled | --verify-disabled] [--verify-whole-chain-every <1..100>] [--on-quiesce-failure <fail|crash-consistent>] [--transport <vddk|soap|inventory>] [--retry-count <0..20>] [--retry-interval <minutes>] 

--schedule none (or manual) removes the regular schedule of a backup, backup copy or replication job: it shows "Manual only" again, as a job created without one, runs when started by hand (or after its source), and keeps its active and synthetic full schedules. It takes no --time, --days, --day-of-month or --every. In the API, PATCH /api/v1/jobs/{id} with "schedule": null does the same.

--time, --days, --day-of-month or --every without --schedule change the job's regular schedule and keep its type, as --active-full-time and the other full schedule details do for their schedule; a detail the type does not take is refused ("Daily schedules do not accept --days"), and a job without a regular schedule needs --schedule first. job create has no type to keep, so it refuses schedule details without their type.

--inventory moves a backup job to another inventory. With --vm or --vms the job backs up those VMs of the new inventory; without them it keeps its VMs by their current names: each must be one VM of that name in the new inventory (when the name is there twice, the one with the job's VM ID), or the edit is refused (422 vm_not_in_inventory), naming the VMs it cannot find there and leaving the job as it was. --inventory with the job's own inventory changes nothing.

A backup copy job takes the options of job create-backup-copy as well: --mode, --source-job, --source-job-id, --source-repo, --source-repo-id (each replaces that list; none empties it), --run-after-job (none clears it), --copy-window (replaces the rules; none means any time), --retry-count, --retry-interval and --all-vms (copy every VM of the sources again). They are refused on a backup job, and --inventory, --on-quiesce-failure and --guest-consistency on a backup copy job, with the reason. 

A replication job takes the options of job create-replication. Until its replica is created all of them may change. Once it exists, the job's name, description, schedule, --enabled/--disabled, --run-after-source and --replica-name may still change; the source job and VM, the target environment, host, datastore, network mapping and start restore point are refused with 422 replication_setting_locked ("Cannot be changed after the replica is created. Create a new Replication Job instead."), while giving the value they already have passes. A new --replica-name renames the replica VM on the next run (abr job info shows it as pending_rename until then; on VMware the VM's folder keeps its old name); it is refused when a VM of that name is already on the target, and when such a VM appears before the run, the run keeps the old name, warns, and tries again next time. 

An inventory-backup job takes --repo and --repo-id, each once for every repository, which together replace its list, --set-password (from ABR_INVENTORY_BACKUP_PASSWORD or asked for twice), --keep, --new-recovery-key and --no-recovery-key, besides the schedule, --enabled/--disabled and --description; the settings of other jobs are refused. A recovery key option on another job is refused too, and --keep on one that is neither an inventory-backup nor a config-backup job. Changing one needs inventory_backup.open besides job.edit. A new recovery key is printed once after the job. 

--set-encryption takes the key as job create does: from ABR_ENCRYPTION_KEY, or prompted for (twice) when it is not set, or with --encryption-key. A new key must be at least 12 characters, mix at least 3 of lowercase letters, uppercase letters, digits and symbols, and not start or end with a space - the rule of the Web UI, checked by the server for every client; a key the job already has is taken again as it is. On a job without encryption it turns encryption on. On an encrypted job a different key becomes the job's new key for the backups that follow (key rotation): the earlier backups keep the key they were written with and restore with it, and giving the current key again changes nothing. With no key in the environment and no terminal to prompt on, the key is read once from standard input, without a prompt or a confirmation; with nothing there the command fails with the error alone instead of leaving the key as it was. --reset-encryption turns encryption off for the backups that follow. The job keeps the keys it used, so its earlier encrypted backups still restore without a key typed by hand; a key given when encryption is turned on again gets a key ID of its own (a key the job used before gets its old ID back), so no two keys ever share an ID. 

abr job retention 

Description: Apply the job's retention policy now to every backup chain the job wrote, or preview it with --dry-run. For a backup copy job that is its own chains in its destination; the restore points of its sources are never touched. A copy's age, for --retention-days and for its GFS week, month and year, counts from the VM state it holds (the time of the source restore point it was copied from), not from the time the copy was made, so a point copied days late after an outage, behind a copy window or in a long first copy is not kept past the window. Its Object Lock still runs from the time the copy was written. Retention also runs after each backup, for that backup's own chain; this covers all of them at once, including VMs that have since left the job. 

abr job retention --name <name> [--id <id>] [--dry-run] [--output json] 

Notes: 
• A full backup and the incrementals on it go together, only once every one of them is older than --retention-days and none is kept by GFS, newest first - so whatever stays always restores. Under a GFS-kept full, its expired incrementals may go on their own. 
• A restore point still under S3 Object Lock is not even tried: it is reported as held (with the date its lock ends), and so are the older points it depends on. They go on a later pass. 
• A chain with a backup of the same VM running is skipped and reported, so the point that backup chains onto cannot go from under it. 
• Age is measured against the server clock. After the clock jumps forward by more than BACKUPSERVER_CLOCK_JUMP_HOURS (24 by default), while the server runs or between two runs, retention deletes nothing - here or after a backup - until an Administrator confirms the time with abr system clock confirm. Backups keep running, and each session carries a warning. The command then exits 4 and names the jump; --dry-run still shows what would go. 
• With --retention-min-fulls N the newest N full backups of each chain and their incrementals are kept whatever their age; the table's NOTE says how many expired points stayed for that reason. 
• Every removed restore point is written to the server log with its creation date, the cutoff and the server time it was measured against. 
• In a local or SMB repository, the VM folder and the job folder a removed restore point leaves empty go with it, up to the repository's own folder, which stays; a folder named after the VM that an older server's chain used goes once its last session is gone. 
• The table lists each chain (VM and repository) with its points, what was (or would be) removed, what is held, and why. --output json returns the API's full report. The command exits 1 when an expired point could not be removed; it stays in the catalog for the next pass. When the storage refuses part of its data (see Storage that refuses the delete under abr backup delete), part of it may already be gone: the point stays marked for deletion (status deleting) and cannot be restored, the server tries again every BACKUPSERVER_DELETE_RETRY_SECONDS and removes it once the storage accepts, and the older points it needs stay available until a later pass removes them as usual. The NOTE and the JSON report (pending_deletion) name it, and so does a warning in the backup session when retention runs after a backup. 

abr job delete 

Description: Delete a job record. Its restore points stay in the catalog and in the repository. Deleting a replication job keeps its replica VM on the target as an ordinary powered-off VM that AltaStor no longer manages; --delete-replica deletes the replica VM and its disks too, with any temporary VM an interrupted run of the job left. --delete-replica is refused, and the job kept, while the replica is powered on (it may be in use after a failover), when the target environment cannot be reached or is no longer registered, or when the VM cannot be deleted; the answer says why. It applies to replication jobs only. A job with a session queued or running cannot be deleted. 

abr job delete --name <name> [--id <id>] [--yes] [--delete-replica] 

Notes: 
• A job that a backup copy job uses as a source (--source-job) or as its --run-after-job cannot be deleted (409 backup_copy_source_in_use); the refusal names those copy jobs and what each uses the job for. Take it out of them with abr job edit (--source-job, --run-after-job none), or delete them first. A backup job a replication job reads from is refused the same way (409 replication_source_in_use). 

abr job start 

Description: Start a job immediately. The engine resolves execution type (Incremental, Synthetic Full, Active Full) automatically based on today's day-of-week match against the parameters configured inside the job. 

abr job start --name <name> [--id <id>] [--full | --synthetic] [--target-repo <name>] [--wait] 

Notes: 
• A replication job takes no --full, --synthetic or --target-repo: it creates its replica on its first run and brings it to the newest restore point of its source on every later one. A start while the job runs is refused; a start that comes from a schedule or the source backup at that time waits as the job's one pending run. 
• First-run rule: The very first execution of a job always produces a Full backup, regardless of scheduled execution windows. 
• A job that already has a session queued or running refuses another start (409 job_already_running, exit 4) until that session ends; a backup job of several VMs until the sessions of all of them have ended. A copy session queued as a first run that starts after another one has already copied the VM (a manual start next to a scheduled, run-after or immediate one) re-decides when it starts: it copies only what is new, or completes with "Nothing new to copy", so the destination never holds two copies of the same restore point. 
• --full forces an immediate Active Full execution regardless of previous restore points or scheduling rules. `--force-full` is accepted as a backward-compatible alias. A full forced with --full or --synthetic gets the job's GFS mark (--gfs-weekly, --gfs-monthly, --gfs-yearly) of a week, month or year in which the job made no full of its own, and loses it to a scheduled full made later in that period. 
• --synthetic forces a Synthetic Full: the full backup is built by merging the chain already in the repository, so the VM is never read and no snapshot is taken. It needs a full backup followed by at least one incremental, and a repository that stores the .abr format (local or s3). AltaStor takes the chain order from its own catalog, so the ordering hazard the storage tool warns about does not apply here. The chain is only read - the restore points it merged are left in place for retention to age out. When the merge reads damaged data (a CRC32C mismatch), the synthetic full verifies the chain it was merging as abr backup verify does: the damaged restore point and the points that build on it are marked corrupt (found by "synthetic full"), the session says which, and the job's next run takes an active full. --full and --synthetic are mutually exclusive. 
• --target-repo writes the merged full into another repository instead of the job's own, so a chain in one repository can be collapsed into a standalone full in another (local and s3 in any combination). The chain itself is only read, and the copy lands as the first restore point of its own chain there - the job keeps writing to its own repository. Only valid with --synthetic. A Hyper-V job's target must be one its hosts reach (S3, or SMB with its share), the same as its own repository. 
• A run refused because the chain cannot be merged (no incrementals, a full in the middle, disks that do not match) exits 6, separately from 4 used when a run fails while it is already under way. 
• Synthetic Full day: a plain `job start` on a job-designated Synthetic Full day runs like the scheduled one - an incremental first, then the synthetic full merging it - so it works on a chain that holds only a full, and the merged full holds today's changes. `--synthetic` still merges the chain as it stands and is refused at once when there is nothing to merge, or when the job's encryption changed since its last backup (a new key, encryption turned on or off): that chain was written with the earlier setting, so run an active full (`--full`) instead. 
• Priority notice: If the current day matches both synthetic and active targets in the job parameters, Active Full always takes priority. 
• Repository capability notice: If today is a job-designated Synthetic Full day, but the target repository does not natively support synthesis, the engine transparently escalates the run execution to an Active Full. local, smb and s3 repositories all merge natively. 
• --wait follows the started session's real progress (abr-vmdk-tool's own percent per disk) on stderr as a live bar until it finishes, then prints the final session state; stdout stays clean for scripting either way. When it starts several sessions, --wait follows them to their end one after the other, each named on stderr. The sessions of one VM (the incremental and the synthetic full of a Synthetic Full day) build on each other, so after one that does not complete the rest of that VM's are not waited for; those of the job's other VMs are. The command then exits with the code of the worst session. A backup session that ends completed already names its restore point (restore_point_id, backup_id) in that final state; the clean-up on the hypervisor, retention and Object Lock that follow add their lines to the session afterwards. Without --wait, the command returns immediately with the queued session(s), same as before this flag existed. If the followed session does not end completed (failed/stopped/canceled), the command exits with the same non-zero code used elsewhere for an unhealthy state, so `abr job start --wait || alert ...` reacts to the run's real outcome instead of always seeing exit 0. 

INVENTORY BACKUP COMMANDS 

The backups of inventory-backup jobs (abr job create-inventory-backup), read on the backup server from the repositories; no node is needed. A backup is named as list shows it, abr-inventory-<inventory ID>-<UTC time>-job-<job ID>, with the repository it is in (--repo or --repo-id; without them the first repository that holds it, by name, and the command says where else it is), or found as the newest backup of an inventory with --inventory or --inventory-id instead of --name. A job stores the same backup in each of its repositories under the same name. 

Opening a backup takes --password: the password of the job that made it, or its recovery key, from ABR_INVENTORY_BACKUP_PASSWORD or a prompt. Without --password the server tries the passwords of its own inventory-backup jobs of the inventory, so the backups of this server open without it; a backup made before the job's password changed, or by another server, needs its own (422 wrong_password, or 422 password_required when the server has no job of the inventory); the CLI's error then says to give it with --password. list and show need inventory_backup.view; verify, files, extract, diff and guide need inventory_backup.open (Administrator). The server opens a backup in a private folder that it removes after each request; passwords and file content never go to its logs, and the audit log names the backup with the password masked. 

abr inventory-backup list 

Description: List the inventory backups in the folder .abr-inventory of every repository, or of the one named, newest first: the time, the inventory, the cluster and its nodes, whether the backup is partial, its size, the server that made it (this, or its server ID), the repository and the name. The details come from each backup's envelope, which is in clear and holds no secret; the server reads an envelope once and keeps it, since a stored backup never changes. --brief lists from the objects' names alone. A repository that cannot be listed is named in a warning and the others are listed. --inventory-id also lists the backups of an inventory the catalog no longer holds. 

abr inventory-backup list [--inventory <name> | --inventory-id <id>] [--repo <name> | --repo-id <id>] [--brief] [--output json] 

API: GET /api/v1/inventory-backups?inventory=&inventory_id=&repo=&repo_id=&details=; the answer has items and repositories, each with status ok and its number of backups, or unavailable and why. 

abr inventory-backup show 

Description: Show what the envelope of one backup says: the inventory's name when the backup was made and its name in the catalog now, the platform and its version, the version and ID of the server that made it, the cluster and node names, the parts (cluster, and nodes/<name> for each node that answered), the counts and sizes, whether it is partial, and the secrets that open it (password, recovery_key). Node addresses are not in the envelope. 

abr inventory-backup show (--name <backup> | --inventory <name> | --inventory-id <id>) [--repo <name> | --repo-id <id>] [--output json] 

API: GET /api/v1/inventory-backups/{repository_id}/{name}; 404 inventory_backup_not_found when the repository does not hold it. 

abr inventory-backup verify 

Description: Open a backup, check every file and link against its manifest (size and SHA-256), compare the envelope with the manifest, and let the platform check its own parts: for Proxmox VE, that the database copy opens, passes its integrity check and agrees with the files of /etc/pve. It prints the files, links and bytes that match, and the warnings of the run that made the backup. It exits 6 when the backup is damaged (result damaged) or the platform's check found a problem (result problems). 

abr inventory-backup verify (--name <backup> | --inventory <name> | --inventory-id <id>) [--repo <name> | --repo-id <id>] [--password] [--output json] 

API: POST /api/v1/inventory-backups/{repository_id}/{name}/verify with {"password"}; result is ok, problems or damaged, and opened_with says what opened it: password, recovery_key, or job_password. 

abr inventory-backup files 

Description: List the files of a backup, all or those under --path (repeat for more), with their sizes, modes, owners, whether a restore copies them back (restore) or keeps them for reference (reference), and SECRET for the ones that hold secrets: the database copy, /etc/pve/priv, the corosync key, keys and keyrings, root's private SSH keys, iSCSI and mail relay credentials. A path is a member's name as files shows it, such as cluster/pve or nodes/pve1/files/etc; a path that selects nothing is refused. With --output json the answer also holds what the manifest records beside the files: the cluster, the outcome of each node, the versions and the files a node skipped. 

abr inventory-backup files (--name <backup> | --inventory <name> | --inventory-id <id>) [--repo <name> | --repo-id <id>] [--password] [--path <member> ...] [--output json] 

API: POST /api/v1/inventory-backups/{repository_id}/{name}/files with {"password", "paths"}. 

abr inventory-backup extract 

Description: Download the files of a backup, all or those under --path, and unpack them into a folder (--target, made with mode 700 when it is not there) or keep them as the tar.gz the server sends (--archive, written with mode 600; --force replaces a file that exists). Files keep the modes and owners the backup recorded, without set-user-id, set-group-id or sticky bits, and links stay links; unpacking with --target also takes away write access for the group and others, and the files belong to the user who runs the command. Unpacking keeps everything inside the folder: a name or link that leads out of it, such as the link root/.ssh/authorized_keys -> /etc/pve/priv/authorized_keys of a node, is left out and named; the tar from --archive holds it. The files hold the cluster's keys: keep them where only root reads them. The server makes the tar in a private folder and removes it once it is sent. 

abr inventory-backup extract (--name <backup> | --inventory <name> | --inventory-id <id>) [--repo <name> | --repo-id <id>] [--password] [--path <member> ...] (--target <folder> | --archive <file> [--force]) [--output json] 

Examples: 
abr inventory-backup extract --inventory "PVE-Lab" --target /root/pve-config 
abr inventory-backup extract --inventory "PVE-Lab" --path nodes/pve1 --archive pve1.tar.gz 

API: POST /api/v1/inventory-backups/{repository_id}/{name}/extract with {"password", "paths"}; the answer is application/gzip. 

abr inventory-backup diff 

Description: Compare a backup with another, from the older to the newer, whichever is named first: the files added, removed and changed, and how many are the same. --with names the other backup (default the newest backup of the same inventory before this one in the same repository, 422 no_earlier_backup when there is none), --with-repo or --with-repo-id its repository, and --with-password its secret when it differs. For a file that holds secrets the comparison says only what changed about it (content, mode, owner), never its size or content; for a text file that holds none it shows the changed lines, up to 400 a file and 5000 in all, unless --no-content. JSON written as one long line is compared laid out over lines, and any other line is cut at 400 characters. A file that changes on every run (a node's report.json and report.txt, and HA's lrm_status and manager_status) is named without its lines. --path compares only the members it names and what is under them, and shows the lines of those files too. A file larger than 1 MiB is compared by its checksum. 

abr inventory-backup diff (--name <backup> | --inventory <name> | --inventory-id <id>) [--repo <name> | --repo-id <id>] [--password] [--with <backup>] [--with-repo <name> | --with-repo-id <id>] [--with-password] [--path <member>]... [--no-content] [--output json] 

API: POST /api/v1/inventory-backups/{repository_id}/{name}/diff with {"password", "other", "other_repository_id", "other_password", "content", "paths"}; the answer has from, to, added, removed, changed and unchanged, and each_run is true for a changed member that changes on every run. 

abr inventory-backup guide 

Description: Show the restore guide for a failure, written from the backup with the cluster's own names, addresses, disks, pools, storages and files: the facts the backup holds, warnings, and numbered steps that say where each runs and give the commands to type. The administrator does the restore; ABR changes nothing on the nodes. The failures are node, a node is lost and the rest of the cluster runs (--node names it); cluster, the whole cluster, or a single node without a cluster, is lost; file, a setting or a guest configuration was changed or deleted by mistake (--path names the member or a folder as files lists it; without it, the guide says how to find the file); and database, the cluster database of one node is damaged (--node). A node guide keeps the QDevice configured, puts back the node's own files from the downloaded archive with tar (the files a restore copies and the links that enable services, never the files kept for reference such as the network settings), shows the commands that import or make again its pools and volume groups, removes the package sources the old node did not have before apt update, joins the node with pvecm add, with its old ID, votes and every corosync link under its own number, and reloads the node's network when the cluster has SDN. HA guests of the lost node, which HA has moved to another node by then, are named: those whose disks were on the node's own storage are disabled in HA, moved back once the node has joined, and get their old HA state after their restore. A cluster guide puts the same database copy and corosync files on every node; without a usable database copy it makes the cluster again and copies the files of /etc/pve from the backup into it, it applies the SDN configuration once the nodes are up, and disables in HA the guests whose disks were on a node's own storage until ABR has restored them. A database guide uses a copy taken from a healthy node, names the inventory-backup job to run for a newer one, and copies it with root's password, since the node refuses root's SSH keys while pve-cluster is down. Every guide sets the cluster up again in ABR (abr inventory edit --password) before anyone edits a storage. A guide names up to 20 guests of a node or cluster; a longer list is counted, the ABR step lists the files under cluster/pve/nodes with abr inventory-backup files, and --output json gives every guest in data. The guide names files that hold keys but never shows their content. 

abr inventory-backup guide (node | cluster | file | database) (--name <backup> | --inventory <name> | --inventory-id <id>) [--repo <name> | --repo-id <id>] [--password] [--node <name>] [--path <member>] [--output json] 

Examples: 
abr inventory-backup guide node --node pve2 --inventory "PVE-Lab" 
abr inventory-backup guide cluster --inventory "PVE-Lab" --repo "S3-Offsite" --password 
abr inventory-backup guide file --inventory "PVE-Lab" --path cluster/pve/storage.cfg 

API: POST /api/v1/inventory-backups/{repository_id}/{name}/guide with {"password", "failure", "node", "path"}; the answer has failures (the guides the platform writes), title, summary, facts, warnings, steps (title, where, text, commands, members), data (the cluster and its nodes as the guide read them) and text, the guide as the CLI prints it. 422 invalid_argument for an unknown failure, or a node or member the backup does not hold. 

SESSION COMMANDS 

Monitor runtime execution state, logs, and telemetry. 

abr session list 

Description: Show active and historical sessions. 

abr session list [--job <name>] [--run <run-id>] [--since <ISO timestamp>] [--output json] 

Notes: 
• --since takes an ISO 8601 date or time (2026-12-31, 2026-12-31T02:00:00+02:00; UTC without an offset), as abr audit list does. Anything else is refused with exit code 2 (invalid_argument). 
• TYPE (type in --output json) says what a session does: backup, backup-copy (a session of a backup copy job, its synthetic fulls included), replication, config-backup, inventory-backup, restore, verify, delete, file_browse (file-level restore) or guest_inspection (the look at a guest before its restore to another platform). It stays after the job is deleted. GET /api/v1/sessions?type= filters by the same values. 
• History: the server keeps a finished session (completed, failed, stopped or canceled) for 90 days after it ended and at most 10,000 sessions, newest first, until an Administrator changes these limits with abr settings history set (GET/PUT /api/v1/system/history). A session is removed when it breaks either limit; its age counts from when it finished, or when it was created if it never finished. A few minutes after the server starts (BACKUPSERVER_HISTORY_PURGE_DELAY_SECONDS, 300), then every BACKUPSERVER_HISTORY_PURGE_SECONDS (3600, once an hour) and at once after the limits change, the server removes such sessions from the catalog, in batches of 1,000, except a session that is still needed, whatever its age: a queued, running or stopping one, a failed backup whose retry is still to come, each job's last run and last verify, the session that created a replica, the newest session of each job and VM, the last two runs of each replication job, the session each existing restore point was taken by, a session whose leftovers are still to be cleaned up (a snapshot, a VM relocation block, an unfinished in-place restore or replica switch, data left in the folder of a chain that still exists, kept while the repository cannot be read), the newest Proxmox VE backup each VM's next incremental builds on, and the retries and sessions linked to any session kept. The same clean-up removes audit records beyond their limits (see abr audit list) and login sessions that have expired; the server also drops expired login sessions when it starts. When a clean-up removed anything, the server log says how many records of each kind. While retention is blocked after a clock jump (see abr system clock show), the clean-up removes nothing by age, only what is above the count limits, until an Administrator runs abr system clock confirm. MongoDB reuses the space the removed records leave for new ones, but its data files do not shrink unless the collections are compacted (compact). 

abr session info 

Description: Display detailed session telemetry. 

abr session info --id <id> [--watch] 

Notes: 
• consistency is quiesced when VMware Tools quiesced the guest for the backup snapshot and crash_consistent when it did not; consistency_reason then says why: tools_not_installed, tools_not_running, quiesce_failed (the job is set to --on-quiesce-failure crash-consistent), not_quiesced, or vm_not_running (the VM was powered off, so nothing ran in it and the backup is consistent; no warning is given). It is empty for sessions that take no snapshot and for backups made before this was recorded. For a Hyper-V VM, consistency is application or crash, the recovery checkpoint the backup was made from; when the job asks for application and gets crash, consistency_reason says why: vss_failed (the application-consistent checkpoint failed, typically the Backup (volume shadow copy) integration service in the guest, and a crash-consistent one was taken instead) or vm_not_running (the VM was not running, so there was no guest to quiesce). It is empty for an application-consistent backup and for a job set to --guest-consistency crash. For a Proxmox VE VM, consistency is filesystem when vzdump froze the guest's file systems through the QEMU guest agent, and crash when it did not; consistency_reason then says why: agent_disabled (the VM's guest agent is not enabled), agent_not_running (enabled, but it does not answer in the guest), freeze_disabled (the agent's freeze-fs option is off), freeze_failed (the agent could not freeze the file systems; the agent's error is in the warning), not_frozen (vzdump froze nothing for another reason), or vm_not_running (the VM was stopped, so nothing changed its disks; no warning is given). Each crash-consistent backup of a running VM gives a crash_consistent warning. It is empty for a session the server resumed after a restart of a server from before this was recorded. The restore point carries the same two fields. 
• warnings in --output json are objects with code, message and vm_name, on VMware, Hyper-V and Proxmox VE alike, so a client picks them by code rather than by their text. A Hyper-V backup gives crash_consistent (the guest could not be quiesced and the checkpoint is crash-consistent, as on VMware), change_tracking_reset (resilient change tracking lost the previous position, also after a disk was replaced), change_tracking_missing, disk_size_changed (these three back that disk up in full and the others incrementally), no_previous_backup (a full backup instead), disk_skipped, reference_point_failed (the checkpoint could not be turned into a reference point and was removed; the backup is good and the next one can still be incremental), reference_point_left, storage_lost, disk_retried, disk_tool_notice, checkpoint_left (the checkpoint could not be removed, and the next backup of the VM removes it), old_disk_files_left (the VM's storage was moved during the backup, and Hyper-V could not delete the old files it names), session_leftover_kept, checkpoint_room_low (the volume that holds the VM's disks on the host has little free space for what the guest writes while the checkpoint is held) and host_work_folder (the server closed its work folder on the host to other accounts, or removed what they had put there). Warnings of sessions from before these codes have a message only. consistency keeps its spelling per platform (Hyper-V application or crash, VMware quiesced or crash_consistent, Proxmox VE filesystem or crash). 
• job names the job a session ran for. When the job has since been deleted, job keeps its id and name with deleted: true (the name the job had when it was deleted; for sessions of jobs deleted before this was kept, the name from the session's log), so the session is not left without a job. A session that ran without a job (a restore, a verify, a deletion) has job null. repository names the repository the session wrote to, with exists: false once it has been removed. session list --job <name> lists the sessions of the job by that name that exists now. 
• errors gives the reason a session failed, and is empty for every other state: while a session runs, its progress is in message, and a session stopped on request says so in message without an error. warnings holds what a run that went on wants said; the ERROR: lines a Proxmox VE task prints go to the session log at level error, into the failure reason when the run fails, and into one warning when the run completes all the same, but not into warnings when the run was stopped, since they only report the stop. When a backup failed because the repository's folder could not be written (missing or removed while the run wrote to it, permission denied, full, read-only or an I/O error), the message names the repository, its folder and what to do, and detail keeps the operating system's own error; the session log has both. A session that failed or was stopped keeps the processed_bytes and transferred_bytes it had reported. 
• While a vSphere backup runs, progress, processed_bytes and transferred_bytes only grow. In a full backup processed_bytes counts the data abr-vmdk-tool has found on the disks so far, which it takes from what the tool has stored of the disk being read and from the tool's own count for each disk it finished, and ends at what the tool read; an incremental counts the changed blocks it has read, out of the total abr-vmdk-tool names before it starts; abr-vmdk-tool's percent also runs over the empty blocks it reads and leaves out, so the count can stay still while the percent goes on. transferred_bytes counts the data files written so far. Into an S3 repository nothing is measured while a disk of a full backup is read, and both count each disk when it is done. 
• A vSphere or Hyper-V backup, a backup copy or a synthetic full that the server was running when it stopped fails at the next start with "The server stopped while this task was running, so it was abandoned" (one that was being stopped reads "...while this session was being stopped, so it was ended at the next start"), and the server removes what it had written; until that is done the session says "what it had written is being removed". In an S3 repository that includes the unfinished multipart upload of a disk cut off mid-way, which no object listing shows: the session records each disk's name before writing it, and the removal by that name aborts the upload. In a file or SMB repository it includes a disk whose tool was killed with the server: the index of an unfinished disk has only a temporary name (<name>.abri.tmp), which no listing shows either, and the removal by the recorded name deletes it with the part of the data. When something could not be removed, the message says so and names the place (the session folder, or in S3 its prefix and the bucket) instead of saying the partial output was discarded. A PVE backup is not ended this way: its session follows its task on the node again.
• --watch follows the session's real progress on stderr as a live bar (redrawn in place on an interactive terminal; printed as one line every 5s otherwise) until it reaches a terminal state (completed/failed/stopped/canceled), then prints the final session details, same as a plain `session info` would. Useful for reattaching to a session already started elsewhere (e.g. without `job start --wait`, or after reconnecting to the terminal). A poll the server does not answer is repeated with growing pauses; after two minutes without an answer the command exits 8 (session_watch_lost) and names the session, which may still be running on the server. The same holds for --wait of job start and restore start and for backup delete. If the session it followed did not end completed, the command exits non-zero for the same reason --wait does above -- a plain `session info` (no --watch) always exits 0 regardless of the session's state, since it is just reporting whatever is in the catalog rather than waiting on an outcome. 

abr session log 

Description: Show logs for a session. 

abr session log --id <id> 

Notes: 
• A session past the history limits is no longer kept: session info and session log for an ID the server does not know exit 3 with session_not_found and point to abr settings history show. 

abr session stop 

Description: Stop a running session. A stopped backup discards the data it had written; a stopped restore removes the VM or disk it had created. When a VMware restore that is stopped or fails cannot remove its VM, as while vCenter does not answer, the VM stays on the host powered off, and the session has a restore_vm_left warning that names it and says why, so that you can remove it by hand; one a replication job was creating is removed by the next attempt or run of that job. An in-place restore also names the new disk files it may have left (in_place_cleanup_incomplete); the VM it was restoring keeps its own disks. 

abr session stop --id <id> [--force] 

Notes: 
• A queued session is stopped at once, a running one when it reaches its next safe step, and it shows stopping until then. A session that was still stopping when the server ended is stopped at the next start, and what it left in the repository and on the VM is removed. 
• A Proxmox VE backup or restore whose task still runs on the node after a restart of the server is queued to follow that task. Stopped then, it stays queued until it starts again, ends the task and stops. 

BACKUP COMMANDS 

Physical storage-oriented layer focused on chains, blocks, and stored restore points. 

abr backup list 

Description: Show stored backup chains and sizes. 

abr backup list [--repo <name>] [--output json] 

abr backup info 

Description: Display chain metadata for a single backup identifier. The CONSISTENCY column of its restore points is quiesced or crash_consistent, as described under abr session info. 

abr backup info --id <id> 

abr backup delete 

Description: Delete a backup chain from the repository, or move it to the recycle bin when the recycle bin keeps deleted backups (abr settings recycle-bin). 

abr backup delete --id <id> [--force] [--yes] 

Behavior: 
• Confirmation: in a terminal it asks first, naming the chain, its VM and how many restore points it has, and whether the chain goes to the recycle bin (and for how many days) or is deleted for good: "Delete chain <id> of <VM> (<n> restore point(s)) for good? [y/N]". Only y or yes goes on; anything else deletes nothing (exit code 2). --yes skips the question. Without a terminal (a script, a pipe, cron) --yes is required: without it nothing is deleted and the command exits 2 with "add --yes to delete without asking". 
• Recycle bin: when abr settings recycle-bin set --keep-days N set N above 0, the delete moves the chain's restore points to the recycle bin instead of deleting their data. Their status becomes deleted, with deleted_at, deleted_by and purge_after (N days later); their data stays in the repository. Until then they are not restored, copied, verified or replicated, no job builds on them or merges them, and job retention neither counts nor removes them: the job's next run starts a new chain with an active full. abr backup list shows "in the recycle bin until <date>" in STATUS (or "N point(s) in the recycle bin until <date>" next to newer restore points), and abr backup info shows recycle_bin and a column IN RECYCLE BIN UNTIL. abr backup undelete brings them back. Once purge_after has passed the server deletes them for good by itself, in a delete session with trigger recycle_bin, at most BACKUPSERVER_DELETE_RETRY_SECONDS (900 s) later; a forward clock jump that blocks retention (abr system clock) blocks this too. Running abr backup delete on a chain whose restore points are all in the recycle bin deletes them for good at once; on a chain that also has newer restore points it moves only those, and the ones already there keep their date. GFS-protected restore points still need --force to go to the recycle bin, but not to leave it. S3 Object Lock works as below when the data is finally deleted. A repository whose only restore points are in the recycle bin cannot be removed until they are deleted for good (repository_has_backups names the chains). The delete is audited, and the backup.deleted notification is sent, either way. 
• Safety enforcement: If deletion would orphan dependent increments, the command fails with a dependency protection error regardless of --force. If deletion would violate GFS protection, the command fails with a dependency protection error unless --force is given. An incremental that repo rebuild or repo rescan marked `chain_broken` or `missing`, as one whose full backup is lost, is deleted with its backup and its files like any other point. An incremental the catalog links to no earlier restore point while it is still marked available is refused (409 inconsistent_backup_chain) with a message that names it: abr repo rescan --name <repository> marks its chain broken, and the backup can be deleted after that. 
• Backup that is running: the delete is refused (409 backup_chain_in_use, naming the session), with --force too, while a backup or a backup copy writes an incremental onto the restore points to be deleted; delete them once that session has finished. A restore, an open file-level restore session and a replication run that read the chain refuse it the same way. A full backup and its incrementals that the running backup does not build on can be deleted meanwhile. Should the restore point an incremental was taken against be gone when its session ends all the same, the session fails, says so and removes its data; the incremental is never linked to another restore point. 
• --force: deliberately deletes a chain that carries an active GFS archival mark, discarding data the GFS policy marked for retention. This is the supported way to retire a repository whose only remaining chains are GFS-protected -- without it, such a chain (and the repository holding it) can never be removed. 
• Repository whose disk is not mounted or gone: the delete is refused (409 repository_disk_not_mounted), since the data could not be removed. With --force the restore points leave the catalog alone, and the answer says that their data could not be deleted; use it when the disk is lost for good. Data that comes back with the disk can be registered again with abr repo rebuild. A folder the server may not read, or one on a disk with I/O errors, is refused the same way, without pointing to --force, since its data is still there: give the folder back or repair the disk first. 
• Without the recycle bin, or for a chain already in it, this command physically and permanently deletes data blocks from the storage.
• Interrupted delete: each restore point is marked deleting before its data is removed, newest first, so a delete (or a retention pass) cut short by a server crash never leaves a half-removed point offered for restore. Such a point stays deleting, abr backup verify skips it with a warning, and the server finishes removing it on its own when it starts again (and every BACKUPSERVER_DELETE_RETRY_SECONDS after). The older points the delete had not reached yet are left as they were; run abr backup delete again to remove them.
• S3 Object Lock: restore points whose data the lock still holds, and the older points they need to restore, are not deleted yet. They are marked for deletion (status deleting) and the server removes them by itself once the lock expires, whether or not their job still exists or runs (it tries every BACKUPSERVER_DELETE_RETRY_SECONDS, 900 s by default). The command says how many were kept and until when, and exits non-zero since the chain is not gone yet. Until then they cannot be restored, and no job builds on them, merges them, copies them or extends their lock; abr backup list shows "N point(s) deleting after <date>" in STATUS, and abr backup info shows pending_deletion and each point's status. Running abr backup delete again tries the storage again at once. 
• Storage that refuses the delete: when an S3 repository refuses to delete a restore point's data for any other reason (an access key the storage no longer knows, a secret key that does not belong to it, a key that may not delete objects, a storage that does not answer), the delete fails and names the cause as abr repo verify does, for example "does not know the access key ... Check the access key" or "needs permission to delete objects (s3:DeleteObject)". The data stays in the bucket, and that point and the older points it needs to restore stay in the catalog marked for deletion (status deleting), as under Object Lock: they cannot be restored, and the job's next run starts a new chain. The result lists them in refused_restore_point_ids and pending_deletion_restore_point_ids, and the command exits non-zero. The server tries the storage again every BACKUPSERVER_DELETE_RETRY_SECONDS (900 s by default) and removes them once it accepts; running abr backup delete again after fixing the key (abr repo edit) removes them at once. The same goes for a file or folder the server cannot delete in a local repository (an immutable flag, missing permissions, a file system error): the message names it with the system's reason, for example "Failed to delete '<path>': Operation not permitted". Only data outside the repository's own folder is still left untouched with the catalog entry removed.
 

abr backup undelete 

Description: Bring a deleted backup chain back from the recycle bin. 

abr backup undelete --id <id> 

Every restore point of the chain in the recycle bin comes back with the status it had before the delete (a corrupt point stays corrupt): it can be restored again, and the job's retention counts it again, so a point already past the job's retention goes at the job's next retention pass. A chain with nothing in the recycle bin (deleted for good, or never deleted) is refused with backup_not_in_recycle_bin (exit code 4). When restore points taken since the delete build on older restore points of the chain, bringing the deleted ones back would put them into one segment with the newer ones; that is refused with backup_undelete_conflict, naming them, and nothing comes back. Needs backup.undelete (Administrator, Backup Administrator); recorded in the audit log. API: POST /api/v1/backups/{id}/undelete, with ?segment=<full backup restore point ID> to bring back one segment only. 

abr backup verify 

Description: Verify backup chain readability, logical dependency, and integrity. Exits non-zero unless the result is a clean "valid", so `abr backup verify --id <id> || alert ...` reacts to a "warning" or "invalid" verdict instead of always seeing exit 0. 

abr backup verify --id <id> [--quick] 

Notes: 
• The manifest of every restore point checked (manifest.abrm in its session folder) is read too and compared with the copy the catalog keeps of it. One that cannot be read, is gone while the disk backups are there, or differs from that copy is written again from the copy, and the verify answers "warning" naming the point; when the write fails, the point is marked manifest_pending and repo verify and repo rescan write it later; a read-only repository is not written. Either way a restore uses the catalog's copy. A manifest that cannot be read or is gone while the catalog holds no copy of it makes the verify "invalid": that point cannot be restored. A manifest the disk tool cannot fetch (a repository out of reach) is a warning and nothing is written. What abr repo rebuild or abr backup import added to the copy of a point it recovered, a disk's exact size or the VM's name and id, is no difference. Restore points waiting for deletion are not checked. A restore from the point's own repository uses the catalog's copy, and logs it when the repository's is damaged or differs from it. A verify that finds a manifest no restore could use sends the backup.verify_failed event. 
• A restore point whose data the disk tool finds damaged (a data range that fails its checksum) is marked corrupt, and so is every point that builds on it; the points it builds on and the older chains stay as they were. A check that could not be made (a file it could not read, a repository it could not reach, a missing key) fails the verify without marking anything. In a local or SMB repository that includes a data file whose ranges give a read error partway, for example while the file server does not answer: the verify names the read error and how many ranges were not checked. A range that was read and fails its checksum, and a data file that ends too early, are damage, also when other ranges of the same file could not be read. In an S3 repository a data object (.abrd) none of whose data ranges can be read is one error that names its key and bucket, not a corrupt data range each: missing, when S3 answers that the key does not exist, or else unreadable, with what S3 answered. There a range that cannot be read while the storage still gives out other data counts as damaged, so the point is marked corrupt; a verify that reads it again clears the mark. While the storage is busy or out of reach, the disk tool tries a read again for about 45 seconds. When the storage gives out no data after that, the verify fails without marking anything. The check of a disk may take as long as its data is being read. One that has read nothing for BACKUPSERVER_VCENTER_TOOL_TIMEOUT_SECONDS (900 s by default) is stopped: the verify fails, says how far the check got and marks nothing. A missing index object (.abri) reads "Backup artifact not found in storage" and marks nothing. 
• Each new manifest records, for every disk backup and in every kind of repository, S3 included, the SHA-256 of its whole index (.abri), as the disk tool reported it when it wrote the backup (index_digest). The index holds the place and the checksum of every block, so the digest tells the point's own files from files that were changed and from those of another backup, even when both are intact and have the same size. backup verify, repo verify and the verify schedule compare it with the index in the session folder. When they differ, for example after the files of another full of the VM were copied into the folder, the disk is an error that names the disk, its files and the restore point, the verify is "invalid", and the point is marked corrupt with the reason "found a changed index, or the files of another backup, in its place", without reading the data. abr restore start and abr restore files open compare the files of the point and of the points it builds on before they start, and refuse such a point (409 restore_point_foreign_files), naming the disk; restore start --backup refuses it the same way while no verify has marked it, and once a verify has, it takes an earlier point. A synthetic full and a backup copy compare the files of the points they read before the merge or the copy starts, and the session fails naming the disk instead of writing a new point from those files. The disk tools and the Proxmox VE provider get the digests too and compare them when they open a backup, before anything is written to a disk; tools older than the option are not given any. An index in S3 that the disk tool refuses to open, for example one with a record that has no length, is compared as well. When S3 does not answer for an index, the comparison is left to them. Once the point's own files are back, a verify clears the mark. 
• The digest is taken from the server's catalog. It does not protect the data itself: in a backup without encryption, data and index together with the manifest can still be exchanged by someone who may write into the repository, and a server that was rebuilt from the repository takes the manifests from there. 
• Restore points of v26.12 in a local or SMB repository have the SHA-256 of the first 4096 bytes of the index alone (index_sha256), its header, and are compared by that; it is still recorded beside the digest. It finds the files of another backup, not a change behind the header. Points written before v26.12, and those of v26.12 in S3 repositories, record nothing and are not compared. Neither are points whose manifest records the fingerprint of a header read as zeros (ad7facb2586fc6e966c004d7d1d16b024f5805ff7cb47c7a85dabd8b48892ca7), which v26.12 wrote when something listed the session folder of an SMB repository while a Hyper-V host wrote into it: they can be restored, and a verify clears their mark. A header without the signature of an index is not recorded, with a warning in the server log. 
• --quick reads no data. It compares the digests above, checks the index of each disk backup and the size of its data file, and on S3 storage that keeps CRC32C checksums of whole objects (AWS S3, MinIO, RustFS) it asks for the checksum the storage took when the data was uploaded and compares it with the one the index gives: one request for each disk, whatever its size. So it finds a data object that is missing, cut short or the one of another backup, and marks the point corrupt. It proves that the storage was given the right data, not that it still holds the data intact, so it does not replace a verify, and it clears no mark. Where there is no checksum to compare, as in a folder, for a backup of an earlier version or with storage that does not keep one, the report lists the disk under data_not_compared with the reason, and the result stays "valid". API: POST /api/v1/backups/{id}/verify with {"quick": true}; 409 disk_tool_too_old when the server's disk tool cannot do it. 
• A corrupt point is not offered for restore: abr backup list shows the chain as "corrupt, N point(s) corrupt" (once a newer point is not corrupt, after the active full that follows, as "available, N point(s) corrupt" until the corrupt points are deleted), backup info and restore list show each point's status, and abr restore start refuses it, naming the damaged point and when it was found. restore start --backup takes the newest point of the chain that can be restored, and when it passes over newer points the restore session warns (newer_points_unavailable), naming each of them and why it cannot be restored; when none can be restored, it refuses with the reason of the newest point, the same as restore start --point-id of that point. 
• The job's next run for that VM takes an active full (reason DamagedChain) instead of building on the damaged chain, and a forced --synthetic is refused until then; a backup copy job copies a full. Scheduled synthetic fulls become active fulls the same way. 
• When a run starts, the server also looks whether the files of the VM's last backup, and of those it builds on, are still in the repository (not for S3 repositories). Restore points whose files are gone, deleted by hand for example, are marked missing with a warning in the session; a restore point whose index (.abri) is left but whose data file (.abrd) is gone counts as gone too, while an empty data file of a backup with no changes is whole. The run goes on from the newest backup that is still whole, or takes an active full (reason MissingBackups) when there is none. 
• A later verify that finds the data intact again (the file restored, the storage repaired) clears the marks. Retention deletes corrupt points by age like any other. 
• The same marks come from a job's verify schedule and from abr repo verify. A verify that found damage or could not check every point sends the backup.verify_failed event (see doc/Notifications.md). 
• A repository whose disk or share is not mounted (see Disk that is not mounted under abr repo verify) is not read: backup verify is refused at once (409 repository_disk_not_mounted or repository_share_not_mounted) with the message that names the disk and what to do, starts no session and changes no restore point. A run of the job's verify schedule fails its session with the same message and sends the backup.verify_failed event. Restore points waiting for deletion do not count. 

abr backup key add 

Description: Give encryption keys back to the restore points of a chain that have none, as after a rebuild of the catalog without a configuration backup. Every encrypted point without a key is tried with each key given, at most 32: the disk tool decrypts the first stored chunk of one of its disks. A point a key opens keeps it, encrypted with the server's credential key, and its job notes it under the key number the point's manifest names; a point that stored no data of its own, such as an incremental without changes, takes the key of its job with that number. The report gives the points each key opened and names the points no key opens and those whose backups cannot be read; the command exits 4 then. Keys are read from ABR_ENCRYPTION_KEY (one), given with --encryption-key (repeatable; a value on the command line is visible to local users), or prompted for one after another until an empty line. API: POST /api/v1/backups/{id}/keys with {"encryption_keys": [...]}. Permission: backup.import. 

abr backup key add --id <id> [--encryption-key <key>]... 

abr job key add 

Description: The same for every restore point of a job. It says whether the job, an encrypted one, still needs the key of its next backups, which abr job edit --set-encryption gives. API: POST /api/v1/jobs/{id}/keys. Permission: job.edit. 

abr job key add --name <name> [--id <id>] [--encryption-key <key>]... 

abr backup import 

Description: Import backups from a folder this server did not write, such as a repository folder kept after the server was lost. 

abr backup import --path <path> --repo <name> 

Examples: 
abr backup import --path /mnt/old-repo --repo "Recovered" 
abr backup import --path /mnt/old-repo/<job id>/<vm id> --repo "Recovered" 
abr backup import --path /mnt/old-repo/<job id>/<vm id>/<session> --repo "Recovered" 
abr backup import --path "" --repo "S3-Recovered" 

The server finds the sessions and reads their manifests through the disk tools (list --recursive --metadata, then meta_load --recursive for a folder of several sessions, else meta_load), in file and S3 repositories alike, and opens no file of the repository itself. A session is a folder that holds a manifest or a disk backup; its manifest is manifest.abrm, or the manifest.json of a session written by 26.11 or earlier, read only when the tool reports that there is no manifest.abrm. A manifest.abrm that cannot be read fails that session and is never answered with manifest.json. In an S3 repository the server also asks whether its bucket has Object Lock, and when it has, one more call (info --recursive) gives until when each new point is held, as abr repo rebuild does, so backup info shows IMMUTABLE UNTIL and a backup delete before that date waits for it; when the tool cannot answer, the points are imported without the date. The server's own metadata in the repository (configuration backups, the folders of repository checks) is not taken for a session. In a file repository --path is a folder, absolute or relative to the repository's folder; in an S3 repository it is a path under the repository's prefix, and "" is the whole repository. 

--path is one session folder, or any folder above sessions: the repository's root, a job's folder or a VM's folder. For a folder above sessions, every session found under it is imported as below, oldest first by the time its manifest records, so each incremental follows the session it builds on. A session already in the repository is left as it is (already_imported), and a session that cannot be imported is named with the reason (failed) while the others are still imported; run the command again after fixing it, and only what is missing is added. The table lists each session with its result and chain, followed by a count line; the command exits 4 when a session failed. --output json gives sessions_found, imported, already_imported, failed, backup_ids and sessions. A folder with no session under it is refused (422 invalid_import). API: POST /api/v1/backups/import with {"path", "repo"}; a session folder answers with the chain as before, a folder above sessions with the counts and the sessions. 

For one session: The import is catalog-only: the restore point refers to the files where they are, and they are read from that folder even when the session was written at another path, as after a repository folder was moved or copied to a new server. The point keeps the restore point ID, job ID, session ID, backup type and time its manifest records, as abr repo rebuild does: a manifest of 26.11 or earlier gets an ID derived from the repository and the session, and a point ID the catalog holds already for another session a new one. A job or inventory the catalog lacks is recreated from the manifest, disabled, as abr repo rebuild recreates it; a manifest without a job ID gives the job "Imported Backup". Sessions written by other servers are imported too. An incremental joins the chain of the session it builds on, so a chain is imported full first, then each incremental in order; an incremental whose parent session is not imported yet is refused (409 import_parent_missing, naming the folder to import first). A session already in the repository is refused too (409 import_already_done, naming its restore point), so one folder never becomes two points. backup verify and abr repo verify check an imported chain in the folder it was imported from, at the path it was written to or at another one. In a repository whose sessions are locked (a protected share of this server, or an SMB repository with a host account), an imported session is locked only when its folder lies in the repository's folder; one imported where it lies elsewhere, such as in another repository, is left as it is and its restore point shows SESSION LOCK failed with that reason, which the background pass does not try again. Copy the chain into the repository's folder and import it from there to have it locked. 

RESTORE COMMANDS 

Logical recovery orchestration to provision data back into working environments. 

abr restore list 

Description: Show restore points that can be used for VM recovery. 

abr restore list [--vm <name-or-id>] [--backup <backup-id>] [--inventory <name-or-id>] [--job <name-or-id>] [--output json] 

--job lists the restore points one job wrote, a backup job or a backup copy job; with --output json a copy carries copy_source: the source job, repository and restore points it was copied from. A point's time (CREATED, taken_at in --output json) is the time of the VM state it holds: for a copy, the time of the source restore point it was copied from, so a copy made days later shows the day the VM was in that state; the time the copy was made follows in a COPIED column (copied_at, empty for a point that is not a copy). created_at in --output json stays the time the point itself was written. 

Note: 
This command returns stable restore-point records including point ID, backup ID, VM ID/name, inventory, repository, time, type, and status. Empty results return success with `items: []`. 

abr restore point list 

Description: Show restore points for a specific VM using its unique identifier. CONSISTENCY tells a quiesced restore point from a crash-consistent one, which matters when the VM runs a database. 

abr restore point list --vm-id <id> [--output json] 

Example: 
abr restore point list --vm-id vm-28491-prod 

abr restore context 

Description: Show what a restore point can be mapped to: its disks, network adapters, source datastores and source networks, each with the target it falls back to. 

abr restore context --restore-point <id> [--target-inventory <name> | --target-inventory-id <id>] [--output json] 

Example: 
abr restore context --restore-point rp-2026-05-16-0200-f1 

Note: 
The SOURCE column holds the exact names the mapping flags take: a datastore name for --datastore-map, a network name for --network-map, a disk label or ID for --disk-datastore, and an adapter label or ID for --nic-network. Two adapters on one source network produce one network row each but separate adapter rows, which is the difference between --network-map and --nic-network. JSON output carries the whole context, including every disk and adapter ID and the targets the restore point can reach. In a Hyper-V failover cluster or a Proxmox VE cluster, a volume or storage each node has of its own (C:, local-lvm) is listed once per node, with that node's own free space and an ID that names the node; a volume the nodes share (a Cluster Shared Volume, a shared storage) is listed once for all of them. --datastore takes the name, and the restore writes to the one of its target host. 
--target-inventory shows the targets of one inventory alone. An inventory of another platform than the restore point's adds the disk controllers and adapter models a restore with --convert can choose there, and what rules such a restore out. 

abr restore start 

Description: Start a full VM restore workflow from a selected restore point or backup chain. When vCenter reports that it could not create the restore's VM but the host makes it after all, the restore waits up to 60 seconds for a VM with that name, on the target host and with the restore's annotation, removes it and says so in the session; one it cannot remove leaves a restore_vm_left warning that names it. A restore onto a new VM name that another restore in the same inventory is still restoring onto (queued or running) is refused at start (409 restore_target_busy, which names that session), and so is an in-place restore of a VM that another in-place restore is still writing to; two restores that reach vCenter at the same moment with one name create the VM once, and the other fails without touching it. 

abr restore start --restore-point <id> --target-inventory <name> --target-host <host-or-id> --datastore <name-or-id> --new-name <name> [--network-map <src=dst>] [--nic-network <adapter=dst>] [--datastore-map <src=dst>] [--disk-datastore <disk=dst>] [--power-on] [--preserve-mac] [--disk-provisioning thin|thick|eager-zeroed] [--preserve-firmware | --no-preserve-firmware] [--disconnect-nics] [--cluster-role | --no-cluster-role] [--wait] 

Alternate source resolution:
abr restore start --backup <backup-id> [--vm <name-or-id>] --target-inventory <name> --target-host <host-or-id> --datastore <name-or-id> --new-name <name> [--network-map <src=dst>] [--nic-network <adapter=dst>] [--datastore-map <src=dst>] [--disk-datastore <disk=dst>] [--power-on] [--preserve-mac] [--disk-provisioning thin|thick|eager-zeroed] [--preserve-firmware | --no-preserve-firmware] [--disconnect-nics] [--cluster-role | --no-cluster-role] [--wait] 

Legacy compatibility:
abr restore start --point-id <id> [--name <new-name>] [--target-inventory <name>] [--target-host <host>] [--target-datastore <name>] [--network-map <src=dst>] [--nic-network <adapter=dst>] [--datastore-map <src=dst>] [--disk-datastore <disk=dst>] [--repo <name>] [--power-on] [--preserve-mac] [--disk-provisioning thin|thick|eager-zeroed] [--preserve-firmware | --no-preserve-firmware] [--disconnect-nics] [--in-place] [--force] [--wait] 

VMware restore points:
A VMware restore point records, for each network adapter, its model (VMXNET3, E1000E, E1000, VMXNET2, VMXNET, PCNet32, SR-IOV, PVRDMA), its MAC address and its address type, and for the VM its cores per socket (and on vSphere 8 whether they are chosen automatically), whether it has a vTPM, its CD/DVD drives, its video card, its remote console limit, its latency sensitivity and its CPU and memory hot plug, and for each adapter and drive whether the guest may connect it. It also records the VM's notes, whether vSphere HA protects it and, of a running guest, the network as VMware Tools report it (addresses, gateways, DNS servers and, from Windows guests, DHCP); a restore to VMware uses none of these. abr restore context --output json shows them: model, mac_address and mac_address_source (restore_point, or inventory for a point made before MAC addresses were recorded) on each adapter of source_vm.nics, cores_per_socket and tpm_enabled on source_vm, and supports_preserve_mac with preserve_mac_unavailable_reason under capabilities.
• A restore as a new VM creates each adapter with its recorded model. A model the target cannot create falls back to VMXNET3 with a warning that names the adapter and both models: SR-IOV and PVRDMA always (they need a physical function or RDMA set up on the target host, which a restore does not choose), and a model the target does not offer for the VM's guest OS. The VM gets the recorded cores per socket; automatic cores per socket stay automatic, and a value that does not divide the vCPU count gives one core per socket, with a warning.
• --preserve-mac gives each adapter its recorded MAC address as a manual one. It is off by default, since the source VM may still be on the same network: two VMs with one MAC address break the network of both. ESXi does not power on a VM with some addresses as manual ones: 00:0c:29 (the addresses ESXi makes itself, so a VM made on a standalone ESXi host cannot keep its own), 00:05:69, and 00:50:56:40-7F and 00:50:56:C0-FF. An adapter with such an address gets a new one, with a warning (mac_address_not_kept). The option is refused (422 restore_option_unsupported, with the reason) for a restore point made before MAC addresses were recorded, one with no network adapters or with an adapter that had no MAC address yet (a VM never powered on with it), and for Proxmox VE restore points unless they go to another platform with --convert. A Hyper-V adapter gets the address as a static one; the option is refused for a Hyper-V restore point with an adapter whose dynamic address is all zeros (the VM had not run with it). An in-place restore of a Hyper-V VM gives an adapter it adds the recorded address with the option, and a static address of the backup without it.
• --disk-provisioning thin, thick or eager-zeroed sets how the restored disks are provisioned (disk_provisioning in the API); without it each disk is as its source was. An eager-zeroed disk is zeroed in full when it is made, which takes time on a large disk. Over the vSphere SOAP API restored disks are always thin, with a warning. A Hyper-V restore makes thin disks dynamic and thick ones fixed; on Proxmox VE the storage decides. 
• --no-preserve-firmware lets the target decide the VM's firmware (preserve_firmware: false in the API) and is refused for a VM with EFI, which would not boot; --preserve-firmware, the default when the restore point records the firmware, keeps it. 
• A VM that had a vTPM gets a new, empty one: its contents are kept in the VM's encrypted NVRAM, not in the backup. So BitLocker asks for the recovery key at the first start, and keys sealed in the old vTPM are lost; the session says so (vtpm_new). A vTPM needs EFI firmware and a default key provider in vCenter for the target host. Without them, and on a standalone ESXi host, the VM is restored without one, with a warning that says why (vtpm_not_restored); so it is when vCenter refuses to create the VM with a vTPM (for example for an account without the Cryptographer privileges): the VM is then created without one.
• A restore as a new VM gives it the recorded CD/DVD drives at their SATA or IDE slots, empty and not connected (the backup holds no media; a SATA controller is added when no disk needs one), the video card with its memory, displays and 3D settings, the remote console limit, CPU and memory hot plug and the guest control of each adapter and drive; the session names each drive. A latency sensitivity other than low or normal needs CPU and memory reservations, which a restore does not set: the VM gets the default, with a warning (latency_sensitivity_not_kept). A drive at a slot a disk takes, or on another controller, is left out with a warning (cdrom_not_restored). When vCenter refuses to create the VM with them, it is created with vCenter's defaults for them, with a warning (vm_settings_not_kept); they are given up before a vTPM. The disk format version (vDiskVersion) is not a setting: ESXi raises a disk from 1 to 3 at its first snapshot with change block tracking on, so the restored disks are 3 again after the VM's first backup.
• An in-place restore keeps the adapters it pairs with the recorded ones as they are, MAC address included. An adapter it adds gets the recorded model and, with --preserve-mac, the recorded MAC address, unless another adapter of the VM already has it. It sets the cores per socket back with the vCPU count, and adds a vTPM the VM lacks, with the same checks, once its snapshot abr-in-place-<id> is removed (a vTPM cannot be added while a VM has snapshots); a vTPM that cannot be added is a warning and does not undo the restore.
• A disk whose chain holds no full backup to start from, as an incremental whose full backup is lost, is refused before the VM is created ("The chain of restore point <id> holds no full backup of disk <disk> to start from"), whatever the status of the point, as abr restore files open and a Hyper-V or Proxmox VE restore refuse it.
• A restore point made before these were recorded restores as before (as a new VM: VMXNET3, new MAC addresses, the target's default cores per socket, which vSphere 8 chooses itself, no vTPM, no CD/DVD drive and vCenter's defaults for the video card and the other settings; in place: the VM keeps its cores per socket, vTPM, drives and settings, and an adapter it adds is a VMXNET3 with a new MAC address), and the session names what the point does not record.

Proxmox VE restore points:
A Proxmox VE restore point goes back to a Proxmox VE inventory. --target-host names a node, --datastore and --datastore-map name storages that hold VM disks on that node, --disk-datastore takes a disk's config key (scsi0, efidisk0, tpmstate0), and --network-map and --nic-network map the bridges of the adapters (net0, net1). PVE restores the VM from the configuration its backup recorded, and each disk from its newest full backup and the incrementals on top of it.
• A new VM gets the cluster's next free VMID, new MAC addresses and a new SMBIOS uuid. Its name must suit PVE: letters, digits and hyphens, in parts separated by dots, up to 63 characters. A restore to a new VM that fails or is stopped removes the VM it had created.
• An in-place restore turns the VM off and restores over it, keeping its VMID, MAC addresses and SMBIOS uuid, with each disk on the storage the VM keeps it on now. PVE removes the VM's disks before it writes the restored ones, so an in-place restore that fails leaves the VM without them; restore it again. It is refused while the VM is protected or locked, and when the VM with the backup's VMID is no longer named as it was at the backup. It is refused before the VM is turned off, leaving it as it is, when the node lacks a bridge one of the VM's adapters was backed up on, since the restored VM could not start; an in-place restore takes no bridge mapping, so add the bridge to the node, or restore the VM as a new VM and map the adapter with --network-map or --nic-network. It is also refused, before the VM is turned off, when that VMID now holds another VM: from PVE 9.3 on (pve-manager 9.2.33) each VM carries an identity (uid in its meta setting), and a VM whose uid differs from the uid of the backed-up VM is another VM, for example one that got the VMID after the backed-up one was removed; PVE would refuse to restore over it, so AltaStor leaves it as it is, running or not, and says to restore the backup as a new VM. A backup or a VM without such a uid (made before PVE 9.3) is not checked. The VM stays in the inventory under its name after the restore, so a second in-place restore is accepted without a rescan: the inventory names a Proxmox VE VM by its configuration, not by the cluster status, which PVE refreshes only every few seconds and which names a VM "VM <VMID>" while it is being restored.
• The storage decides how a restored disk is provisioned, so a disk type is not applied.
• A storage that the last rescan found not active on the target node (an unmounted mount point, a storage that cannot be reached) is refused with 409 datastore_inactive, naming the storage and the node, before its free space is counted; --datastore-map and --disk-datastore are checked the same way.

Restore to another platform:
abr restore start --restore-point <id> --convert [adapt|disk-only] --target-inventory <name> --target-host <host-or-id> --datastore <name-or-id> --new-name <name> [--network-map <src=dst>] [--guest-network keep|dhcp] [--preserve-mac | --new-mac] [--keep-old-tools] [--no-new-tools] [--power-on [--wait-first-boot]] [--disk-controller <model>] [--adapter-model <model>] [--nic-vlan <adapter=VLAN>] [--dry-run | --yes] [--wait] 
--convert restores the VM as a new one on another platform than it was backed up on and changes its guest to run there; disk-only writes the disks as they are. The command first shows a report: what rules the restore out, what to know before it, and what the new VM does not get. For a restore that changes the guest, the server first reads the guest from the restore point, which the command waits for. --dry-run ends there, with exit code 0 when the restore is possible. Otherwise the command asks before it starts a restore with warnings, and --yes accepts them. --nic-vlan gives one adapter a VLAN, 1 to 4094 or none; a VMware restore point does not record the VLAN of a port group, and VMware as the target takes none. It needs restore.cross_platform besides restore.start. This version checks and reports such restores, but cannot run them on VMware, Hyper-V or Proxmox VE yet. See CrossPlatformRestore.md. 

Unavailable target: a target inventory that its last scan or check found unavailable refuses the restore (409 target_inventory_unavailable), and the message and error.details.error give the reason the inventory recorded, as abr inventory info shows it in status_error and last_scan_error. For Proxmox VE that names the API that refuses AltaStor's API token or the nodes that refuse its SSH key, with the fix: set the cluster up again with abr inventory edit --password and root's password. An inventory that recorded no reason is refused with a message that names abr inventory rescan.

Targeted Restore Scenarios: 
 
1. In-Place Recovery (Restore the original VM over itself) 
Description: The original VM is damaged or unavailable, and the backup must be restored over the existing production object, at its own original host, datastore, and name. 
Syntax: abr restore start --point-id <id> --in-place --force [--power-on] 
Example: abr restore start --point-id rp-2026-05-16-0200-f1 --in-place --force --power-on 

--in-place selects this mode explicitly. It cannot be combined with --target-inventory/--target-host/--datastore/--new-name -- in-place restore always uses the source VM's own placement, never a caller-supplied one. A restore point a backup copy job made is restored in place the same way (scenario 3 below). 

An in-place restore keeps the VM itself and replaces only its disks, so everything vCenter keeps on the VM object stays as it is: its moRef, SMBIOS uuid and instanceUuid, MAC addresses, VM folder, resource pool, notes, vCenter tags, custom attributes, the permissions and alarms set on it, and the HA/DRS rules and overrides that name it. Backup jobs, backup chains, monitoring and other systems that refer to the VM keep matching it. On VMware the restored disks are written next to the current ones, each in the folder of the disk it replaces and named <disk>-r<id>.vmdk, through a temporary VM <vm>-restoring-<id>; the VM keeps running meanwhile. Once every disk is written, the VM is turned off and a snapshot abr-in-place-<id> is taken of it, so that it can go back exactly as it was. Then, in one reconfiguration, it is switched to the restored disks and its disk controllers are set to those of the restore point (a missing controller is added, one of another type on the same bus is replaced and the disks on it move to the new one); then its CPU count, cores per socket, memory, network adapters (matched by label, else by order: added, removed, or put back on their network and connection state), firmware, Secure Boot and boot order are set back to the restore point. Only when all of that is done is the snapshot removed; then a vTPM the restore point records and the VM lacks is added (see VMware restore points), and the disk files nothing uses any more and the temporary VM are deleted. A disk the VM has and the restore point does not stays attached, with a warning (in_place_disk_kept). The VM's own snapshots are kept: they keep the disks the VM had before, so reverting to one brings that state back. vCenter removes no disk file a later change of the snapshots leaves unused, so the session names them with a warning (in_place_snapshot_disks): reverting to a snapshot leaves the restored disks unused, and deleting the snapshots leaves the disks the VM had before; delete them by hand then. Disk files nothing uses any more after the restore (the replaced disks, the snapshot's delta, their change-tracking files) are deleted by the restore itself. The VM stays powered off afterwards unless --power-on is given. The VM is found by its moRef, or by its instance UUID once it was registered again. The restore is refused before anything is written when the VM is not found, needs its disks consolidated, or has a disk to replace that is a raw device mapping or a linked clone of another VM's disk. If the restore fails or is stopped before the switch, the VM is not touched and the temporary VM and the restored disks are removed; if anything fails from the snapshot on (the switch, the controllers, the configuration, removing the snapshot), the VM is reverted to the snapshot, the snapshot is removed, and the VM is powered on again if it was on. A server restart during an in-place restore is settled the same way when the server starts: while the snapshot is there, the VM goes back to it; once it was removed, the restore is finished and the session says so. If vCenter cannot be reached then, the next in-place restore of that VM settles it first. A restore to a new name is the opposite by design: it creates a separate VM with its own identity, which is what cloning a machine alongside the original calls for. 
--force authorizes the overwrite once --in-place has been selected; it has no effect and no meaning without --in-place. Omitting --in-place leaves the flag rejected outright, since there is nothing for it to authorize. 

Requires that the backup captured the VM's original host and datastore -- if the source VM's placement is unknown, in-place restore is refused with restore_mode_unsupported. 
 
2. Out-of-Place / Advanced DR (Restore as a new VM on another host) 
Description: A duplicate VM is deployed on a secondary host or recovery site for testing or disaster recovery. The new name may contain spaces ("SQL 01 DR"); on vSphere the VM and all its disks go into one datastore folder named after it with dashes for the spaces ([DR-SSD] SQL-01-DR/), and a name whose VM or datastore folder already exists is refused before anything is made. 
Syntax: abr restore start --restore-point <id> --new-name <new-name> --target-inventory <name> --target-host <host> --datastore <name> [--network-map <src=dst>] [--nic-network <adapter=dst>] [--datastore-map <src=dst>] [--disk-datastore <disk=dst>] [--power-on] [--disconnect-nics] 
Example: abr restore start --restore-point rp-2026-05-16-0200-f1 --new-name VM-SQL-01-DR --target-inventory DR-Inventory --target-host esxi-dr-01.company.local --datastore DR-SSD --network-map Production=DR-Network --datastore-map SATA-BULK=DR-SATA --power-on 
Example (one disk and one adapter placed on their own): abr restore start --restore-point rp-2026-05-16-0200-f1 --new-name VM-SQL-01-DR --target-inventory DR-Inventory --target-host esxi-dr-01.company.local --datastore DR-SSD --disk-datastore "Hard disk 2=DR-SATA" --nic-network "Network adapter 2=DR-DMZ" --power-on 

--disconnect-nics leaves the restored VM's network adapters disconnected (connect_nics: false in the API), for a copy restored beside a source VM that still runs: the copy gets new MAC addresses, but its guest keeps the source's IP settings. A VMware adapter keeps its network but does not connect, now or at power-on; a Hyper-V adapter gets no virtual switch; a Proxmox VE adapter keeps its bridge with its link down. Connect them by hand once the guest's addresses are changed. It is for a restore as a new VM; with --in-place the CLI refuses it, since an in-place restore puts the adapters back as the restore point records them on every platform, and the server ignores connect_nics: false for an in-place restore on every platform. connect_nics: null connects them, as when the field is left out.

--cluster-role makes a Hyper-V VM restored as a new VM highly available in the cluster of its host (cluster_role: true in the API), and --no-cluster-role keeps it a VM of its host alone (false). Without either, the restored VM gets a cluster role when the source VM had one and the restore can give it one: the target host is a cluster node and the VM's configuration folder and disks are on a Cluster Shared Volume or an SMB share. When the source had a role and the restore cannot give it one, the session warns and names the files on local storage. --cluster-role is refused before anything is written when the host is not a cluster node or a file would be on local storage. A role that cannot be added after the disks are written is a warning: the VM is restored and can be given its role in Failover Cluster Manager. Both are refused for --in-place, which keeps the VM's own role, and for other platforms.

Windows guests: a VM restored to a new location is a new machine to Windows, so with its default SAN policy (OfflineShared) it brings the system disk up but leaves the data disks Offline in Disk Management. The data is there; bring the disks online in the guest with PowerShell: Get-Disk | Where-Object IsOffline | Set-Disk -IsOffline $false (and Set-Disk -IsReadOnly $false for a disk that comes up read-only), or set the policy in the source VM beforehand, so later restores come up online: diskpart, then san policy=OnlineAll. 

DATASTORE PLACEMENT 

--datastore is the target for the whole VM: every disk lands there, whatever datastore it came from. --datastore-map overrides that for one source datastore, which is what a VM spread over several datastores needs -- a system disk on SSD and a 2 TB database on bulk storage should not both land on the SSD. Repeat the flag per source datastore; disks whose datastore is not named keep going to --datastore. 

The source datastore is read from the restore point's own manifest, so mapping works for restore points taken before this option existed, and even when the source VM no longer exists. A mapping that names a datastore the VM does not use is rejected rather than silently ignored, and each target is checked for free space against only the disks that actually land on it. 

--disk-datastore places a single disk, named by the disk label or ID that abr restore context lists ("Hard disk 2"). It covers the layout --datastore-map cannot express: all disks on one datastore at the source, where only the data disk should move to faster storage at the target. Disks that shared a source datastore no longer have to travel together. 

Precedence is disk, then source datastore, then whole VM: --disk-datastore wins over --datastore-map, which wins over --datastore. A disk the restore point does not carry is rejected rather than ignored, and so are a --nic-network adapter and a --network-map source network it does not carry (abr job create-replication too); the refusal names the value and lists what the point carries, e.g. "Network map names a source network this restore point does not carry: aqa-src-x (the point carries: VM Network)", and free space is still checked against the datastore each disk actually lands on, per-disk placement included. 

In-place restore takes no mapping and no disk placement: each restored disk goes to the datastore and folder of the disk it replaces, and a disk the VM no longer has goes back to the datastore it came from (into a folder named like the VM's own), or to the VM's own folder when the host does not see that datastore, so a VM spread over several datastores stays spread. 

NETWORK PLACEMENT 

--network-map is keyed by source network name: every adapter recorded on that network goes to the named target. --nic-network places a single adapter, named by the adapter label or ID that abr restore context lists ("Network adapter 2"), which is what two adapters on one source network need -- a map keyed by network name cannot tell them apart and sends both to the same target. 

Adapters left unnamed keep the automatic same-name match, so naming one adapter or one network does not force you to name the rest: an adapter whose source network exists on the target host under the same name lands there by itself. Only an adapter whose network the target cannot match at all is refused. 

A source named twice with different targets is refused for all four mapping flags instead of silently taking the last value; naming the same source twice with the same target is accepted. 

JSON output:
- `abr --output json restore list` returns `{ "items": [...] }`
- `abr --output json restore start ...` returns the queued restore session ID plus source and target placement details

Tracking progress:
- Pass --wait to follow the restore's real progress (abr-vmdk-tool's own percent per disk) on stderr as a live bar until it finishes, then print the final session state -- no separate command needed. Exits non-zero if the restore session does not end completed, same as `job start --wait`.
- Without --wait: use `abr session list`, then `abr session info --id <restore-session-id> --watch` to attach to it afterward.
- Use `abr session log --id <restore-session-id>`
 
3. Restore from Backup Copy (From remote / disaster storage) 
Description: The source backups are lost or their repository is unreachable, so the VM is restored from the restore points a backup copy job made in its own repository. A copy is a restore point of its own, with its own ID, and is restored in place or to a new VM exactly like any other: no --repo and no encryption key are needed (the copy job's key is used; a key given with --encryption-key that is not the one the copy was written with, such as the source job's, is refused before the restore starts with 409 encryption_key_mismatch), and the source repository and the source backups are never read. 
Find the copies: abr restore list --vm <name> lists them next to the source points (the REPOSITORY column tells them apart); abr restore list --job <copy job> lists only the copies. 
Syntax: abr restore start --restore-point <copy point id> (--in-place --force | --new-name <name> --target-inventory <name> --datastore <name>) [--power-on] 
Example: abr restore start --restore-point 6b0f2c1e-8d4a-4c55-9a1e-3f7d2b9c8e10 --new-name sql-01-dr --target-inventory DR-Inventory --datastore DR-SSD --power-on 
--repo, if given, only checks that the restore point is in that repository; the ID of a source point with the copy's repository is refused, since the copy has an ID of its own. 

FILE-LEVEL RESTORE COMMANDS 

Browse the files of a restore point and download them, without restoring the VM. A session opens one restore point; it is yours, and only you and administrators see it. It closes after 30 minutes without a request, after 8 hours in any case, or with abr restore files close. While it is open, retention keeps its restore point's chain. See FileLevelRestore.md. 

Paths name a volume of the session as the guest does: /etc/hosts on a Linux system, C:/Users or C:\Users on a Windows drive. A volume the guest does not mount is named by its ID in the session: v3:/data. abr restore files volumes lists them. 

abr restore files open 

Description: Open a restore point's file systems. The session answers at once and is ready when its volumes are known; --wait follows it until then and lists them. Needs restore.files_browse (Administrator, Backup Administrator, Restore Operator). 

abr restore files open --restore-point <id> [--repo <name> | --repo-id <id>] [--encryption-key] [--wait] 

Examples: 
abr restore files open --restore-point 2a4da747-11f8-4be5-9ad8-5e4be6428b33 --wait 
abr restore files open --restore-point <copy point id> --repo offsite-copy 

--repo, --repo-id: read the point from a backup copy's repository. --encryption-key: the key of an encrypted point whose key the server does not hold; a wrong key is refused before the session opens. A session that does not open exits with code 4 and its reason. Too many open sessions answer 409 flr_session_limit (4 per server, 2 per user by default). 

abr restore files sessions 

Description: List your open sessions; administrators see every user's. --ended lists ended ones too. BUSY shows what holds a session: a download with the bytes of its archive made so far, a search (find) or a count (size); requests wait for a search or a count and are refused during a download (409 flr_session_busy). 

abr restore files sessions [--ended] [--output json] 

abr restore files volumes 

Description: List the operating systems and volumes a session found: where the guest mounts each volume or its drive letter, its type and size, and why a volume cannot be read (LUKS or BitLocker encrypted, ReFS, Storage Spaces). 

abr restore files volumes --session <id> [--output json] 

abr restore files ls 

Description: List a folder, a page of up to --limit entries (1000) sorted by name, with type, size, time, mode, owner and link target. When there are more, the next page's --cursor is printed on stderr; --all follows every page. Without a path: the root of the guest's system volume. 

abr restore files ls --session <id> [<path>] [--limit <n>] [--cursor <name>] [--all] [--output json] 

Examples: 
abr restore files ls --session <id> /etc 
abr restore files ls --session <id> C:/Users --all 

abr restore files find 

Description: Search below a folder by name: a glob such as *.conf, or a name, which matches the names that contain it, case-insensitively unless --case-sensitive. The search stops at --limit matches (1000, up to 10000) or after --seconds (60, up to 600) and says so on stderr. There is no file index: a search reads the folders. 

abr restore files find --session <id> <pattern> [--in <path>] [--case-sensitive] [--limit <n>] [--seconds <n>] [--output json] 

Example: abr restore files find --session <id> "*.conf" --in /etc 

abr restore files size 

Description: Count the files, folders and bytes of files and folders, to know a download's size first. 

abr restore files size --session <id> <path>... [--seconds <n>] [--output json] 

abr restore files get 

Description: Download files and folders as one archive, made while it is sent. tar.gz keeps owners, modes, times, extended attributes and ACLs; zip keeps times and leaves out links, devices and pipes. Without --format, Windows drives come as zip and the rest as tar.gz. Needs restore.files_download. 

abr restore files get --session <id> <path>... [--file <file> | --extract <folder>] [--format tar.gz|zip] [--store] [--force] 

Examples: 
abr restore files get --session <id> /etc/nginx /home/web --file web.tar.gz 
abr restore files get --session <id> C:/Users/ann/Documents --extract ./restored 
abr restore files get --session <id> /var/www --file - | tar -tzv 

--file: write the archive to this file, - for standard output; without --file or --extract, to the name the server offers (VM name and the point's time) in the current folder. An existing file is replaced only with --force; without it the command refuses before it asks the server for a download link, so a refused get uses up none of the user's 16 unused links. The file is written under a temporary name and appears only when the download is complete. --extract: unpack into the folder as the archive arrives (a zip is kept in the folder until it is unpacked). It leaves out, and names on stderr, links that point outside the folder and devices, and does not set owners: to keep owners, write a tar.gz file and unpack it with tar as root. --store: zip without compression. A download that breaks off exits with code 4 (download_broke_off) and leaves no file. The session serves no other request while a download runs. 

abr restore files close 

Description: Close a session: its worker stops and the restore point's chain is free for retention again. 

abr restore files close --session <id> 

SYSTEM COMMANDS 

Inspect health and version state. 

abr settings vsphere show 

Description: Show the server-wide vSphere API and VDDK library, which every vSphere hypervisor (inventory) without its own uses. 

abr settings vsphere show [--output json] 

It shows the API, the library (vddk_library, null when it follows the VDDK directory), the library in effect and the file it resolves to (e.g. libvixDiskLib.so.9.1.0.0), the VDDK directory and where it comes from (environment or default), whether this server can use each API now and why not (apis), every vSphere hypervisor with its own values (hypervisors), and the VDDK libraries found on the backup server (detected_vddk_libraries: path, kind librevddk, vmware_vddk or system, and the file it resolves to). abr inventory info shows one hypervisor's own values, the values in effect and where each comes from. Needs inventory.view. 

The values the server starts with. On its first start the server stores the server-wide API and VDDK library from ABR_VSPHERE_API (vddk or soap; vddk by default) and ABR_VSPHERE_VDDK_LIB (librevddk by default: the LibreVDDK library, /opt/altastor-backup/tools/librevddk/lib64/libvixDiskLib.so of the altastor-backup-librevddk package; default for the same LibreVDDK, or the VDDK directory while LibreVDDK is not installed; or a full path), which /etc/altastor-backup/server.conf can set. A value that cannot be used is not stored: the server log says why, and the API starts as vddk, the library follows the VDDK directory; the same happens when LibreVDDK is not installed. A server that already has inventories, jobs or backups when it first gets these settings, such as one upgraded from an earlier build, keeps working as before unless server.conf sets them: vddk, with the library of the VDDK directory. Once stored, the values change only through abr settings vsphere set (or the Web UI); restarts and upgrades leave them as they are. The server never changes a stored library by itself. While no library is chosen, the server follows the VDDK directory, and when that has no VMware VDDK, for example after apt autoremove removed altastor-backup-vmware-vddk on a server upgraded from 26.09, it reads the disks with LibreVDDK instead, without storing anything; once a VMware VDDK is back there, it is used again. A library chosen by its full path, for the server or for an inventory, is never replaced: when it is removed, vSphere backups that use it fail until another one is chosen, such as abr settings vsphere set --vddk-lib librevddk. 

abr settings vsphere set 

Description: Change the server-wide vSphere API and VDDK library. 

abr settings vsphere set [--api <vddk|soap>] [--vddk-lib <path|librevddk|default>] [--update-existing-hypervisors [--yes]] 

Examples: 
abr settings vsphere set --vddk-lib librevddk 
abr settings vsphere set --vddk-lib /opt/vmware-vix-disklib/lib64/libvixDiskLib.so.9.1.0.0 
abr settings vsphere set --vddk-lib default 
abr settings vsphere set --api soap --update-existing-hypervisors --yes 

At least one option is required (exit code 2); nothing is asked. A new server needs none: it starts on vddk with the LibreVDDK library when that is installed (above). A VMware VDDK library must stay in the lib64 folder of its bundle: its transport plugins are found only through that folder. 

The library is checked as for inventory add --vddk-lib. librevddk takes the LibreVDDK library the backup server has, and is refused when it has none. default takes LibreVDDK too, and follows the VDDK directory only while LibreVDDK is not installed; the VDDK directory's own lib64/libvixDiskLib.so makes it follow that directory, so it changes with ABR_VMDK_TOOL_VDDK_DIR. Hypervisors with their own values keep them, unless --update-existing-hypervisors removes the API and VDDK library of each, so they all use the server-wide values from now on. It names those hypervisors and asks first; --yes skips the question, and without a terminal to ask on it is required (exit code 2 otherwise). The command then prints the hypervisors it changed. An API the server cannot use is refused (transport_unavailable), and the server's reason for refusing a value is printed as it is. Needs inventory.edit; recorded in the audit log. 

abr settings recycle-bin show 

Description: Show how many days a deleted backup chain stays in the recycle bin (keep_days), and who set it when. 

abr settings recycle-bin show [--output json] 

keep_days is 0 until an administrator sets it: abr backup delete then deletes the data at once, as before the recycle bin. Needs backup.view. API: GET /api/v1/system/recycle-bin. 

abr settings recycle-bin set 

Description: Set how many days a deleted backup chain stays in the recycle bin. 

abr settings recycle-bin set --keep-days <0-365> 

Examples: 
abr settings recycle-bin set --keep-days 14 
abr settings recycle-bin set --keep-days 0 

0 turns the recycle bin off: later deletes delete the data at once. Chains already in the recycle bin keep the purge date they got. A value outside 0-365 is refused (invalid_deleted_backups_settings). Needs system.recycle_bin (Administrator); recorded in the audit log. API: PUT /api/v1/system/recycle-bin {"keep_days": N}. 

abr settings history show 

Description: Show how long session history and audit records are kept: the limits in force, marked (default) where they are the defaults, and for sessions, audit records and login sessions the records kept now, the oldest one, the last clean-up and how many records it removed. 

abr settings history show [--output json] 

Until an Administrator changes them the defaults apply: sessions 90 days or 10,000 sessions, audit records 365 days or 500,000 records; off means the limit is turned off. Login sessions are kept until they expire. --output json prints the server's payload: session_days, session_count, audit_days, audit_count, defaults, is_default (true while the defaults apply because no limit is set), updated_at, updated_by, sweep_interval_seconds, last_sweep_at, and collections with records, oldest_at, last_sweep_at and last_removed (and last_cutoff for audit) per kind. Needs system.view. API: GET /api/v1/system/history. 

abr settings history set 

Description: Change how long session history and audit records are kept. 

abr settings history set [--sessions-keep-days <days>] [--sessions-keep-count <n>] [--audit-keep-days <days>] [--audit-keep-count <n>] [--defaults] [--dry-run] [--yes] 

Examples: 
abr settings history show 
abr settings history set --sessions-keep-days 30 --dry-run 
abr settings history set --audit-keep-days 0 --audit-keep-count 0 --yes 
abr settings history set --defaults 

A session or audit record is removed when it breaks either limit of its kind; 0 turns a limit off. --sessions-keep-days takes 0 or 7-3650 and --sessions-keep-count 0 or 1,000-100,000, and one of the two must stay on, or the history of sessions would grow without end. --audit-keep-days takes 0 or 30-3650 and --audit-keep-count 0 or 10,000-10,000,000; both 0 keeps the audit log for good. Options left out keep their value; at least one is needed (invalid_argument otherwise). --defaults goes back to all the defaults and is given alone. Sessions still needed stay whatever the limits (see abr session list). 

Before it saves, the command asks the server how many records the new limits delete now; when that is any, it asks first, for example "1,240 sessions and 35,000 audit records will be deleted now. Continue? [y/N]". --yes skips the question; without a terminal to ask on, the command changes nothing and exits 2 (confirmation_required) unless --yes is given. Once saved, the server removes those records at once, and the command prints the limits and says how many sessions and audit records are being deleted. --dry-run only prints those counts, expired login sessions included, and changes nothing. A value out of range is refused with the server's message, which names the allowed range (invalid_history_settings, exit code 2). Needs system.history (Administrator); a role without it gets permission_denied (exit code 7). Each change, a dry run included, is recorded in the audit log with the old and the new values. API: PUT /api/v1/system/history {"session_days": N, "session_count": N, "audit_days": N, "audit_count": N} or {"use_defaults": true}; ?dry_run=true reports to_remove and saves nothing. 

abr system version 

Description: Show the installed product version. 

abr system version 

abr system health 

Description: Show component health status. 

abr system health [--output json] 

The clock component reads jump_detected while retention is blocked by a forward clock jump (see abr system clock); that degrades the status and the command exits 4. 

abr system clock show 

Description: Show the server time, the last time it was known to be right, and whether retention is blocked by a forward clock jump. 

abr system clock show [--output json] 

The server writes its time to the catalog every 5 minutes. A jump of more than BACKUPSERVER_CLOCK_JUMP_HOURS (24 by default) blocks retention: one seen while the server runs (the wall clock against its monotonic clock), or a gap between the last time written and the next start - the server was off that long or its clock was moved. The block survives a restart. The command exits 4 while it is blocked. 

abr system clock confirm 

Description: Confirm the current server time is right, so retention deletes expired restore points again on its next pass. Administrator only; it is recorded in the audit log. 

abr system clock confirm 

Check the time first: a restore point removed on a wrong clock cannot be brought back. On the AltaStor Appliance the item Reset time shift protection in Host configuration of its console does the same, without a user of the server; the audit log names it altastor (local console). 

abr system export 

Description: Create an encrypted portable snapshot of server`s state (backups, repositories, inventories, jobs, settings), in a file or in a repository.

abr system export (--file <path> | --repo <name> | --repo-id <id>) 

Examples: 
abr system export --file /tmp/test.adrx
abr system export --repo "SMB-Main"

With --output json it answers one JSON object: file and size_bytes for --file, or config_backup (the repository, location, size and what the repository keeps) for --repo, with counts, configuration_keys and warnings; the reminder about the passphrase goes to stderr.

With --repo or --repo-id the server stores the archive in its own folder of the repository through the disk tool, as the metadata object .abr-catalog/<server ID>/config-<UTC time>, beside those before it: the newest 14 made with this command are kept, and those of jobs and of other servers are left alone. The object is JSON: the time, the server's ID and host name, the job, the product version and the counts in plain text, and the archive encrypted as with --file. In an S3 repository with Object Lock it is held for the repository's retention, as its backups are; one the bucket does not lock fails the export (502 config_backup_not_locked), and the answer's object_lock says until when it is held. abr job create-config-backup does the same on a schedule. API: POST /api/v1/system/catalog-snapshot with {"password", "repo"}; the answer holds config_backup instead of archive_base64.

The passphrase comes from ABR_EXPORT_PASSWORD, or is asked for interactively, and must be at least 8 characters - the same minimum the product enforces for user passwords. It is the only thing protecting the credentials and server settings inside the archive, and it cannot be recovered. A shorter one is refused before anything is written. 

abr system import 

Description: Restore DB catalog + configuration from a previously exported system archive, a file or a configuration backup of a repository.

abr system import (--file <path> | --repo <name> | --repo-id <id> [--previous | --backup <name>] [--from-server <server>]) 

Examples: 
abr system import --file /tmp/test.adrx
abr system import --repo "SMB-Main"
abr system import --repo "SMB-Main" --previous
abr system import --repo "SMB-Main" --from-server abr-01

With --repo or --repo-id it imports the newest configuration backup of the server, with --previous the one before it, or with --backup the one of that name (abr system config-backups lists them). The server is this one when it has written one there. A server that holds no restore point, as a new one that replaces a lost server, takes the one of the only other server; in any other case the command is refused (409 config_backup_server_needed, which names the servers, their IDs and their newest) until --from-server names the server by its ID or host name, because the server goes on as the one that wrote the backup. An archive of another server than the one whose folder holds it is refused (422 invalid_config_backup). On a server whose catalog was lost, add the repository first (abr repo add); after the import its record gives way to the restored record of the same location, unless restore points or jobs already use it. The import also gives the server the server ID of the catalog it restores. A session the archive holds as queued, running or stopping, as one does when the export was taken during a backup, never comes back as running: when this server has the session it is left as the server has it, and otherwise it is recorded as ended, with a message that says so: failed, canceled when it had not started, stopped when it was being stopped, and completed when it is the config-backup session that wrote the configuration backup being imported. The import names both kinds of session. A session it recorded as ended is not retried, and nothing it wrote is removed; deleting its chain later removes what it left. API: POST /api/v1/system/catalog-restore with {"password", "repo", "which", "from_server"}, which being current, previous or a name.

abr system config-backups 

Description: List the configuration backups a repository holds, of every server that wrote some: when and by which server each was written, its product version, size and what it holds. COPY marks the ones that abr system import takes when no server is named, current and previous; they come first. The name ends with the ID of the job that made it. No password is needed. --output json has servers as well, each with its ID, host name, how many it has there and the newest. 

abr system config-backups (--repo <name> | --repo-id <id>) 

Example: 
abr system config-backups --repo "SMB-Main"

The server configuration in the archive is not applied: it is written next to the archive as <archive>-default.env, readable only by its owner (when that name is taken, <archive>-default-2.env and so on; an existing file is never overwritten), to review and merge into /etc/altastor-backup/server.conf by hand. Secret settings, such as the bootstrap admin password, are not exported and are left there as comments.

abr system get-support-bundle 

Description: Collect logs, sanitized configuration, and system info into a local ZIP for troubleshooting. Passwords/secrets are redacted.

abr system get-support-bundle [--file <path>] 

Example: 
abr system get-support-bundle --file /tmp/support-bundle.zip

Bundle contents:
logs: logs/server/server.log, logs/cli/cli.log, logs/mongodb/mongod.log
VDDK logs: the whole /var/log/altastor-backup/vddk with its subdirectories, under logs/vddk/ (logs/vddk/vixDiskLib-<pid>.log for VMware VDDK, logs/vddk/openvddk-<user>/openvddk-<pid>.log for LibreVDDK, and the temporary files the VDDK keeps there); a missing directory is named in manifest.json warnings, an empty one is not
config: server.conf, mongod.conf
dumps: logs/server/server.log.fault (if server crashed)
catalog (from DB, as JSON): sessions.json (200 most recent), jobs.json, repositories.json, inventories.json, restore-points.json, health.json
system-info.json (OS/host/CPU/RAM/disk)
manifest.json (file list + warnings)

Anything missing is skipped and the reason is recorded in manifest.json warnings.

--- END OF SPECIFICATION v4.1 --- 
