# Windows 11 acceptance for the production installer or an isolated packaging QA installer.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Installer,
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$Sha256,
    [string]$UpgradeInstaller,
    [ValidatePattern('^[a-fA-F0-9]{64}$')][string]$UpgradeSha256,
    [ValidatePattern('^[a-f0-9]{12}$')][string]$QaId
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Net.Http

function Assert-TrustedSignature([string]$Path) {
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid' -or $null -eq $signature.TimeStamperCertificate) {
        throw "Authenticode signature or timestamp failed for $([IO.Path]::GetFileName($Path)): $($signature.Status)"
    }
}

function Read-Setup([string]$Path, [string]$Digest) {
    $file = Get-Item -LiteralPath $Path
    if ($file.Extension -ne '.exe' -or (Get-FileHash -LiteralPath $file.FullName).Hash -ne $Digest) {
        throw 'Installer path or SHA-256 does not match.'
    }
    if ($file.VersionInfo.Comments -cne $appId) { throw 'Installer registration scope does not match.' }
    if (!$QaId) { Assert-TrustedSignature $file.FullName }
    $version = $file.VersionInfo.ProductVersion
    if ($version -notmatch '^\d+\.\d+\.\d+$') { throw 'Invalid installer ProductVersion.' }
    return @{ Path = $file.FullName; Version = $version }
}

function Invoke-Setup([string]$Path) {
    $process = Start-Process -FilePath $Path -ArgumentList '/S' -Wait -PassThru
    try {
        if ($process.ExitCode -ne 0) { throw "Installer or uninstaller exited with code $($process.ExitCode)." }
    } finally { $process.Dispose() }
}

function Assert-Installed($Setup) {
    $registration = Get-ItemProperty -LiteralPath $registry
    $resources = Join-Path $install 'app\resources'
    $reportedVersion = (Get-Content -LiteralPath (Join-Path $resources 'VERSION') -Raw).Trim()
    if ($registration.InstallLocation -ne $install -or $registration.DisplayVersion -ne $Setup.Version -or
        $reportedVersion -ne $Setup.Version) {
        throw 'Installer, uninstall registration and bundled version differ.'
    }
    $executables = @($uninstall, (Join-Path $install 'app\NARRAVANT.exe'),
                     (Join-Path $resources 'sidecar\narravant-sidecar.exe'))
    foreach ($file in $executables) {
        if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing installed executable $file" }
        if (!$QaId) { Assert-TrustedSignature $file }
    }
}

function Invoke-LocalRequest($Client, [string]$Method, [string]$Route, [int]$Status, $Content = $null) {
    $request = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($Method), $Route)
    $request.Content = $Content
    try {
        $response = $Client.SendAsync($request).GetAwaiter().GetResult()
        try {
            if ([int]$response.StatusCode -ne $Status) {
                throw "$Method ${Route}: expected HTTP $Status, got $([int]$response.StatusCode)."
            }
            return $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        } finally { $response.Dispose() }
    } finally { $request.Dispose() }
}

function New-SyntheticWork($Client) {
    $form = [Net.Http.MultipartFormDataContent]::new()
    $upload = [Net.Http.ByteArrayContent]::new([IO.File]::ReadAllBytes($fixture))
    $upload.Headers.ContentType = [Net.Http.Headers.MediaTypeHeaderValue]::new('application/json')
    $form.Add($upload, 'file', 'synthetic.json')
    $accepted = Invoke-LocalRequest $Client 'POST' '/api/v1/documents/import' 202 $form | ConvertFrom-Json
    if ($accepted.task_id -notmatch '^[a-f0-9-]{36}$') { throw 'Invalid Import task ID.' }
    $sse = Invoke-LocalRequest $Client 'GET' "/api/v1/tasks/$($accepted.task_id)/progress" 200
    if ($sse -notmatch '(?m)^event: completed\r?\ndata: (.+?)\r?$') { throw 'Import SSE did not complete.' }
    $draft = ($Matches[1] | ConvertFrom-Json).import_draft
    if ($draft.title -ne 'Synthetic Lighthouse') { throw 'Unexpected Import draft.' }
    $save = @{
        title = $draft.title
        fountain_text = $draft.source_fountain
        metadata = $draft.metadata
        analysis = $draft.analysis
        emotion_arc = $draft.emotion_arc
        narrator = $draft.narrator
        voice_assignments = @($draft.voice_assignments)
        pronunciation_dictionary = $draft.pronunciation_dictionary
    } | ConvertTo-Json -Depth 50 -Compress
    $json = [Net.Http.StringContent]::new($save, [Text.Encoding]::UTF8, 'application/json')
    $saved = Invoke-LocalRequest $Client 'POST' "/api/v1/documents/import/$($accepted.task_id)/save" 200 $json | ConvertFrom-Json
    if ($saved.document_id -notmatch '^[a-f0-9-]{36}$' -or $saved.version_id -ne 1) {
        throw 'Save did not return the first persisted revision.'
    }
    return @{ Id = $saved.document_id; Version = $saved.version_id; Fountain = $draft.source_fountain }
}

