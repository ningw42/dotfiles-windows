"""Exercise the machine-wide SSH hook without UAC, real host keys or service changes."""

import base64
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / '.chezmoiscripts/run_after_sshd-config.ps1.tmpl'
TEMPLATES = ROOT / '.chezmoitemplates/openssh'
HELPER = TEMPLATES / 'sync-sshd-config.ps1'
CHEZMOI = shutil.which('chezmoi')
PS = shutil.which('powershell.exe')  # the edition run across UAC
OPENSSH = Path(os.environ.get('SystemRoot', '/')) / 'System32/OpenSSH'


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, timeout=30, **kwargs)


@unittest.skipUnless(os.name == 'nt' and CHEZMOI and PS, 'requires Windows, chezmoi and PowerShell')
class SshdConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ssh config fixture ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ssh = self.root / 'ssh'
        self.ssh.mkdir()
        self.target = self.ssh / 'sshd_config'
        self.calls = self.root / 'restart.log'
        self.checks = self.root / 'validation.log'
        self.config = self.root / 'chezmoi.toml'
        self.config.touch()
        self.source = self.root / 'source'
        shutil.copytree(TEMPLATES, self.source / '.chezmoitemplates/openssh')
        self.rendered = self.render(Path.home())
        self.desired = base64.b64decode(re.search(rb"(?m)^\$desired = '([^']+)'", self.rendered)[1])
        self.validator = self.root / 'validator.ps1'
        self.validator.write_text("""
Add-Content -LiteralPath $env:CHECKS -Value $args[0]
if (-not [IO.File]::Exists($args[2]) -or $env:VALIDATE -eq 'invalid') { exit 1 }
if ($args -ccontains '-T') {
    if ($env:VALIDATE -eq 'wrong-match') { 'authorizedkeysfile wrong' }
    else { 'authorizedkeysfile .ssh/authorized_keys' }
}
exit 0
""", encoding='utf-8')
        self.runner = self.root / 'runner.ps1'
        self.runner.write_text("""
param($Helper, $Dir, $Validator, $Bytes, [switch]$Preview)
$env:PSModulePath = (Join-Path $PSHOME 'Modules')
$ErrorActionPreference = 'Stop'
function Get-Service { [pscustomobject]@{Status=$env:STATE} }
function Restart-Service {
    $before = [IO.File]::Exists($env:CALLS)
    Add-Content -LiteralPath $env:CALLS -Value 'restart'
    if ($env:RESTART -eq 'always-fail' -or ($env:RESTART -eq 'fail-once' -and !$before)) { throw 'fixture restart failure' }
}
try { & $Helper -Directory $Dir -Sshd $Validator -Desired $Bytes -Install:(!$Preview) }
catch { [Console]::Error.WriteLine($_); if ($_.Exception.Data['InstallExit']) { exit ($_.Exception.Data['InstallExit']) }; exit 1 }
""", encoding='utf-8')

    def render(self, destination):
        result = run([CHEZMOI, '--config', self.config, '--source', self.source,
                      '--destination', destination, '--cache', self.root / 'cache',
                      '--persistent-state', self.root / 'state', '--no-tty', 'execute-template'],
                     input=HOOK.read_bytes())
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def sync(self, *, code=0, validate='', restart='', state='Running', preview=False):
        result = run([PS, '-NoProfile', '-NonInteractive', '-File', self.runner, HELPER,
                      self.ssh, self.validator, base64.b64encode(self.desired).decode(),
                      *(['-Preview'] if preview else [])], env=dict(
            os.environ, CHECKS=str(self.checks), CALLS=str(self.calls), STATE=state,
            VALIDATE=validate, RESTART=restart))
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def test_scoped_hook_and_rendered_config(self):
        self.assertFalse(self.render(self.ssh).strip())  # never target ProgramData for a scratch home
        lines = [s.split() for s in self.desired.decode('ascii').splitlines() if s.strip() and not s.startswith('#')]
        self.assertEqual(lines, [
            ['AuthorizedKeysFile', '.ssh/authorized_keys'], ['Subsystem', 'sftp', 'sftp-server.exe'],
            ['Match', 'User', 'ningw'], ['AuthorizedKeysFile', '.ssh/authorized_keys'],
            ['Match', 'Group', 'administrators'], ['AuthorizedKeysFile', '__PROGRAMDATA__/ssh/administrators_authorized_keys']])
        self.assertNotIn(b'\n', self.desired.replace(b'\r\n', b''))

    @unittest.skipUnless((OPENSSH / 'sshd.exe').is_file(), 'requires Windows OpenSSH Server')
    def test_real_sshd_validates_rendered_config_with_fixture_key(self):
        self.target.write_bytes(self.desired)
        key = self.root / 'host_key'
        gen = run([OPENSSH / 'ssh-keygen.exe', '-q', '-t', 'ed25519', '-N', '', '-f', key])
        self.assertEqual(gen.returncode, 0, gen.stderr)
        sshd = [OPENSSH / 'sshd.exe', '-h', key, '-f', self.target]
        check = run([*sshd, '-t'])
        self.assertEqual(check.returncode, 0, check.stderr)
        effective = run([*sshd, '-T', '-C', 'user=ningw,host=localhost,addr=127.0.0.1'])
        self.assertEqual(effective.returncode, 0, effective.stderr)
        self.assertIn(b'authorizedkeysfile .ssh/authorized_keys', effective.stdout.splitlines())

    def test_drift_repaired_once_and_preview_non_mutating(self):
        old = b'# fixture drift\n'
        self.target.write_bytes(old)
        preview = self.sync(preview=True)
        self.assertIn(b'-# fixture drift', preview)
        self.assertEqual(self.target.read_bytes(), old)
        self.assertFalse(self.calls.exists() or self.checks.exists())
        self.sync()
        self.assertEqual(self.target.read_bytes(), self.desired)
        stamp = self.target.stat().st_mtime_ns
        self.sync()
        self.assertEqual(self.target.stat().st_mtime_ns, stamp)
        self.assertEqual(self.calls.read_text().splitlines(), ['restart'])
        self.assertEqual(self.checks.read_text().splitlines(), ['-t', '-T'])
        self.assertEqual(list(self.ssh.iterdir()), [self.target])

    def test_elevation_handoff_uses_reviewed_bytes_and_is_skipped_when_current(self):
        # Substitute only machine paths/service and the UAC launch. Exercise the
        # real child command line in Windows PowerShell, not a joined string eval.
        fixture = self.source / '.chezmoitemplates/openssh' / HELPER.name
        body = fixture.read_text('utf-8')
        body = body.replace("(Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'ssh')", '$env:FIXTURE_SSH')
        body = body.replace("(Join-Path ([Environment]::SystemDirectory) 'OpenSSH/sshd.exe')", '$env:FIXTURE_VALIDATOR')
        self.assertIn('[string]$Directory = $env:FIXTURE_SSH', body)
        self.assertIn('[string]$Sshd = $env:FIXTURE_VALIDATOR', body)
        fixture.write_text(body.replace("$ErrorActionPreference = 'Stop'", """
function Get-Service { [pscustomobject]@{Status='Stopped'} }
function Restart-Service { throw 'Fixture must not start sshd' }
$ErrorActionPreference = 'Stop'
"""), encoding='utf-8')
        rendered = self.render(Path.home()).decode('utf-8')
        role = '$identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)'
        self.assertEqual(rendered.count(role), 1)
        hook = self.root / 'hook.ps1'
        hook.write_text(rendered.replace(role, '$false'), encoding='utf-8')
        harness = self.root / 'handoff.ps1'
        harness.write_text("""
param($Hook)
$env:PSModulePath = (Join-Path $PSHOME 'Modules')
function Start-Process($Verb, [switch]$Wait, [switch]$PassThru, $WorkingDirectory, $FilePath, $ArgumentList) {
    if ($Verb -ne 'RunAs' -or !$Wait -or !$PassThru) { throw 'unexpected elevation handoff' }
    Add-Content -LiteralPath $env:CALLS -Value 'handoff'
    $cli = $ArgumentList.Split(' ')
    & $FilePath @cli
    [pscustomobject]@{ExitCode=$LASTEXITCODE}
}
& $Hook
""", encoding='utf-8')
        env = dict(os.environ, FIXTURE_SSH=str(self.ssh), FIXTURE_VALIDATOR=str(self.validator),
                   CALLS=str(self.calls), CHECKS=str(self.checks), VALIDATE='invalid')
        command = [PS, '-NoProfile', '-NonInteractive', '-File', harness, hook]
        refused = run(command, env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b'validation failed', refused.stderr)
        self.assertFalse(self.target.exists())
        env['VALIDATE'] = ''
        for _ in range(2):
            result = run(command, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.target.read_bytes(), self.desired)
        self.assertEqual(self.calls.read_text().splitlines(), ['handoff', 'handoff'])

    def test_replacement_preserves_protected_dacl(self):
        self.target.write_bytes(b'old')
        protected = run(['icacls', self.target, '/inheritance:d'])
        self.assertEqual(protected.returncode, 0, protected.stderr)
        saved = self.root / 'security.txt'

        def dacl():
            result = run(['icacls', self.target, '/save', saved])
            self.assertEqual(result.returncode, 0, result.stderr)
            return saved.read_bytes()

        before = dacl()
        self.sync()
        self.assertEqual(dacl(), before)

    def test_missing_config_and_stopped_service(self):
        self.sync(state='Stopped')
        self.assertEqual(self.target.read_bytes(), self.desired)
        self.assertFalse(self.calls.exists())

    def test_failed_checks_preserve_live_config_and_service(self):
        self.target.write_bytes(b'old')
        for failure in ('invalid', 'wrong-match'):
            with self.subTest(failure=failure):
                self.sync(code=2, validate=failure)
                self.assertEqual(self.target.read_bytes(), b'old')
                self.assertFalse(self.calls.exists())
                self.assertEqual(list(self.ssh.iterdir()), [self.target])

    def test_restart_failure_restores_original_and_reports_recovery_status(self):
        for restart, code in [('fail-once', 3), ('always-fail', 4)]:
            with self.subTest(restart=restart):
                self.target.write_bytes(b'previous')
                self.calls.unlink(missing_ok=True)
                self.sync(code=code, restart=restart)
                self.assertEqual(self.target.read_bytes(), b'previous')
                self.assertEqual(self.calls.read_text().splitlines(), ['restart', 'restart'])
                self.assertEqual(list(self.ssh.iterdir()), [self.target])


if __name__ == '__main__':
    unittest.main()
