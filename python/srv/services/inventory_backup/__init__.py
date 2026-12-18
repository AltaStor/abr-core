# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Inventory backups: the configuration of a hypervisor or cluster, kept in the repositories next to the VM backups.

The package knows no hypervisor.
A provider, one for each platform, collects the configuration and writes the restore guide.
The rest is shared: the key container, the archive, the envelope, storage, reading and extraction.
"""
