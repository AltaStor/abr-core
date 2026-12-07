#!/usr/bin/python3
"""Builds an answer-file ISO for an unattended Windows Server install of an FLR test VM.

BIOS firmware and MBR: a System Reserved partition and C:. After the first logon the data disk becomes F: with test
files and their SHA-256 list, hibernation is turned on so that hiberfil.sys exists, and the VM shuts down.
"""

import argparse
import os
import subprocess
import tempfile

GENISOIMAGE = os.environ.get("GENISOIMAGE", "genisoimage")

# Test data on F:, written by the first logon. Known names and sizes make listings and downloads easy to check.
FILL = r"""
$ErrorActionPreference = 'Continue'
Start-Transcript -Path C:\flr-setup.log
# Windows Server keeps new disks on shared buses such as LSI SAS offline and read-only (SAN policy OfflineShared).
Set-StorageSetting -NewDiskPolicy OnlineAll
Get-Disk | Where-Object IsOffline | Set-Disk -IsOffline $false
Get-Disk | Where-Object IsReadOnly | Set-Disk -IsReadOnly $false
Get-Disk | Where-Object PartitionStyle -eq 'RAW' | Initialize-Disk -PartitionStyle GPT -PassThru |
    New-Partition -DriveLetter F -UseMaximumSize | Format-Volume -FileSystem NTFS -NewFileSystemLabel FLRDATA -Confirm:$false
$root = 'F:\flr'
New-Item -ItemType Directory -Path "$root\many" -Force | Out-Null
1..3000 | ForEach-Object { Set-Content -Path ("$root\many\file{0:D5}.txt" -f $_) -Value ("line $_ " * 20) }
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$buf = New-Object byte[] (1MB)
$fs = [System.IO.File]::OpenWrite("$root\random-256m.bin")
1..256 | ForEach-Object { $rng.GetBytes($buf); $fs.Write($buf, 0, $buf.Length) }
$fs.Close()
New-Item -ItemType Directory -Path "$root\unicode-Привет-日本語" -Force | Out-Null
Set-Content -Path "$root\unicode-Привет-日本語\файл.txt" -Value 'unicode content'
Set-Content -Path "$root\ads.txt" -Value 'main stream'
Set-Content -Path "$root\ads.txt" -Stream secret -Value 'alternate stream'
New-Item -ItemType Directory -Path "$root\deep\a\b\c\d\e\f\g\h" -Force | Out-Null
Set-Content -Path "$root\deep\a\b\c\d\e\f\g\h\leaf.txt" -Value 'deep leaf'
Copy-Item -Path C:\Windows\System32\drivers\etc\hosts -Destination "$root\hosts-copy"
Get-ChildItem $root -Recurse -File | Get-FileHash -Algorithm SHA256 |
    ForEach-Object { '{0}  {1}' -f $_.Hash.ToLower(), $_.Path } | Set-Content -Path F:\flr-sha256.txt -Encoding UTF8
Get-ChildItem C:\Windows\System32 -File | Select-Object -First 200 | Get-FileHash -Algorithm SHA256 |
    ForEach-Object { '{0}  {1}' -f $_.Hash.ToLower(), $_.Path } | Set-Content -Path C:\flr-system32-sha256.txt -Encoding UTF8
powercfg /hibernate on
Stop-Transcript
shutdown /s /t 30 /c "FLR test VM is ready"
"""

UNATTEND = """<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
      <InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale><UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <DiskConfiguration>
        <Disk wcm:action="add">
          <DiskID>0</DiskID>
          <WillWipeDisk>true</WillWipeDisk>
          <CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>Primary</Type><Size>500</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>NTFS</Format><Label>System Reserved</Label><Active>true</Active></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
          </ModifyPartitions>
        </Disk>
      </DiskConfiguration>
      <ImageInstall>
        <OSImage>
          <InstallFrom><MetaData wcm:action="add"><Key>/IMAGE/INDEX</Key><Value>{index}</Value></MetaData></InstallFrom>
          <InstallTo><DiskID>0</DiskID><PartitionID>2</PartitionID></InstallTo>
        </OSImage>
      </ImageInstall>
      <UserData>
        <AcceptEula>true</AcceptEula>
        {product_key}
      </UserData>
    </component>
  </settings>
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <ComputerName>{computer}</ComputerName>
      <TimeZone>UTC</TimeZone>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <UserAccounts>
        <AdministratorPassword><Value>{password}</Value><PlainText>true</PlainText></AdministratorPassword>
      </UserAccounts>
      <AutoLogon>
        <Enabled>true</Enabled><LogonCount>1</LogonCount><Username>Administrator</Username>
        <Password><Value>{password}</Value><PlainText>true</PlainText></Password>
      </AutoLogon>
      <OOBE><HideEULAPage>true</HideEULAPage><SkipMachineOOBE>true</SkipMachineOOBE><SkipUserOOBE>true</SkipUserOOBE><ProtectYourPC>3</ProtectYourPC></OOBE>
      <FirstLogonCommands>
        <SynchronousCommand wcm:action="add">
          <Order>1</Order>
          <CommandLine>powershell -NoProfile -ExecutionPolicy Bypass -Command "$d = (Get-Volume | Where-Object FileSystemLabel -eq 'UNATTEND').DriveLetter; &amp; ($d + ':\\fill.ps1')"</CommandLine>
          <Description>FLR test data</Description>
        </SynchronousCommand>
      </FirstLogonCommands>
    </component>
  </settings>
</unattend>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--computer", required=True)
    ap.add_argument("--index", type=int, default=2, help="image index in install.wim")
    ap.add_argument("--product-key", default="", help="product key, empty for evaluation media")
    ap.add_argument("--password", required=True, help="the Administrator password")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    key = f"<ProductKey><Key>{args.product_key}</Key><WillShowUI>OnError</WillShowUI></ProductKey>" if args.product_key else ""
    with tempfile.TemporaryDirectory() as tmp:
        open(os.path.join(tmp, "autounattend.xml"), "w", encoding="utf-8").write(UNATTEND.format(
            index=args.index, product_key=key, computer=args.computer, password=args.password))
        # PowerShell 5.1 reads a script without a BOM as ANSI, so the Unicode names need one.
        open(os.path.join(tmp, "fill.ps1"), "w", encoding="utf-8-sig").write(FILL)
        subprocess.run([GENISOIMAGE, "-quiet", "-J", "-r", "-V", "UNATTEND", "-o", args.out, tmp], check=True)
    print(args.out, os.path.getsize(args.out))


if __name__ == "__main__":
    main()