function Test-Workspace([string]$Version, $Saved = $null, [switch]$ExpectOlderVersionRejection, [switch]$SaveRevision) {
    $resources = Join-Path $install 'app\resources'
    $start = [Diagnostics.ProcessStartInfo]::new((Join-Path $resources 'sidecar\narravant-sidecar.exe'))
    $start.WorkingDirectory = $profile
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($name in 'GEMINI_API_KEY', 'GOOGLE_API_KEY') { $start.EnvironmentVariables.Remove($name) }
    $bytes = [byte[]]::new(32)
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $random.GetBytes($bytes) } finally { $random.Dispose() }
    $token = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
    $launch = @{
        type = 'launch'
        protocolVersion = 1
        hostPid = $PID
        workspaceRoot = (Join-Path $profile 'workspace')
        assetsDir = (Join-Path $resources 'frontend')
        configDir = (Join-Path $resources 'backend')
        appVersion = $Version
        token = $token
    } | ConvertTo-Json -Compress

    $child = [Diagnostics.Process]::Start($start)
    try {
        # Drain stderr without including application logs or paths in the acceptance output.
        $null = $child.StandardError.ReadToEndAsync()
        $child.StandardInput.WriteLine($launch)
        $child.StandardInput.Flush()
        $deadline = [DateTime]::UtcNow.AddSeconds(40)
        do {
            $remaining = $deadline - [DateTime]::UtcNow
            $line = $child.StandardOutput.ReadLineAsync()
            if ($remaining.Ticks -le 0 -or !$line.Wait($remaining) -or !$line.Result) {
                throw 'Sidecar did not complete startup.'
            }
            $frame = $line.Result | ConvertFrom-Json
        } while ($frame.type -eq 'progress')
        if ($ExpectOlderVersionRejection) {
            if ($frame.type -ne 'failed' -or $frame.code -ne 'WORKSPACE_INCOMPATIBLE' -or
                !$child.WaitForExit(20000) -or $child.ExitCode -ne 1) {
                throw 'The older sidecar did not reject the workspace cleanly.'
            }
            return
        }
        if ($frame.type -ne 'ready' -or $frame.protocolVersion -ne 1 -or $frame.version -ne $Version -or
            $frame.port -lt 1 -or $frame.port -gt 65535) { throw 'Invalid sidecar readiness frame.' }

        $handler = [Net.Http.HttpClientHandler]::new()
        $handler.UseProxy = $false
        $handler.AllowAutoRedirect = $false
        $client = [Net.Http.HttpClient]::new($handler)
        try {
            $client.BaseAddress = [Uri]"http://127.0.0.1:$($frame.port)/"
            $client.Timeout = [TimeSpan]::FromSeconds(20)
            $null = Invoke-LocalRequest $client 'GET' '/healthz' 401
            $client.DefaultRequestHeaders.Add('x-narravant-session', $token)
            $health = Invoke-LocalRequest $client 'GET' '/healthz' 200 | ConvertFrom-Json
            if ($health.service -ne 'narravant' -or $health.status -ne 'ok') { throw 'Unexpected sidecar health.' }
            if ($null -eq $Saved) { $Saved = New-SyntheticWork $client }
            $detail = Invoke-LocalRequest $client 'GET' "/api/v1/documents/$($Saved.Id)" 200 | ConvertFrom-Json
            if ($detail.document_id -ne $Saved.Id -or $detail.version_id -ne $Saved.Version -or
                $detail.source_fountain -cne $Saved.Fountain -or $detail.title -ne 'Synthetic Lighthouse' -or
                $detail.pronunciation_dictionary.entries[0].surface -cne 'LED') {
                throw 'The saved work, revision, Fountain text or pronunciation entry changed.'
            }
            if ($SaveRevision) {
                $text = $detail.source_fountain.TrimEnd() + "`nThe lamp is still lit.`n"
                $update = @{
                    expected_version = $detail.expected_version
                    fountain_text = $text
                    pronunciation_dictionary = $detail.pronunciation_dictionary
                    narrator = @{ voice_traits = $detail.narrator.voice_traits; voice_cast = 'Older Man' }
                } | ConvertTo-Json -Depth 50 -Compress
                $body = [Net.Http.StringContent]::new($update, [Text.Encoding]::UTF8, 'application/json')
                $next = Invoke-LocalRequest $client 'PUT' "/api/v1/documents/$($Saved.Id)" 200 $body | ConvertFrom-Json
                if ($next.version_id -ne ($Saved.Version + 1) -or $next.source_fountain.TrimEnd() -cne $text.TrimEnd() -or
                    $next.narrator.voice_cast -cne 'Older Man') { throw 'Upgrade did not save the new revision.' }
                $Saved = @{ Id = $Saved.Id; Version = $next.version_id; Fountain = $next.source_fountain }
            }
        } finally { $client.Dispose() }
        $child.StandardInput.WriteLine('{"type":"shutdown"}')
        $child.StandardInput.Flush()
        if (!$child.WaitForExit(20000) -or $child.ExitCode -ne 0) { throw 'Sidecar did not shut down cleanly.' }
        return $Saved
    } finally {
        if (!$child.HasExited) {
            $child.Kill()
            $null = $child.WaitForExit(5000)
        }
        $child.Dispose()
    }
}

