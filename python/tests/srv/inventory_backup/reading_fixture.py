# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Inventory backups to read: two file repositories, a Proxmox VE inventory of stand-in nodes, and a job that runs on
them, with the disk tool's metadata calls going to the repositories' folders."""

from __future__ import annotations

import itertools
import shutil
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import MetadataNotFound
from python.srv.core.task_executor import run_task
from python.srv.plugins.pve import config_provider
from python.srv.plugins.pve.pve import PveNode
from python.srv.services import server_identity
from python.srv.services.engine import job_create, job_start, system_info
from python.srv.services.inventory_backup import job, reading, sealing, service, store
from python.tests.srv.inventory_backup.test_job import FolderStorage
from python.tests.srv.pve.fake_collect import StandInCluster

PASSWORD = "correct horse battery staple"


class InventoryBackupFixture:
    """A mixin for a TestCase; install() in setUp, after the case's own setUp."""

    def install(self) -> None:
        for table in (BACKUPS, JOBS, REPOSITORIES, TASKS, HYPERVISORS):
            table.clear()
            self.addCleanup(table.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for repository_id, name in (("r1", "Main"), ("r2", "Offsite")):
            (self.root / repository_id).mkdir()
            REPOSITORIES[repository_id] = {
                "id": repository_id,
                "name": name,
                "type": "local",
                "path": str(self.root / repository_id),
            }
        HYPERVISORS["pve-1"] = {"id": "pve-1", "name": "lab cluster", "type": "proxmox-ve", "status": "online"}
        JOBS["b1"] = {"id": "b1", "name": "Lab VMs", "job_type": "backup", "inventory_id": "pve-1", "repo_id": "r1"}
        self.storage = FolderStorage()
        self.enterContext(patch.object(store, "save_metadata", self.storage.save))
        self.enterContext(patch.object(store, "list_repository_names", self.storage.names))
        self.enterContext(patch.object(store, "remove_disk_tool_backup", self.storage.remove))
        self.enterContext(patch.object(reading, "load_metadata_to_file", self.load))
        self.cluster = StandInCluster()
        self.addCleanup(self.cluster.cleanup)
        self.enterContext(patch.object(PveNode, "from_record", lambda record: self.cluster))
        self.enterContext(patch.object(config_provider, "ensure_helper", return_value={}))
        self.enterContext(patch.object(config_provider, "package_path", return_value=None))
        self.enterContext(patch.object(server_identity, "server_id", return_value="server-1"))
        self.enterContext(patch.object(system_info, "product_version", return_value="1.4.0"))
        original = sealing.make_slots
        self.enterContext(
            patch.object(
                service.sealing,
                "make_slots",
                lambda *args, **options: original(*args, **{**options, "iterations": 1000}),
            )
        )
        # One run a day, so that every run gets an object of its own
        days = (f"2026-12-{day:02d}T02:00:00Z" for day in itertools.count(10))
        self.enterContext(patch.object(job, "_object_time", side_effect=lambda: next(days)))
        jobs = (f"cfg-{number}" for number in itertools.count(1))
        self.enterContext(patch.object(job_create, "uuid4", side_effect=lambda: next(jobs)))
        self.loads: list[str] = []
        reading.forget_envelopes()
        self.addCleanup(reading.forget_envelopes)

    def load(self, repository: dict[str, Any], abr_path: str | None, name: str, target: Path, **_: Any) -> None:
        self.loads.append(name)
        source = Path(abr_path) / f"{name}.abrm"
        if not source.exists():
            raise MetadataNotFound(f"no metadata called {name}")
        shutil.copyfile(source, target)

    def create_job(self, **body: Any) -> dict[str, Any]:
        payload = {"name": "Lab config", "inventory": "lab cluster", "repos": ["Main", "Offsite"], "password": PASSWORD}
        payload.update(body)
        return job_create.create_inventory_backup_job(payload)

    def run_job(self, job_id: str) -> dict[str, Any]:
        job_start.start_job_record(job_id)
        task = next(task for task in TASKS.values() if task.get("job_id") == job_id and task["status"] == "queued")
        finished = run_task(dict(task))
        TASKS[task["id"]] = {**task, "status": finished["status"]}
        return finished

    def change_cluster(self, **files: bytes | None) -> None:
        """Change files of /etc/pve (None removes one) and the corosync key, as the nodes answer from now on."""
        for path, content in files.items():
            if path == "authkey":
                self.cluster.corosync["authkey"] = content
            elif content is None:
                self.cluster.pve_files.pop(path, None)
            else:
                self.cluster.pve_files[path] = content
        for name, node in self.cluster.nodes.items():
            node.answers["cluster"] = self.cluster.cluster_stream(name)

    def stored(self, repository_id: str) -> list[str]:
        return sorted(path.stem for path in (self.root / repository_id / ".abr-inventory").glob("abr-inventory-*.abrm"))
