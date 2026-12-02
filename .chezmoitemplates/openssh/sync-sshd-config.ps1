# Embedded in the apply hook so UAC never reopens a user-writable script or config.
param(
    [string]$Desired,
    [switch]$Install,
    [string]$Directory = (Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'ssh'),
    [string]$Sshd = (Join-Path ([Environment]::SystemDirectory) 'OpenSSH/sshd.exe')
)
$ErrorActionPreference = 'Stop'
$target = Join-Path $Directory 'sshd_config'
if (-not [IO.File]::Exists($Sshd) -or -not [IO.Directory]::Exists($Directory) -or
    -not (Get-Service -Name sshd -ErrorAction SilentlyContinue)) {
    throw 'Provision OpenSSH Server with configuration.dsc.yaml before applying the SSH config.'
}
foreach ($path in @((Split-Path -Parent $Directory), $Directory, $target)) {
    $entry = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if ($entry -and ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing redirected OpenSSH path: $path"
    }
}
if ([IO.Directory]::Exists($target)) { throw "Expected a regular file: $target" }
function Test-Current {
    [IO.File]::Exists($target) -and [Convert]::ToBase64String([IO.File]::ReadAllBytes($target)) -ceq $Desired
}
if (Test-Current) { return }
$bytes = [Convert]::FromBase64String($Desired)
if (-not $Install) {
    Write-Host "chezmoi: $target differs from the managed OpenSSH configuration."
    $text = [Text.Encoding]::UTF8.GetString($bytes).TrimEnd("`r", "`n")
    if ([IO.File]::Exists($target)) {
        $text | git --no-pager diff --no-index --no-ext-diff --no-textconv --ignore-space-at-eol -- $target - | Out-Host
        if ($LASTEXITCODE -gt 1) { throw 'Could not preview sshd_config changes.' }
    } else { Write-Host $text }
    return $true
}

function Stop-Install([int]$ExitCode, [string]$Message) {
    $failure = [InvalidOperationException]::new($Message)
    $failure.Data['InstallExit'] = $ExitCode
    throw $failure
}

# Serialize replacements and activation/rollback in the protected ssh directory.
$lock = [IO.FileStream]::new((Join-Path $Directory '.chezmoi-sshd.lock'),
    [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
$id = [Guid]::NewGuid().ToString('N')
$stage = Join-Path $Directory ".chezmoi-sshd-$id.new"
$backup = Join-Path $Directory ".chezmoi-sshd-$id.bak"
function Restart-Checked {
    Restart-Service -Name sshd -ErrorAction Stop
    if ((Get-Service -Name sshd).Status -ne 'Running') { throw 'sshd did not return to Running.' }
}
try {
    if (Test-Current) { return }
    $exists = [IO.File]::Exists($target)
    $state = (Get-Service -Name sshd).Status
    if ($state -notin 'Running', 'Stopped') { throw "sshd is $state; retry when stable." }
    [IO.File]::WriteAllBytes($stage, $bytes)
    if ($exists) { Set-Acl -LiteralPath $stage -AclObject (Get-Acl -LiteralPath $target) }
    & $Sshd -t -f $stage
    if ($LASTEXITCODE -ne 0) { Stop-Install 2 'sshd rejected the staged config or could not read the host keys.' }
    $effective = & $Sshd -T -f $stage -C 'user=ningw,host=localhost,addr=127.0.0.1'
    if ($LASTEXITCODE -ne 0 -or $effective -cnotcontains 'authorizedkeysfile .ssh/authorized_keys') {
        Stop-Install 2 'Staged sshd_config does not select .ssh/authorized_keys for ningw.'
    }
    if ($exists) { [IO.File]::Replace($stage, $target, $backup) }
    else { [IO.File]::Move($stage, $target) }
    try {
        # DSC owns service enablement. Do not start a deliberately stopped server.
        if ($state -eq 'Running') { Restart-Checked }
    } catch {
        $activationError = $_
        try {
            if ($exists) { [IO.File]::Replace($backup, $target, $stage) }
            else { [IO.File]::Delete($target) }
            Restart-Checked
        } catch { Stop-Install 4 "sshd activation and recovery failed. Inspect $target and any $backup before retrying. $_" }
        Stop-Install 3 "Restored previous sshd config after activation failed: $activationError"
    }
    if ($exists) { [IO.File]::Delete($backup) }
} finally {
    try { [IO.File]::Delete($stage) } finally { $lock.Dispose() }
    # Never delete a remaining backup on failure.
}
