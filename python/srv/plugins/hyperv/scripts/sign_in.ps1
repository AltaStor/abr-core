# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# Whether the account that signed in is an administrator here. When Windows filters the rights of a local account,
# its token still names the Administrators group, but only to deny access.
$administrators = 'S-1-5-32-544'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]$identity

[pscustomobject]@{
    computer = $env:COMPUTERNAME
    account = $identity.Name
    administrator = $principal.IsInRole([Security.Principal.SecurityIdentifier]$administrators)
    filtered = [bool]($identity.Claims | ? { $_.Type -like '*/denyonlysid' -and $_.Value -eq $administrators })
}
