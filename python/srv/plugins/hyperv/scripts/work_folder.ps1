# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# The work folder holds the tool and the scripts that run as the inventory account.
# So only administrators may change it, or anything above it that could replace it.

$AbrSystemSid = 'S-1-5-18'
$AbrAdministratorsSid = 'S-1-5-32-544'
$AbrTrustedInstallerSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$AbrTrustedSids = @(
    $AbrSystemSid, $AbrAdministratorsSid, $AbrTrustedInstallerSid,
    [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
)
# Rights that let an account add, change or remove what is in a folder.
$AbrChangeRights = [Security.AccessControl.FileSystemRights]'Write, Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership'
# Rights that let an account replace a folder's child with another one.
$AbrReplaceRights = [Security.AccessControl.FileSystemRights]'Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership'
$AbrReplaceChildRights = [Security.AccessControl.FileSystemRights]'DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership'
# Generic write and generic all, as an access rule may carry them unmapped.
$AbrGenericChange = 0x50000000

function Get-AbrAccountName([string]$Sid) {
    try { return (New-Object Security.Principal.SecurityIdentifier $Sid).Translate([Security.Principal.NTAccount]).Value }
    catch { return $Sid }
}

function Test-AbrLink($Item) {
    return [bool]($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)
}

function Get-AbrSecurity([string]$Path) {
    return (Get-Item -LiteralPath $Path -Force).GetAccessControl('Owner, Access')
}

function Get-AbrOwnerSid($Item) {
    return $Item.GetAccessControl('Owner').GetOwner([Security.Principal.SecurityIdentifier]).Value
}

# The accounts other than administrators that an access list gives any of the rights to.
# Rules that only pass on to children do not count for the folder itself.
function Get-AbrOtherHolders($Security, [Security.AccessControl.FileSystemRights]$Rights) {
    $holders = @()
    foreach ($rule in $Security.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne 'Allow') { continue }
        if ($AbrTrustedSids -contains $rule.IdentityReference.Value) { continue }
        if ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) { continue }
        $granted = [int]$rule.FileSystemRights
        if (($granted -band [int]$Rights) -or ($granted -band $AbrGenericChange)) {
            $holders += Get-AbrAccountName $rule.IdentityReference.Value
        }
    }
    return ,@($holders | Select-Object -Unique)
}

# Every file and folder below a folder.
# A link or junction is listed but never entered, since it may lead anywhere.
function Get-AbrTree([string]$Root) {
    $pending = New-Object System.Collections.Stack
    $pending.Push((New-Object IO.DirectoryInfo $Root))
    while ($pending.Count) {
        foreach ($entry in $pending.Pop().GetFileSystemInfos()) {
            $entry
            if (($entry -is [IO.DirectoryInfo]) -and -not (Test-AbrLink $entry)) { $pending.Push($entry) }
        }
    }
}

# Removes a folder with all that is in it.
# A link or junction is removed itself, and what it points to is left alone.
function Remove-AbrTree([string]$Path) {
    $root = New-Object IO.DirectoryInfo $Path
    if (-not $root.Exists) {
        if ([IO.File]::Exists($Path)) { [IO.File]::Delete($Path) }
        return
    }
    if (Test-AbrLink $root) { $root.Delete(); return }
    foreach ($entry in $root.GetFileSystemInfos()) {
        if ($entry -is [IO.DirectoryInfo]) { Remove-AbrTree $entry.FullName; continue }
        if (($entry.Attributes -band [IO.FileAttributes]::ReadOnly) -and -not (Test-AbrLink $entry)) {
            $entry.Attributes = [IO.FileAttributes]::Normal
        }
        $entry.Delete()
    }
    $root.Delete()
}

# Gives a folder to the administrators and leaves SYSTEM and them as the only accounts with access.
function Set-AbrSealed([string]$Path) {
    $sealed = New-Object Security.AccessControl.DirectorySecurity
    $sealed.SetAccessRuleProtection($true, $false)
    foreach ($sid in $AbrSystemSid, $AbrAdministratorsSid) {
        $sealed.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
            (New-Object Security.Principal.SecurityIdentifier $sid), 'FullControl',
            'ContainerInherit, ObjectInherit', 'None', 'Allow')))
    }
    $sealed.SetOwner((New-Object Security.Principal.SecurityIdentifier $AbrAdministratorsSid))
    try {
        [IO.Directory]::SetAccessControl($Path, $sealed)
    } catch {
        # An owner who shut the administrators out is overruled with their right to take ownership.
        $null = & takeown.exe /F $Path /A 2>&1
        [IO.Directory]::SetAccessControl($Path, $sealed)
    }
}

