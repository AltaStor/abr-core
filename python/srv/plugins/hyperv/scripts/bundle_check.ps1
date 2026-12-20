# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# Closes the work folder to every account but the administrators.
# Then tells whether a host bundle folder holds exactly the expected files, each with its SHA-256.
# A complete bundle gets the time of this run, which shows later that the folder is still in use.
$folder = [string]$AbrArgs.folder
$work = Protect-AbrWorkFolder ([string]$AbrArgs.work_folder)
if ($work.unsafe.Count) {
    [pscustomobject]@{ unsafe = @($work.unsafe); repaired = @($work.repaired); removed = @($work.removed) }
    return
}
$state = Get-AbrBundleState $folder @($AbrArgs.expected)
$complete = Test-AbrBundleComplete $state
if ($complete) { Set-AbrBundleUsed $folder }
[pscustomobject]@{
    unsafe = @()
    repaired = @($work.repaired)
    removed = @($work.removed)
    exists = [bool]$state.exists
    complete = $complete
    mismatched = @($state.mismatched)
    unexpected = @($state.unexpected)
    foreign = @($state.foreign)
}
