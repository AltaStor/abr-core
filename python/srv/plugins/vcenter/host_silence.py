# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)


class HostSilence:
    """Whether a vCenter or ESXi host left a request of this session unanswered.

    The connections of one session share it: after a lost answer each further request waits only for the short limit,
    so that the cleanup of the session ends soon. A sign-in or a keepalive that the host answers clears it.
    """

    def __init__(self) -> None:
        self.noted = False