# What keeps a folder from being the administrators' alone, in words for a message.
function Get-AbrSealProblems([string]$Path) {
    $problems = @()
    $security = Get-AbrSecurity $Path
    $owner = $security.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($AbrTrustedSids -notcontains $owner) { $problems += "it was owned by $(Get-AbrAccountName $owner)" }
    if (-not $security.AreAccessRulesProtected) { $problems += 'it inherited its permissions' }
    $holders = Get-AbrOtherHolders $security $AbrChangeRights
    if ($holders.Count) { $problems += "$($holders -join ', ') could change what is in it" }
    return ,$problems
}

# Makes the work folder the administrators' alone and tells what had to be changed for it.
# It gives up, with the reason in 'unsafe', when a folder above lets another account replace the work folder.
function Protect-AbrWorkFolder([string]$Folder) {
    $state = [ordered]@{ unsafe = @(); repaired = @(); removed = @() }
    $work = New-Object IO.DirectoryInfo $Folder

    # A link in place of the folder, or of one above it, can be pointed elsewhere by whoever made it.
    # So nothing is created or changed through one.
    $above = @()
    for ($parent = $work.Parent; $parent; $parent = $parent.Parent) { $above += $parent }
    foreach ($item in @($work) + $above) {
        if ($item.Exists -and (Test-AbrLink $item)) { $state.unsafe += "$($item.FullName) is a link or a junction, not a folder" }
    }
    if ($state.unsafe.Count) { return $state }
    $created = -not $work.Exists
    if ($created) { $null = New-Item -ItemType Directory -Path $work.FullName -Force }

    foreach ($parent in $above) {
        $security = Get-AbrSecurity $parent.FullName
        $owner = $security.GetOwner([Security.Principal.SecurityIdentifier]).Value
        if ($AbrTrustedSids -notcontains $owner) {
            if ($parent.FullName -ne $work.Parent.FullName) {
                $state.unsafe += "$($parent.FullName) is owned by $(Get-AbrAccountName $owner), who can replace the folders in it"
                continue
            }
            # The folder right above is AltaStor's own, so it is given to the administrators.
            $security = New-Object Security.AccessControl.DirectorySecurity
            $security.SetOwner((New-Object Security.Principal.SecurityIdentifier $AbrAdministratorsSid))
            try { [IO.Directory]::SetAccessControl($parent.FullName, $security) }
            catch { $null = & takeown.exe /F $parent.FullName /A 2>&1 }
            $state.repaired += "$($parent.FullName) was owned by $(Get-AbrAccountName $owner) and now belongs to the administrators"
            $security = Get-AbrSecurity $parent.FullName
        }
        # The root of a volume cannot be renamed or removed, so only its children are at stake.
        $rights = $AbrReplaceRights
        if (-not $parent.Parent) { $rights = $AbrReplaceChildRights }
        $holders = Get-AbrOtherHolders $security $rights
        if ($holders.Count) {
            $state.unsafe += "$($holders -join ', ') can replace the folders in $($parent.FullName)"
        }
    }
    if ($state.unsafe.Count) { return $state }

    $problems = Get-AbrSealProblems $work.FullName
    if (-not $problems.Count) { return $state }
    Set-AbrSealed $work.FullName
    $left = Get-AbrSealProblems $work.FullName
    if ($left.Count) {
        $state.unsafe += "$($work.FullName) could not be closed to other accounts: $($left -join '; ')"
        return $state
    }
    if (-not $created) { $state.repaired += "$($work.FullName) was open to other accounts ($($problems -join '; ')) and is closed now" }

    # What other accounts put there while the folder was open is removed, and so is every link.
    foreach ($entry in @(Get-AbrTree $work.FullName)) {
        $entry.Refresh()
        if (-not $entry.Exists) { continue }
        $link = Test-AbrLink $entry
        if (-not $link -and ($AbrTrustedSids -contains (Get-AbrOwnerSid $entry))) { continue }
        try {
            if ($entry -is [IO.DirectoryInfo]) { Remove-AbrTree $entry.FullName } else { $entry.Delete() }
            $state.removed += $entry.FullName
        } catch {
            $state.unsafe += "$($entry.FullName), which is not the administrators', could not be removed: $($_.Exception.Message)"
        }
    }
    return $state
}

