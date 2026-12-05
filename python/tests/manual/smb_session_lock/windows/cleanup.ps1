# Removes what setup.ps1 made for the locked session check, and says what is left.
param([string]$Folder = 'C:\abr-lock-check', [string]$Share = 'abr-lock-check$')
if (Get-SmbShare -Name $Share -ErrorAction SilentlyContinue) { Remove-SmbShare -Name $Share -Force }
if (Test-Path -LiteralPath $Folder) { Remove-Item -LiteralPath $Folder -Recurse -Force }
foreach ($user in 'abr-lock-core', 'abr-lock-host') {
    if (Get-LocalUser -Name $user -ErrorAction SilentlyContinue) { Remove-LocalUser -Name $user }
}
$left = @()
if (Get-SmbShare -Name $Share -ErrorAction SilentlyContinue) { $left += "share $Share" }
if (Test-Path -LiteralPath $Folder) { $left += "folder $Folder" }
$left += @(Get-LocalUser | Where-Object Name -like 'abr-lock-*' | ForEach-Object { "account $($_.Name)" })
if ($left.Count) { 'left: ' + ($left -join ', ') } else { 'nothing left' }
