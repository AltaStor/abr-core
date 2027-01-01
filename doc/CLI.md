# AltaStor CLI

The supported AltaStor Backup & Replication CLI is `abr`.

Use [AltaStorCLI.md](./AltaStorCLI.md) as the command reference. The public
command tree follows ABR CLI v4.1:

```text
abr
  auth
  user
  role
  audit
  repo
  inventory
  job
  session
  backup
  restore
  notification
  settings
  system
```

Global options:

```bash
abr [--output table|json] [--log-level debug|info|warn|error] <command>
```

Important notes:

- Every `/api/v1` call requires a session: run `abr auth login` first (see
  [AltaStorCLI.md](./AltaStorCLI.md#authentication-commands)).
- Every command needs its function to be allowed by the signed-in user's role
  (its `--help` names it); a denied command exits with code 7. See
  [RBAC.md](./RBAC.md).
- After `abr inventory add`, run `abr inventory rescan` before using VM names
  in `abr job create`.
- Old sessions and audit records are removed by the limits `abr settings history show|set`
  shows and changes.
- `abr restore files` browses a restore point's files and downloads them without
  restoring the VM; see [FileLevelRestore.md](./FileLevelRestore.md).
- `abr restore start --convert --dry-run` reports what a restore to another platform would do; see
  [CrossPlatformRestore.md](./CrossPlatformRestore.md).
- `abr job start --full` is the canonical full-backup flag.
  `--force-full` remains accepted as a compatibility alias.

Pre-v4.1 command examples are obsolete.

## Agent skill

The CLI package ships an agent skill, `abr-cli`, in the Agent Skills format: a folder with `SKILL.md` and a reference
of the read commands. It teaches an AI agent that runs shell commands, such as Claude Code, to answer questions about
the server with `abr --output json`: how the jobs did, why a run failed, when a VM was last backed up, how full the
repositories are, whether the hypervisors answer, and who did what. The agent:

- runs read commands only, within the signed-in user's role;
- starts a job, a verification or a rescan only when the user asks, after showing the command;
- never restores, stops, deletes or changes anything, and gives the user the command instead;
- never handles a password: the user signs in with `abr auth login` in their own terminal.

Install it for one user of Claude Code:

```bash
mkdir -p ~/.claude/skills && cp -r /opt/altastor-backup/python/cli/agent_skills/abr-cli ~/.claude/skills/
```

or into a project's `.claude/skills` folder. Other agents take the folder into their own skills folder. What the
commands return goes to the model provider of the agent: the names of VMs, hosts, jobs and repositories, and log
lines; never a password or a key, which the server does not return. A user whose role reads less gives the agent
less to read.
