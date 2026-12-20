# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

# What Kerberos needs to know of this host and of the account connected to it: the DNS name of the host, the DNS
# domains of the host and of the account, and the domain controllers nearest to this host.
# Everything here is asked of the host's own Netlogon service and of DNS, so it needs no rights in the domain.
if (-not ('AbrDomain' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class AbrDomain {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct Controller {
        public string Name;
        public string Address;
        public uint AddressType;
        public Guid DomainId;
        public string Domain;
        public string Forest;
        public uint Flags;
        public string Site;
        public string ClientSite;
    }

    const uint KdcRequired = 0x00000020;
    const uint ReturnDnsName = 0x40000000;

    [DllImport("netapi32.dll", CharSet = CharSet.Unicode)]
    static extern uint DsGetDcNameW(
        string computer, string domain, IntPtr id, string site, uint flags, out IntPtr info);

    [DllImport("netapi32.dll")]
    static extern uint NetApiBufferFree(IntPtr buffer);

    // The DNS name of a domain and the address of its nearest controller; nothing for a name that is no domain.
    public static string[] Find(string domain) {
        IntPtr info;
        if (DsGetDcNameW(null, domain, IntPtr.Zero, null, KdcRequired | ReturnDnsName, out info) != 0) {
            return new string[0];
        }
        try {
            Controller found = (Controller)Marshal.PtrToStructure(info, typeof(Controller));
            return new string[] { found.Domain, found.Address.TrimStart('\\') };
        } finally {
            NetApiBufferFree(info);
        }
    }
}
'@
}

$system = Get-CimInstance Win32_ComputerSystem
$domain, $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name -split '\\', 2
$accountDomain = ''
$realms = [ordered]@{}
$names = @($domain)
if ($system.PartOfDomain) { $names += [string]$system.Domain }
foreach ($name in $names) {
    $found = @([AbrDomain]::Find($name))
    if (-not $found.Count) { continue }
    $dns = $found[0].TrimEnd('.').ToLowerInvariant()
    if ($name -eq $domain) { $accountDomain = $dns }
    if ($realms.Contains($dns)) { continue }
    $answers = @(Resolve-DnsName -Type SRV -Name "_kerberos._tcp.$dns" -DnsOnly -ErrorAction SilentlyContinue)
    $targets = @($answers | ? { $_.Type -eq 'SRV' } | sort Priority | % { [string]$_.NameTarget })
    $addresses = @($targets | % { $target = $_; $answers | ? { $_.IPAddress -and $_.Name -eq $target } } |
        % { [string]$_.IPAddress })
    $realms[$dns] = @(@($found[1]) + $addresses | ? { $_ } | select -Unique)
}

$hostName = [string]$system.DNSHostName
if ($system.PartOfDomain -and $hostName) { $hostName = "$hostName.$($system.Domain)" }

[pscustomobject]@{
    host = $hostName.ToLowerInvariant()
    user = [string]$user
    domain = $accountDomain
    realms = @($realms.Keys | % { [pscustomobject]@{ domain = $_; controllers = @($realms[$_]) } })
}
