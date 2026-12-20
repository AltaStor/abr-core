# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# Checks a staged host bundle and moves it into place under its SHA-256 name.
# A complete bundle already there (another run put it there first) is kept and
# the staging folder dropped; an incomplete one is replaced.
# A new bundle is the moment to remove the folders of builds that were not used for a long time.
$staging = [string]$AbrArgs.staging
$folder = [string]$AbrArgs.folder
function Test-AbrBundle([string]$Dir) {
    return Test-AbrBundleComplete (Get-AbrBundleState $Dir @($AbrArgs.expected))
}
if (-not (Test-AbrBundle $staging)) {
    try { Remove-AbrTree $staging } catch { }
    throw "ABR_BUNDLE_MISMATCH: the files uploaded to $staging do not match their SHA-256"
}
if (Test-AbrBundle $folder) {
    Remove-AbrTree $staging
    [pscustomobject]@{ status = 'present'; folder = $folder }
    return
}
if (Test-Path -LiteralPath $folder) {
    $stale = "$folder.stale-" + [guid]::NewGuid().ToString('N').Substring(0, 8)
    Rename-Item -LiteralPath $folder -NewName (Split-Path -Path $stale -Leaf)
    try { Remove-AbrTree $stale } catch { }
}
try {
    Move-Item -LiteralPath $staging -Destination $folder
} catch {
    if (-not (Test-AbrBundle $folder)) { throw }
    Remove-AbrTree $staging
    [pscustomobject]@{ status = 'present'; folder = $folder }
    return
}
Set-AbrBundleUsed $folder
$removed = @(Remove-AbrUnusedBundles (Split-Path -Path $folder -Parent) $folder ([int]$AbrArgs.keep_days))
[pscustomobject]@{ status = 'deployed'; folder = $folder; removed = $removed }