function Get-WorkspaceSnapshot {
    $workspace = Join-Path $profile 'workspace'
    $pointer = Join-Path $workspace 'current.json'
    $state = (Get-Content -LiteralPath $pointer -Raw | ConvertFrom-Json).state_id
    if ($state -cnotmatch '^[a-f0-9]{32}$') { throw 'Invalid active workspace generation.' }
    $database = Join-Path $workspace "states\$state\narravant.sqlite3"
    $wal = "$database-wal"
    $walHash = if (Test-Path -LiteralPath $wal -PathType Leaf) { (Get-FileHash -LiteralPath $wal).Hash }
    return @{
        State = $state
        PointerHash = (Get-FileHash -LiteralPath $pointer).Hash
        DatabaseHash = (Get-FileHash -LiteralPath $database).Hash
        WalHash = $walHash
    }
}

$os = Get-CimInstance Win32_OperatingSystem
$processors = Get-CimInstance Win32_Processor
if (![Environment]::Is64BitProcess -or !$processors -or @($processors | Where-Object Architecture -ne 9).Count -gt 0 -or
    $os.ProductType -ne 1 -or [int]$os.BuildNumber -lt 22000) {
    throw 'Run in a native x64 Windows 11 PowerShell session.'
}
if (!$QaId) {
    $tools = Get-Command python.exe, node.exe, uv.exe, git.exe, cl.exe -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\*' }
    if ($tools) { throw 'Use a clean Windows session without developer tools on PATH.' }
}
if ($QaId -and $QaId -cnotmatch '^[a-f0-9]{12}$') { throw 'Use a lowercase packaging QA ID.' }
$fixture = Join-Path $PSScriptRoot 'fixtures\acceptance-native-v2.json'
if (!(Test-Path -LiteralPath $fixture -PathType Leaf)) { throw 'The synthetic Native JSON v2 fixture is missing.' }
if ([bool]$UpgradeInstaller -ne [bool]$UpgradeSha256) { throw 'Supply both upgrade installer and its SHA-256.' }

