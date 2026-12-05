# Puts one known fault into the share setup.ps1 made, or none, for the repository check to find: the host account with
# share Full, or with Modify on the folder.
param(
    [ValidateSet('none', 'full', 'root')][string]$Fault = 'none',
    [string]$Folder = 'C:\abr-lock-check',
    [string]$Share = 'abr-lock-check$'
)
$ErrorActionPreference = 'Stop'
$me = $env:COMPUTERNAME
$hostAccount = "${me}\abr-lock-host"
Revoke-SmbShareAccess -Name $Share -AccountName $hostAccount -Force | Out-Null
$right = if ($Fault -eq 'full') { 'Full' } else { 'Change' }
Grant-SmbShareAccess -Name $Share -AccountName $hostAccount -AccessRight $right -Force | Out-Null
$rights = if ($Fault -eq 'root') { 'M' } else { 'RX' }
icacls $Folder /grant:r "${hostAccount}:(OI)(CI)$rights" | Out-Null
"$Fault on $Share"
