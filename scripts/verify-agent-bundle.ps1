param([Parameter(Mandatory)][string]$Dist)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$m = Get-Content -LiteralPath (Join-Path $Dist 'agent-manifest.json') -Raw | ConvertFrom-Json
if ($m.version -notmatch '^\d+\.\d+\.\d+$') { throw 'Unexpected release version' }
foreach ($field in 'version','flavor','file_name','sha256','size_bytes','msi_file_name','msi_sha256','msi_size_bytes','download_url','msi_download_url') {
  if ($m.$field -cne $m.flavors.full.$field) { throw "Top-level manifest differs from full on $field" }
}
foreach ($flavor in 'core','full') {
  $p = $m.flavors.$flavor
  if ($p.flavor -cne $flavor -or $p.version -cne $m.version -or $p.latest_version -cne $m.version -or
      $p.requires_authenticode -ne $true -or $p.signature_status -cne 'Valid' -or $p.msi_signature_status -cne 'Valid') {
    throw "Invalid $flavor manifest"
  }
  $prefix = if ($flavor -eq 'core') { 'zenplus-agent-core' } else { 'zenplus-agent' }
  foreach ($ext in 'exe','msi') {
    $name = "$prefix-$($m.version).$ext"
    $key = if ($ext -eq 'exe') { '' } else { 'msi_' }
    if ($p."$($key)file_name" -cne $name) { throw "Unexpected package for $name" }
    $file = Get-Item -LiteralPath (Join-Path $Dist $name)
    if ($file.Length -ne $p."$($key)size_bytes" -or
        (Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash -ne $p."$($key)sha256") {
      throw "Release size or digest mismatch for $name"
    }
    $sig = Get-AuthenticodeSignature -LiteralPath $file.FullName
    if ($sig.Status -ne 'Valid' -or !$sig.TimeStamperCertificate -or
        $sig.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Zentryc LLC') {
      throw "Invalid publisher, trust or timestamp for $name"
    }
    Write-Output "Verified $name"
  }
}