$name = 'NARRAVANT'
$appId = 'io.narravant.desktop'
$profile = Join-Path ([Environment]::GetFolderPath('ApplicationData')) 'narravant'
if ($QaId) {
    $name = "NARRAVANT Packaging QA $QaId"
    $appId = "io.narravant.qa.$QaId"
    $profile = Join-Path $env:TEMP "narravant-accept-$QaId"
}
$initial = Read-Setup $Installer $Sha256
$target = $initial
if ($UpgradeInstaller) {
    $target = Read-Setup $UpgradeInstaller $UpgradeSha256
    if ([Version]$target.Version -le [Version]$initial.Version) { throw 'The upgrade installer must be a newer release.' }
}
$install = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) "Programs\$name"
$registry = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$appId"
$uninstall = Join-Path $install 'Uninstall.exe'
foreach ($path in $install, $registry, $profile) {
    if (Test-Path -LiteralPath $path) { throw "Existing installation, registration or profile. Use a fresh test scope: $path" }
}

Write-Host "Windows build $($os.BuildNumber), AMD64, version $($initial.Version), QA scope: $([bool]$QaId)"
New-Item -ItemType Directory -Path $profile | Out-Null
Invoke-Setup $initial.Path
Assert-Installed $initial
$saved = Test-Workspace $initial.Version
$original = Get-WorkspaceSnapshot
Write-Host 'PASS clean install, no-key HTTP/SSE, Native JSON v2 import and Save'
Invoke-Setup $target.Path
Assert-Installed $target
$compatibleUpgrade = $target.Version -eq '0.12.0' -and $initial.Version -in @('0.11.0', '0.11.1')
$saved = Test-Workspace $target.Version $saved -SaveRevision:$compatibleUpgrade
$updated = Get-WorkspaceSnapshot
if ($compatibleUpgrade -and $updated.State -ne $original.State) {
    throw 'A compatible upgrade must preserve the existing workspace generation.'
}
if ($UpgradeInstaller) {
    Invoke-Setup $initial.Path
    Assert-Installed $initial
    if ($updated.State -eq $original.State) {
        $null = Test-Workspace $initial.Version $saved
        if ((Get-WorkspaceSnapshot).State -ne $original.State) { throw 'Compatible reopen changed generation.' }
        Write-Host 'PASS compatible upgrade and older version reopened the saved revision'
    } else {
        Test-Workspace $initial.Version -ExpectOlderVersionRejection
        $afterRejection = Get-WorkspaceSnapshot
        if ($afterRejection.PointerHash -ne $updated.PointerHash -or $afterRejection.DatabaseHash -ne $updated.DatabaseHash -or
            $afterRejection.WalHash -ne $updated.WalHash) {
            throw 'The older version changed the active workspace.'
        }
        Write-Host 'PASS older version rejected the new workspace without modifying it'
    }
} else {
    if ($updated.State -ne $original.State) { throw 'The same version unexpectedly activated a new workspace generation.' }
    Write-Host "PASS same-version update $($target.Version) and saved revision"
}
Invoke-Setup $uninstall
if ((Test-Path -LiteralPath $install) -or (Test-Path -LiteralPath $registry)) { throw 'Uninstall left its files or registration.' }
if (!(Test-Path -LiteralPath (Join-Path $profile 'workspace\current.json') -PathType Leaf)) {
    throw 'Uninstall removed the workspace pointer.'
}
Invoke-Setup $target.Path
Assert-Installed $target
$null = Test-Workspace $target.Version $saved
Write-Host 'PASS reinstall and persisted revision, Fountain text and pronunciation'
if ($QaId) {
    Invoke-Setup $uninstall
    if ((Test-Path -LiteralPath $install) -or (Test-Path -LiteralPath $registry)) {
        throw 'QA cleanup left its installer scope.'
    }
}
Write-Host "Synthetic workspace retained: $profile"
