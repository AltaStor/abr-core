# Task Processing Flow

This document explains how a task moves through the system from creation to completion.

The goal is to make the flow understandable even for someone who is still getting comfortable with background workers, polling, and asynchronous processing.

## Big Picture

The task mechanism is split into four parts:

1. API layer
   Receives requests such as "create task".
2. Storage layer
   Saves the task and its current state such as `queued`, `running`, or `completed`.
3. Poller and worker pool
   Repeatedly checks storage for queued tasks and assigns them to free workers.
4. Executor and mock worker logic
   Performs the actual mock backup or restore work and reports progress.

The most important architectural idea is this:

- Creating a task does not execute it immediately.
- Creating a task only stores it as `queued`.
- A background poller later discovers that queued task.
- A free worker thread takes the task and executes it.
- Progress is written back to storage while the task is still running.

## 1. Server Startup

The application starts in [backup_server.py](/path/to/backup-server/python/srv/backup_server.py).

The method `lifespan()` prepares the application runtime.

It does the following:

- loads hypervisors into memory
- loads jobs into memory
- loads tasks into memory
- loads discovered resources into memory
- creates the task pool
- starts the task pool

Important lines:

- [backup_server.py](/path/to/backup-server/python/srv/backup_server.py#L20)
- [backup_server.py](/path/to/backup-server/python/srv/backup_server.py#L31)

You can think of this as opening the workshop in the morning:

- existing records are loaded
- workers arrive
- dispatcher starts watching the queue

## 2. Creating a Task

Task creation happens in [tasks.py](/path/to/backup-server/python/srv/api/tasks.py).

The main method is:

- `create_task()` at [tasks.py](/path/to/backup-server/python/srv/api/tasks.py#L12)

When the API receives `POST /task`, this method:

- verifies the hypervisor exists
- verifies the job exists, if one was provided
- verifies the referenced resource was discovered already
- creates a task record
- sets `status` to `queued`
- stores the task using `persist_task()`

Important detail:

- this method does not execute the task directly
- it only records the task as work waiting to be done

This is like writing a work ticket and placing it into the inbox.

## 3. Persisting Task State

Task persistence is handled in [mongo_db_wrapper.py](/path/to/backup-server/python/srv/core/mongo_db_wrapper.py).

Important methods:

- `persist_task()` at [mongo_db_wrapper.py](/path/to/backup-server/python/srv/core/mongo_db_wrapper.py#L115)
- `load_queued_tasks()` at [mongo_db_wrapper.py](/path/to/backup-server/python/srv/core/mongo_db_wrapper.py#L123)
- `claim_task()` at [mongo_db_wrapper.py](/path/to/backup-server/python/srv/core/mongo_db_wrapper.py#L147)

### `persist_task()`

This method:

- normalizes the task record
- writes it to MongoDB if database persistence is enabled
- saves it in the in-memory `TASKS` catalog, or lets it go from there when the session has ended, see
  [What stays in memory](#what-stays-in-memory)

### `load_queued_tasks()`

This method:

- finds tasks that are still waiting with status `queued`
- returns them in creation order

### `claim_task()`

This method:

- changes a task from `queued` to `running`
- prevents the same task from being taken twice

This is one of the most important safety points in the design.

Without claiming, two workers might accidentally pick the same task.

A stop of a session takes the same lock as `claim_task()`, so a session is either stopped in the queue or it runs and is
asked to stop, never both.

### What stays in memory

`TASKS` is a `TaskCatalog` ([task_catalog.py](/path/to/backup-server/python/srv/core/task_catalog.py)). With a database
it holds:

- whole, with their logs: the sessions that have not ended, those that left something to take back (an access lock, a
  snapshot or checkpoint, data in the repository, an unfinished in-place restore or replica switch), and those whose
  end could not be saved because the database was away
- without their logs: the newest 1,000 ended sessions and the newest one of each job, VM and type

Every other session is only in the database. `TASKS[id]`, `TASKS.get(id)` and `id in TASKS` read it from there, with its
log, so they answer for every session, and fail when the database does not answer. A loop over `TASKS` sees only the
whole ones: use it for what concerns open sessions and leftovers. Code that needs ended sessions asks
[task_history.py](/path/to/backup-server/python/srv/core/task_history.py), which finds them in the database by an
indexed query and takes a record the memory holds in place of the stored one.

The session list, its filters and the export read the database page by page. While the database does not answer, the
session list shows the sessions in memory, the runs of a job and their notifications go on from memory, and an older
session is answered with the database error, not as missing. A backup on Proxmox VE that cannot look up the earlier
sessions of its VM backs every disk up in full.

Without a database all sessions stay in memory, with their logs.

### Records are replaced, not changed

A record that is stored in memory is never changed in place. Whoever changes a task makes a new record from the stored
one and stores it, and holds `TASK_LOCK` in the meantime.

So a record somebody holds stays as it was, and can be read without a lock. The export of the catalog relies on it: it
takes the records as they are at one moment, without copying them, and writes the archive while sessions go on.

### `save_progress()`

A running task reports progress about once a second. Its update is not saved with `persist_task()`, which writes the
whole record. This method:

- compares the record with the one the database holds, which the server remembers for each running task
- writes only the changed fields, and adds new log lines and warnings to the stored lists
- does it after `TASK_LOCK` is released, so while the database is slow or away the other tasks go on

A lock of the task's own keeps its writes in order. When a write fails, nobody knows whether it arrived. The next one
then writes all fields and names how long the stored lists should be, so no line is lost or added twice. If the lists
have another length, or the task is not in the database, the whole record is written.

## 4. MongoDB Support

If MongoDB is enabled, the lower-level database logic is in [db_manager.py](/path/to/backup-server/python/srv/db/db_manager.py).

Important methods:

- `get_queued_tasks()` at [db_manager.py](/path/to/backup-server/python/srv/db/db_manager.py#L108)
- `claim_task()` at [db_manager.py](/path/to/backup-server/python/srv/db/db_manager.py#L117)

The database `claim_task()` method only succeeds if the task is still `queued`.

This means only one worker can claim it successfully.

That makes the polling model safe even when the dispatcher checks frequently.

## 5. Poller and Worker Pool

The orchestration logic is in [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py).

The main class is:

- `TaskProcessPool` at [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L10)

Despite the name, the current implementation uses a `ThreadPoolExecutor`.

That means:

- one process
- multiple worker threads

### `start()`

At [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L28)

This method:

- creates the worker thread pool
- starts a background poller thread

### `_poll_loop()`

At [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L55)

This loop runs continuously:

- check whether workers are free
- if workers are free, check for queued tasks
- dispatch queued tasks to available workers
- sleep briefly
- repeat

This is like a dispatcher standing beside the queue and repeatedly asking:

- "Which workers are free?"
- "Is there work waiting?"

When the catalog database cannot be reached, the loop logs one line, "The task pool cannot read the queued tasks: the catalog database is unreachable (...)", and nothing more while the outage lasts; queued tasks wait. The database layer announces the outage once as well, and the database calls that fail during it are logged only at debug level; it logs when the database answers again, and a later outage is logged once more. Any other error in the loop is logged with its traceback every time, as before.

### `_dispatch_available_work()`

At [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L61)

This method:

- calculates available worker slots
- loads queued tasks up to that limit
- claims each task
- submits each claimed task to a worker

Example:

- worker count is 4
- 6 tasks are queued
- 4 tasks start running
- 2 tasks remain queued

That is exactly the behavior shown in the test output.

### `_submit_claimed_task()`

At [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L78)

This method sends the task to a worker thread by calling `run_task(...)`.

It also passes a progress callback so the worker can report live updates while it runs.

### `_report_progress()`

At [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L93)

When the worker reports progress, this method:

- keeps the task status as `running`
- merges the progress data into the task result
- updates the timestamp
- saves what changed with `save_progress()`

This is why the CLI and tests can show:

- stage name
- progress percentage
- process id
- thread id
- thread name
- progress message

### `_complete_task()`

At [task_pool.py](/path/to/backup-server/python/srv/core/task_pool.py#L105)

When the worker finishes:

- final result is collected
- task becomes `completed` or `failed`
- final result is stored
- the restore point of a backup is recorded, and retention and Object Lock run

This closes the task lifecycle.

Retention can wait minutes for a slow storage, so it runs without the lock of the tasks: other tasks go on, report their
progress and can be stopped. The worker and the VM of the backup stay taken until it ends, so the next backup of that VM
starts after retention. What retention had to say is added to the task before its notification is sent.

### `stop_with_server()`

A stop or restart of the server also stops the sessions that run:

1. No queued task starts any more. Queued tasks stay queued and run after the next start.
2. Each running session is asked to stop, as a user would do it, and its log says that the server is being stopped.
3. The server waits up to `ABR_STOP_SESSIONS_SECONDS` (60) for them to clean up, such as to remove the snapshot of the VM
   and the unfinished files in the repository.
4. A session that ended so is `failed`, with "The server was stopped while this session ran" and the failure kind
   `server_stopped`. It is not `stopped`, so the retries of its job take a backup up again after the next start.

A session that still runs then is left as it is, and the next start ends it and cleans up after it, as after a crash. A
session that follows a Proxmox VE task is not asked to stop: the task runs on at the node, and the next start follows it
again.

Before the next start removes what a backup session left in the repository, it reads the session's folder there
(`finished_sessions.py`). A folder that holds the session's manifest and every disk backup the manifest names holds a
finished backup: the manifest is written last, once all disks are stored. The start then removes nothing, registers the
restore point from the manifest, as a rebuild of the repository does, and completes the session. The catalog holds such
a session as running when the server stopped between the manifest and the registration of the restore point, and when
the server was restored from a snapshot or an image backup taken during the backup (see
[ServerStateRecovery.md](ServerStateRecovery.md#a-server-restored-from-a-snapshot-or-an-image-backup)). A folder without
a manifest, or without a disk backup the manifest names, holds an unfinished backup and is removed. When the repository
cannot be read, nothing is removed, and the session says that its backup could not be checked.

Verifications run outside the pool, so the server asks them itself (`RUNNING_CHECKS` in `chain_verify.py`) and waits for
them within the same time. The disk tools of a verify session end at once, the session is `failed` in the same way, and
the verify run of a job is `stopped` and does not go on with its next VM. A check of a whole repository has no session:
it ends without a verdict, and the repository keeps its last one.

At the end the server ends the messages that Apprise is sending, so that no file with their address stays behind. They
go out after the next start.

systemd must give the server more time than that before it kills it: `TimeoutStopSec` of
`altastor-backup-server.service` is 90 seconds. With `KillMode=mixed` only the server gets the signal to stop, and not
the disk tools it runs, which it stops itself.

## 6. Executing the Task

Execution routing is handled in [task_executor.py](/path/to/backup-server/python/srv/core/task_executor.py).

Main method:

- `run_task()` at [task_executor.py](/path/to/backup-server/python/srv/core/task_executor.py#L16)

This method:

- checks the task snapshot is executable
- detects whether this is a backup or restore task
- routes the task into the mock worker logic
- adds final metadata such as `finished_at`
- returns the completion result

You can think of this layer as a foreman:

- it does not do the heavy work itself
- it decides which execution path should handle the task

## 7. Mock Backup and Restore Logic

The actual mock work is implemented in [mock_backup_emulator.py](/path/to/backup-server/python/srv/services/mock_backup_emulator.py).

Main class:

- `MockBackupEmulator` at [mock_backup_emulator.py](/path/to/backup-server/python/srv/services/mock_backup_emulator.py#L9)

Main methods:

- `backup()` at [mock_backup_emulator.py](/path/to/backup-server/python/srv/services/mock_backup_emulator.py#L18)
- `restore()` at [mock_backup_emulator.py](/path/to/backup-server/python/srv/services/mock_backup_emulator.py#L25)
- `_run()` at [mock_backup_emulator.py](/path/to/backup-server/python/srv/services/mock_backup_emulator.py#L32)

### `_run()`

This method:

- decides how long the mock work will take
- reads the current process id
- reads the current thread id and thread name
- builds a sequence of work stages
- reports progress at each stage
- sleeps between stages to simulate real work
- returns the final completion result

For backup tasks the stages are:

- prepare
- snapshot
- transfer
- verify
- finalize

For restore tasks the stages are:

- prepare
- fetch
- apply
- verify
- finalize

This makes the task look and behave like a real long-running operation instead of just sleeping silently.

## 8. CLI Progress Watching

The CLI polling logic is in [main.py](/path/to/backup-server/python/cli/main.py).

Important method:

- `watch_task()` at [main.py](/path/to/backup-server/python/cli/main.py#L290)

This method:

- polls `GET /tasks/{task_id}`
- compares the current response with the previous response
- prints whenever task result data changes
- exits when the task reaches `completed` or `failed`

So the CLI does not push progress.

It simply keeps asking storage for the latest task record and prints new changes.

## 9. What Parallel Execution Means Here

At the moment, tasks are executed in parallel by threads, not by separate processes.

That means:

- all concurrent tasks share the same process id
- concurrent tasks have different thread ids and thread names

This is why the verbose trace shows:

- same `worker_pid`
- different `task-worker_0`, `task-worker_1`, `task-worker_2`, `task-worker_3`

So yes, the tasks are running in parallel, but inside one process.

A simple analogy:

- one office building = one process
- several employees at different desks = worker threads
- dispatcher gives each free employee the next work ticket

## 10. End-to-End Lifecycle Summary

From start to finish, the flow looks like this:

1. client sends `POST /task`
2. `create_task()` validates and creates a queued task
3. `persist_task()` saves it
4. poller loop wakes up
5. poller asks how many worker slots are free
6. poller loads queued tasks
7. poller claims tasks safely
8. poller submits claimed tasks to worker threads
9. `run_task()` routes the task to backup or restore logic
10. `MockBackupEmulator` reports progress stage by stage
11. `_report_progress()` writes progress back into task storage
12. worker finishes execution
13. `_complete_task()` marks the task as completed
14. CLI or tests read the updated task and display the result

## 11. Why This Separation Is Useful

The architecture is easier to understand because responsibilities are separated clearly:

- API accepts work
- storage remembers work state
- poller dispatches work
- workers execute work
- CLI observes work

That separation makes the system:

- easier to debug
- easier to test
- easier to extend later

For example, later you could:

- replace the mock emulator with a real backup implementation
- switch from threads to processes
- keep the same task creation API
- keep the same queue and polling model

## 12. Practical Mental Model

If you want one simple picture in your mind, use this:

`Client -> API -> Storage(queue) -> Poller -> Worker -> Storage(result) -> CLI/Test output`

That is the full task processing story in one line.
