[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$temp = Join-Path ([IO.Path]::GetTempPath()) ("codex-project-flow-binding-engines-" + [guid]::NewGuid().ToString("N"))
$utf8 = [Text.UTF8Encoding]::new($false)
$shell = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
$bash = Join-Path $env:ProgramFiles "Git/bin/bash.exe"
$python = (Get-Command python -ErrorAction Stop).Source.Replace("\", "/")

function Assert([bool]$Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
function Process([string]$File, [string[]]$Arguments) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $File
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = $utf8
    $start.StandardErrorEncoding = $utf8
    $start.Environment["PYTHONUTF8"] = "1"
    foreach ($argument in $Arguments) { [void]$start.ArgumentList.Add($argument) }
    $child = [Diagnostics.Process]::new(); $child.StartInfo = $start; [void]$child.Start()
    $stdout = $child.StandardOutput.ReadToEndAsync(); $stderr = $child.StandardError.ReadToEndAsync()
    $child.WaitForExit()
    [pscustomobject]@{ Code = $child.ExitCode; Out = $stdout.GetAwaiter().GetResult(); Error = $stderr.GetAwaiter().GetResult() }
}
function Engine([string]$Kind, [string]$Command, [string]$Root, [string[]]$Extra = @()) {
    $Extra = @($Extra | Where-Object { -not [string]::IsNullOrEmpty($_) })
    if ($Kind -eq "powershell") {
        return Process $shell (@("-NoProfile", "-NonInteractive", "-File", (Join-Path $repo "scripts/project-flow.ps1"), $Command, "-Target", $Root) + $Extra)
    }
    $launch = 'export PYTHON="$1"; shift; exec sh "$@"'
    return Process $bash (@("-lc", $launch, "binding-test", $python, (Join-Path $repo "scripts/project-flow.sh").Replace("\", "/"), $Command, "--target", $Root) + $Extra)
}
function Snapshot([string]$Root) {
    $result = @{}
    foreach ($file in Get-ChildItem -LiteralPath $Root -Recurse -File) {
        $relative = $file.FullName.Substring($Root.Length)
        $result[$relative] = [Convert]::ToBase64String([IO.File]::ReadAllBytes($file.FullName))
    }
    return ($result | ConvertTo-Json -Compress)
}

try {
    [void][IO.Directory]::CreateDirectory($temp)
    foreach ($kind in @("powershell", "posix")) {
        if ($kind -eq "posix" -and -not (Test-Path -LiteralPath $bash -PathType Leaf)) { throw "Git Bash is required for binding engine parity tests" }
        $root = Join-Path $temp $kind; [void][IO.Directory]::CreateDirectory($root)
        $missing = Engine $kind "bootstrap-lock-inspect" $root $(if ($kind -eq "powershell") { @("-ProjectId", "binding-project") } else { @("--project-id", "binding-project") })
        Assert ($missing.Code -ne 0 -and -not (Test-Path -LiteralPath (Join-Path $root ".project-flow"))) "$kind missing bootstrap inspection wrote files"
        $probe = Engine $kind "probe" $root
        Assert ($probe.Code -eq 0 -and -not (Test-Path -LiteralPath (Join-Path $root ".project-flow"))) "$kind uninitialized probe wrote files"
        Assert (($probe.Out | ConvertFrom-Json).managed -eq $false) "$kind native probe JSON was polluted or missing"
        if ($kind -eq "powershell") {
            $pipeline = & (Join-Path $repo "scripts/project-flow.ps1") probe -Target $root | Out-String
            Assert ($LASTEXITCODE -eq 0 -and ($pipeline | ConvertFrom-Json).managed -eq $false) "PowerShell probe success pipeline was not capturable"
        }

        $control = Join-Path $root ".project-flow"; [void][IO.Directory]::CreateDirectory($control)
        $hubPath = Join-Path $control "hub.json"
        $hub = @{ schemaVersion = 1; projectId = "binding-project"; projectPath = $root; threadId = "binding-hub"; hubTitle = "Binding test"; updatedAt = "2026-11-05T00:00:00Z" }
        [IO.File]::WriteAllText($hubPath, ($hub | ConvertTo-Json -Compress), $utf8)
        $identityArgs = if ($kind -eq "powershell") { @("-ProjectId", "binding-project") } else { @("--project-id", "binding-project") }
        $normal = Engine $kind "hub-read" $root $identityArgs
        Assert ($normal.Code -eq 0 -and ($normal.Out | ConvertFrom-Json).threadId -ceq "binding-hub") "$kind normal hub read failed: $($normal.Error)"

        $marker = Join-Path $control "project-binding.journal.json"
        foreach ($form in @("malformed", "directory")) {
            if ($form -eq "malformed") { [IO.File]::WriteAllText($marker, "not-json", $utf8) } else { [void][IO.Directory]::CreateDirectory($marker) }
            $before = Snapshot $root
            foreach ($command in @("probe", "hub-read", "bootstrap-lock-inspect", "plan", "validate")) {
                $extra = if ($command -in @("hub-read", "bootstrap-lock-inspect")) { $identityArgs } else { @() }
                $blocked = Engine $kind $command $root $extra
                Assert ($blocked.Code -ne 0 -and $blocked.Error -match "binding migration is pending") "$kind $command accepted $form binding marker: $($blocked.Error)"
                Assert ((Snapshot $root) -ceq $before) "$kind $command wrote while binding was pending"
            }
            Remove-Item -LiteralPath $marker -Force
        }

        $lockPath = Join-Path $control "transaction.lock"
        $held = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        try {
            foreach ($command in @("hub-read", "bootstrap-lock-inspect", "bootstrap-lock-acquire")) {
                $extra = $identityArgs
                if ($command -eq "bootstrap-lock-acquire") {
                    $extra += if ($kind -eq "powershell") { @("-OwnerId", "binding-owner", "-Phase", "claim") } else { @("--owner-id", "binding-owner", "--phase", "claim") }
                }
                $blocked = Engine $kind $command $root $extra
                Assert ($blocked.Code -ne 0 -and $blocked.Error -match "transaction lock|Writer lock") "$kind $command ignored the transaction lock: $($blocked.Error)"
                Assert (-not (Test-Path -LiteralPath (Join-Path $control "bootstrap.lock"))) "$kind $command acquired bootstrap before transaction"
            }
        } finally { $held.Dispose() }
        $normal = Engine $kind "hub-read" $root $identityArgs
        Assert ($normal.Code -eq 0) "$kind hub read did not recover after lock release"
        $nestedRoot = Join-Path $temp ("nested-" + $kind)
        [void][IO.Directory]::CreateDirectory($nestedRoot)
        $installArgs = if ($kind -eq "powershell") { @("-ProjectName", "Nested binding test") } else { @("--project-name", "Nested binding test") }
        $installed = Engine $kind "install" $nestedRoot $installArgs
        Assert ($installed.Code -eq 0) "$kind fixture install failed: $($installed.Error)"
        $nestedLock = Join-Path $nestedRoot ".project-flow/transaction.lock"
        Remove-Item -LiteralPath $nestedLock -Force
        $readValidation = Engine $kind "validate" $nestedRoot
        Assert ($readValidation.Code -eq 0 -and -not (Test-Path -LiteralPath $nestedLock)) "$kind read-only validation left a transaction lock: $($readValidation.Error)"
        $managedProbe = Engine $kind "probe" $nestedRoot
        Assert ($managedProbe.Code -eq 0 -and ($managedProbe.Out | ConvertFrom-Json).managed -eq $true) "$kind managed native probe JSON was polluted or missing"
        Assert (-not (Test-Path -LiteralPath $nestedLock)) "$kind read-only probe left a transaction lock"
        if ($kind -eq "powershell") {
            $pipeline = & (Join-Path $repo "scripts/project-flow.ps1") probe -Target $nestedRoot | Out-String
            Assert ($LASTEXITCODE -eq 0 -and ($pipeline | ConvertFrom-Json).managed -eq $true) "managed PowerShell probe success pipeline was not capturable"
        }
        $applyArgs = if ($kind -eq "powershell") { @("-Apply") } else { @("--apply") }
        $noop = Engine $kind "upgrade" $nestedRoot $applyArgs
        Assert ($noop.Code -eq 0 -and $noop.Out -match "NOOP already up to date") "$kind nested transaction lock failed: $($noop.Error) $($noop.Out)"
        Write-Host "$kind binding engine guards passed."
    }
} finally {
    $absolute = [IO.Path]::GetFullPath($temp)
    Assert ($absolute.StartsWith([IO.Path]::GetTempPath(), [StringComparison]::OrdinalIgnoreCase) -and (Split-Path -Leaf $absolute).StartsWith("codex-project-flow-binding-engines-")) "unsafe cleanup target"
    if (Test-Path -LiteralPath $absolute) { Remove-Item -LiteralPath $absolute -Recurse -Force }
}