# Compares a folder with the files a bundle must hold, each with its SHA-256.
# Anything else in it, a link, or a file of another owner makes the folder one that must not be run from.
function Get-AbrBundleState([string]$Folder, $Expected) {
    $state = [ordered]@{ exists = $false; mismatched = @(); unexpected = @(); foreign = @() }
    $root = New-Object IO.DirectoryInfo $Folder
    if (-not $root.Exists) {
        $state.mismatched = @($Expected | ForEach-Object { [string]$_.name })
        return $state
    }
    $state.exists = $true
    if (Test-AbrLink $root) { $state.unexpected += '.'; return $state }
    if ($AbrTrustedSids -notcontains (Get-AbrOwnerSid $root)) { $state.foreign += '.' }

    $files = @{}
    $folders = @{}
    foreach ($file in @($Expected)) {
        $name = ([string]$file.name).ToLowerInvariant()
        $files[$name] = [string]$file.sha256
        for ($parent = Split-Path -Path $name -Parent; $parent; $parent = Split-Path -Path $parent -Parent) { $folders[$parent] = $true }
    }
    $seen = @{}
    $prefix = $root.FullName.TrimEnd('\').Length + 1
    foreach ($entry in @(Get-AbrTree $root.FullName)) {
        $relative = $entry.FullName.Substring($prefix)
        $name = $relative.ToLowerInvariant()
        $isFolder = $entry -is [IO.DirectoryInfo]
        if ((Test-AbrLink $entry) -or ($isFolder -and -not $folders.ContainsKey($name)) -or
            (-not $isFolder -and -not $files.ContainsKey($name))) {
            $state.unexpected += $relative
            continue
        }
        if ($AbrTrustedSids -notcontains (Get-AbrOwnerSid $entry)) { $state.foreign += $relative }
        if ($isFolder) { continue }
        $seen[$name] = $true
        if ((Get-FileHash -LiteralPath $entry.FullName -Algorithm SHA256).Hash -ne $files[$name]) { $state.mismatched += $relative }
    }
    foreach ($file in @($Expected)) {
        if (-not $seen.ContainsKey(([string]$file.name).ToLowerInvariant())) { $state.mismatched += [string]$file.name }
    }
    return $state
}

function Test-AbrBundleComplete($State) {
    return [bool]($State.exists -and -not ($State.mismatched.Count + $State.unexpected.Count + $State.foreign.Count))
}

# Marks a bundle folder as used now. Windows does not change a folder's time when its files are read.
function Set-AbrBundleUsed([string]$Folder) {
    [IO.Directory]::SetLastWriteTimeUtc($Folder, [DateTime]::UtcNow)
}

# Removes the bundle folders of other builds that were not used for the given number of days, and tells their names.
# A folder whose tool runs, or in which a file is open, is left alone.
# Folders that a replaced bundle left behind go after an hour. Zero days keeps everything.
function Remove-AbrUnusedBundles([string]$WorkFolder, [string]$Keep, [int]$Days) {
    $removed = @()
    $running = @(Get-CimInstance Win32_Process -Filter "Name='abr-vhdx-tool.exe'" -ErrorAction SilentlyContinue |
        ForEach-Object { [string]$_.ExecutablePath } | Where-Object { $_ } | ForEach-Object { $_.ToLowerInvariant() })
    foreach ($entry in (New-Object IO.DirectoryInfo $WorkFolder).GetDirectories()) {
        if ($entry.FullName -eq $Keep -or (Test-AbrLink $entry)) { continue }
        $age = [DateTime]::UtcNow - $entry.LastWriteTimeUtc
        $leftover = $entry.Name -match '\.stale-[0-9a-f]{8}$'
        $bundle = $entry.Name -match '^[0-9a-f]{64}$'
        if ($leftover) { if ($age.TotalHours -lt 1) { continue } }
        elseif (-not $bundle -or $Days -le 0 -or $age.TotalDays -lt $Days) { continue }
        $prefix = $entry.FullName.ToLowerInvariant() + '\'
        if ($running | Where-Object { $_.StartsWith($prefix) }) { continue }
        try {
            # A rename fails while a file in the folder is open, so a folder in use stays whole.
            $doomed = $entry.FullName
            if (-not $leftover) {
                $doomed = "$($entry.FullName).stale-" + [guid]::NewGuid().ToString('N').Substring(0, 8)
                [IO.Directory]::Move($entry.FullName, $doomed)
            }
            Remove-AbrTree $doomed
            $removed += $entry.Name
        } catch { }
    }
    return ,$removed
}
