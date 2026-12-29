"""Check Scoop provisioning and post-apply logon registration without starting Moshi."""

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import uuid
from pathlib import Path

from llm_test_support import CHEZMOI, POWERSHELL, REPO_ROOT, render_template

if os.name == 'nt':
    import winreg

DSC_PS = shutil.which('powershell.exe') or POWERSHELL
SERVICE = '.chezmoiscripts/run_after_moshi-service.ps1.tmpl'
EXE = 'scoop/apps/moshi-hook/current/moshi-hook.exe'
RUN = r'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'


def run_ps(shell, root, code, error=None):
    script = root / 'scenario.ps1'
    script.write_text("$ErrorActionPreference = 'Stop'\n" + code, encoding='utf-8-sig')
    p = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned', '-File', script],
                       env=dict(os.environ, USERPROFILE=str(root)), cwd=root, capture_output=True, text=True, timeout=30)
    if (p.returncode == 0) != (error is None) or (error and error not in p.stderr):
        raise AssertionError(f'exit {p.returncode}: {p.stderr}')
    return p.stdout.splitlines()


@unittest.skipUnless(DSC_PS, 'requires PowerShell')
class MoshiProvisioningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="moshi dsc ' ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        doc = (REPO_ROOT / 'configuration.dsc.yaml').read_text('utf-8')
        block = re.search(r'(?ms)^      id: ScoopMoshiHook\n(.*?)(?=^    - resource:)', doc)[1]
        self.assertIn('dependsOn:\n        - ScoopBucketPersonal\n', block)
        self.assertIn('securityContext: current', block)
        self.assertNotRegex(block, r'(?i)Invoke-WebRequest|install\.ps1|service install|HKCU:')
        self.actions = ''
        for name, body in re.findall(r'(?m)^        (\w+Script): \|\n((?:^          .*\n)+)', block):
            self.actions += f'function {name} {{\n{textwrap.dedent(body)}\n}}\n'
        spy = self.root / 'scoop/shims/scoop.ps1'
        spy.parent.mkdir(parents=True)
        spy.write_text('''
Add-Content "$env:USERPROFILE/calls" ($args -join ' ')
if ($fail) { exit 23 }
if ($skip) { exit 0 }
$dest = "$env:USERPROFILE/scoop/apps/moshi-hook/current"
$null = New-Item -ItemType Directory -Force -Path $dest
Set-Content "$dest/scoop-install.json" '{"bucket":"personal"}'
Set-Content "$dest/moshi-hook.exe" 'fixture'
exit 0
''', encoding='utf-8')
        self.actions = self.actions.replace('scoop.cmd', 'scoop.ps1')

    def test_fresh_install_repeat_and_wrong_bucket(self):
        self.assertEqual(run_ps(DSC_PS, self.root, self.actions + '''
TestScript; (GetScript).Result; SetScript; TestScript; (GetScript).Result; SetScript
Set-Content scoop/apps/moshi-hook/current/scoop-install.json '{"bucket":"other"}'
TestScript
'''), ['False', 'NotInstalled', 'True', 'Installed', 'False'])
        run_ps(DSC_PS, self.root, self.actions + 'SetScript', 'not from the personal bucket')
        self.assertEqual((self.root / 'calls').read_text().splitlines(), ['install personal/moshi-hook'])

    def test_scoop_errors_and_missing_executable(self):
        run_ps(DSC_PS, self.root, self.actions + '$fail = $true; SetScript', 'exit 23')
        run_ps(DSC_PS, self.root, self.actions + '$skip = $true; SetScript', 'Missing Scoop executable')


@unittest.skipUnless(os.name == 'nt' and CHEZMOI and POWERSHELL, 'requires Windows, chezmoi and pwsh')
class MoshiServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="moshi run ' ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exe = self.root / EXE
        self.exe.parent.mkdir(parents=True)
        self.exe.touch()
        self.command = f'"{self.exe}" serve'
        self.subkey = rf'Software\chezmoi-moshi-test-{uuid.uuid4()}'
        self.key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.subkey)
        self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, self.subkey)
        self.addCleanup(self.key.Close)
        body = render_template(SERVICE, home=self.root)
        self.assertEqual(body.count(RUN), 1)
        self.assertEqual(body.count('& $exe service install'), 1)
        # Only the disposable key and fixture service are reachable in this script.
        self.body = body.replace(RUN, 'HKCU:\\' + self.subkey).replace('& $exe service install', 'Register-Fixture $exe')
        self.body = re.sub(r'if \(\$identity\.IsInRole\(.*\)\)', 'if ($elevated)', self.body)

    def test_absent_binary_or_scratch_destination_skips_startup(self):
        self.assertFalse(render_template(SERVICE, home=self.root, dest_dir=self.root / 'other').strip())
        self.exe.unlink()
        self.assertFalse(render_template(SERVICE, home=self.root).strip())

    def test_repair_and_repeat_preserve_other_entries(self):
        winreg.SetValueEx(self.key, 'OtherApp', 0, winreg.REG_SZ, 'keep')
        code = r'''
function Register-Fixture($path) {
    $global:LASTEXITCODE = 0
    Add-Content ./calls $path
    New-ItemProperty 'HKCU:\KEY' -Name MoshiHook -Value ('"{0}" serve' -f $path) -PropertyType String -Force
}
'''.replace('KEY', self.subkey) + ('& {\n' + self.body + '\n}\n') * 2
        for value, kind in [(None, None), (self.command, winreg.REG_EXPAND_SZ), ('"C:\\wrong.exe" serve', winreg.REG_SZ)]:
            if value:
                winreg.SetValueEx(self.key, 'MoshiHook', 0, kind, value)
            run_ps(POWERSHELL, self.root, code)
            self.assertEqual(winreg.QueryValueEx(self.key, 'MoshiHook'), (self.command, winreg.REG_SZ))
            self.assertEqual((self.root / 'calls').read_text().splitlines(), [str(self.exe)])
            (self.root / 'calls').unlink()
        self.assertEqual(winreg.QueryValueEx(self.key, 'OtherApp')[0], 'keep')

    def test_fails_on_elevation_service_error_or_silent_registration_failure(self):
        run_ps(POWERSHELL, self.root, '$elevated = $true\n' + self.body, 'non-elevated')
        for status, error in [(17, 'exit 17'), (0, 'did not register')]:
            code = f'function Register-Fixture {{ $global:LASTEXITCODE = {status} }}\n' + self.body
            run_ps(POWERSHELL, self.root, code, error)


if __name__ == '__main__':
    unittest.main()
