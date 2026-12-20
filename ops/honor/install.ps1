# Run in Windows PowerShell as administrator. The expected client address is the BY Tailscale node.
param([string]$HonorIP,[string]$ClientIP,[string]$Digest)
$ErrorActionPreference='Stop'
$name='HonorProcurement'
$created=$false
$fw=$false
try {
if (!([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {throw 'Run as administrator'}
if ((Get-NetIPAddress -IPAddress $HonorIP).InterfaceAlias -ne 'Tailscale') {throw 'Check Tailscale address'}
foreach ($ip in @($HonorIP,$ClientIP)) { if (([ipaddress]$ip).ToString() -ne $ip -or $ip -notmatch '^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.\d+\.\d+$') {throw 'Invalid Tailscale IPv4'} }
$src=Join-Path $env:HONOR_HOME ($name+'.exe')
$dir=Join-Path $env:ProgramFiles $name
$exe=Join-Path $dir ($name+'.exe')
if ((Test-Path $dir) -or (Get-Service $name -ErrorAction SilentlyContinue) -or (Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue)) {throw 'Existing install, stop and inspect'}
if (Get-NetTCPConnection -LocalPort 3128 -State Listen -ErrorAction SilentlyContinue) {throw 'Port already in use'}
if ((Get-FileHash -LiteralPath $src -Algorithm SHA256).Hash -ne $Digest) {throw 'Check executable digest'}
New-Item -ItemType Directory -Path $dir | Out-Null
Copy-Item -LiteralPath $src -Destination $exe
if ((Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ne $Digest) {throw 'Copy integrity error'}
$cmd=[string][char]34+$exe+[char]34+' -honor '+$HonorIP+' -peer '+$ClientIP
New-Service -Name $name -BinaryPathName $cmd -StartupType Disabled -DisplayName 'HONOR Procurement CONNECT' -DependsOn 'Tailscale' | Out-Null
$created=$true
$sc=Join-Path $env:windir 'System32\sc.exe'
& $sc config $name obj= 'NT AUTHORITY\LocalService' start= auto
if ($LASTEXITCODE -ne 0) {throw 'LocalService configuration'}
& $exe -honor $HonorIP -peer $ClientIP -configure-recovery
if ($LASTEXITCODE -ne 0) {throw 'Recovery configuration'}
if (![Diagnostics.EventLog]::SourceExists($name)) {New-EventLog -LogName Application -Source $name}
$svc=Get-CimInstance Win32_Service -Filter 'Name=''HonorProcurement'''
if (($svc.StartName -replace ' ','') -ne 'NT AUTHORITY\LocalService'.Replace(' ','') -or $svc.PathName -ne $cmd) {throw 'Unexpected service identity'}
New-NetFirewallRule -Name $name -DisplayName $name -Enabled True -Action Allow -Profile Any -Direction Inbound -Protocol TCP -LocalPort 3128 -LocalAddress $HonorIP -InterfaceAlias Tailscale -RemoteAddress $ClientIP -Program $exe | Out-Null
$fw=$true
$r=Get-NetFirewallRule -PolicyStore ActiveStore -Name $name
$a=$r | Get-NetFirewallAddressFilter
if (($a.LocalAddress -join ',') -ne $HonorIP -or ($a.RemoteAddress -join ',') -ne $ClientIP -or (($r | Get-NetFirewallInterfaceFilter).InterfaceAlias -join ',') -ne 'Tailscale' -or $r.Enabled -ne 'True') {throw 'Firewall scope'}
Start-Service $name
$svc=Get-CimInstance Win32_Service -Filter 'Name=''HonorProcurement'''
$l=Get-NetTCPConnection -State Listen -LocalPort 3128 -OwningProcess $svc.ProcessId
if ($svc.State -ne 'Running' -or $l.LocalAddress -ne $HonorIP) {throw 'Listener not ready'}
Write-Host 'READY. HONOR procurement proxy running.'
} catch {
if ($fw) {Remove-NetFirewallRule -Name $name -ErrorAction Continue}
if ($created) {Set-Service $name -StartupType Disabled -ErrorAction Continue; Stop-Service $name -ErrorAction SilentlyContinue}
Write-Host ('STOP '+$_.Exception.Message)
exit 1
}
