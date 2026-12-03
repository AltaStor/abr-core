# Prepares a Windows file server for the locked session check as the admin guide prepares a repository share: a core
# account with share Full and Full Control, a host account with share Change and Read & execute.
# The accounts are local ones made for the check; cleanup.ps1 removes them, the share and the folder again.
param(
    [Parameter(Mandatory)][string]$CorePassword,
    [Parameter(Mandatory)][string]$HostPassword,
    [string]$Folder = 'C:\abr-lock-check',
    [string]$Share = 'abr-lock-check$'
)
$ErrorActionPreference = 'Stop'
$me = $env:COMPUTERNAME
$accounts = @(@{ Name = 'abr-lock-core'; Password = $CorePassword }, @{ Name = 'abr-lock-host'; Password = $HostPassword })
foreach ($account in $accounts) {
    $secret = ConvertTo-SecureString $account.Password -AsPlainText -Force
    if (Get-LocalUser -Name $account.Name -ErrorAction SilentlyContinue) {
        Set-LocalUser -Name $account.Name -Password $secret
    } else {
        New-LocalUser -Name $account.Name -Password $secret -PasswordNeverExpires -AccountNeverExpires `
            -Description 'AltaStor locked session check, removed after it' | Out-Null
    }
}
New-Item -ItemType Directory -Path $Folder -Force | Out-Null
icacls $Folder /inheritance:r /grant:r 'BUILTIN\Administrators:(OI)(CI)F' 'NT AUTHORITY\SYSTEM:(OI)(CI)F' `
    "${me}\abr-lock-core:(OI)(CI)F" "${me}\abr-lock-host:(OI)(CI)RX" | Out-Null
if (Get-SmbShare -Name $Share -ErrorAction SilentlyContinue) { Remove-SmbShare -Name $Share -Force }
New-SmbShare -Name $Share -Path $Folder -CachingMode None -FullAccess 'BUILTIN\Administrators', "${me}\abr-lock-core" `
    -ChangeAccess "${me}\abr-lock-host" | Out-Null
$me
