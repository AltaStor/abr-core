# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The change of a guest for another platform.

The worker runs these modules with the system Python, apart from abr-core's packages and virtual environment. They need
only the standard library, Debian's python3-guestfs and the worker of file-level restores.
"""
