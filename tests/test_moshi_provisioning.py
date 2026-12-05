"""Exercise the standalone DSC scripts with an offline installer and a disposable registry key."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import uuid
from pathlib import Path

if os.name == 'nt':
    import winreg

ROOT = Path(__file__).resolve().parents[1]
RUN = r'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
PS = shutil.which('powershell.exe')


def resource():
    doc = (ROOT / 'configuration.dsc.yaml').read_text('utf-8')
    block = re.search(r'(?ms)^    - resource: PSDscResources/Script\n      id: MoshiHook\n'
                      r'(.*?)(?=^    (?:#|- resource:)|\Z)', doc)[1]
    scripts = {name: textwrap.dedent(body) for name, body in re.findall(
        r'(?m)^        (TestScript|SetScript|GetScript): \|\n((?:(?:^          .*|^)\n)+)', block)}
    return block, scripts


class MoshiDeclarationTests(unittest.TestCase):
    def test_self_contained_current_user_resource(self):
        block, scripts = resource()
        self.assertIn('securityContext: current', block)
        self.assertEqual(set(scripts), {'GetScript', 'TestScript', 'SetScript'})
        self.assertNotRegex(block, r'(?i)Invoke-Expression|\biex\b|\bversion\b|\btoken\b')


@unittest.skipUnless(os.name == 'nt' and PS, 'requires Windows PowerShell and HKCU')
class MoshiProvisioningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="moshi dsc '")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.exe = self.root / r'Programs\Moshi Hook\bin\moshi-hook.exe'
        self.command = f'"{self.exe}" serve'
        self.subkey = rf'Software\chezmoi-moshi-test-{uuid.uuid4()}'
        self.key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.subkey)
        self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, self.subkey)
        self.addCleanup(self.key.Close)
        _, self.scripts = resource()
        # Redirect only the actual Run key and external service invocation. Use
        # the real registry provider and installer child process (with fake bytes).
        for name, body in self.scripts.items():
            self.assertEqual(body.count(RUN), 1)
            self.scripts[name] = body.replace(RUN, 'HKCU:\\' + self.subkey)
        self.assertEqual(self.scripts['SetScript'].count('& $exe service install'), 1)
        self.scripts['SetScript'] = self.scripts['SetScript'].replace('& $exe service install', 'Invoke-FixtureService $exe service install')
        (self.root / 'offline.ps1').write_text(r'''
param([string]$Cdn, [string]$InstallDir='wrong', [switch]$SkipService)
if ($Cdn -cne 'https://cdn.getmoshi.app' -or $InstallDir -cne '' -or !$SkipService) { throw 'Unexpected installer options' }
Add-Content -LiteralPath $env:FIXTURE_CALLS -Value 'install'
if ($env:FIXTURE_MODE -eq 'installer-error') { exit 11 }
if ($env:FIXTURE_MODE -ne 'no-binary') {
    New-Item -ItemType Directory -Force -Path (Split-Path $env:FIXTURE_EXE) | Out-Null
    Set-Content -LiteralPath $env:FIXTURE_EXE -Value 'not executable'
}
''', encoding='utf-8')

    def scenario(self, actions, *, mode='', error=None):
        script = self.root / 'scenario.ps1'
        script.write_text(r'''
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Invoke-WebRequest($Uri, $OutFile, [switch]$UseBasicParsing) {
    if ($Uri -cne 'https://getmoshi.app/install.ps1') { throw 'Wrong installer URL' }
    Copy-Item -LiteralPath (Join-Path $env:TEMP 'offline.ps1') -Destination $OutFile
}
function Invoke-FixtureService($exe) {
    if ($exe -cne $env:FIXTURE_EXE -or ($args -join ' ') -cne 'service install') { throw 'Wrong service command' }
    Add-Content -LiteralPath $env:FIXTURE_CALLS -Value 'service'
    $global:LASTEXITCODE = 0
    switch ($env:FIXTURE_MODE) {
        'service-error' { $global:LASTEXITCODE = 17; return }
        'no-entry'      { return }
        'wrong-entry'   { $value = '"C:\other\moshi-hook.exe" serve' }
        default         { $value = '"{0}" serve' -f $exe }
    }
    New-ItemProperty $env:FIXTURE_KEY -Name MoshiHook -Value $value -PropertyType String -Force | Out-Null
}
''' + '\n'.join('& {\n' + self.scripts[name] + '\n} | ConvertTo-Json -Compress'
                for name in actions.split()), encoding='utf-8')
        env = {**os.environ, 'LOCALAPPDATA': str(self.root), 'USERPROFILE': str(self.root),
               'TEMP': str(self.root), 'TMP': str(self.root), 'FIXTURE_EXE': str(self.exe),
               'FIXTURE_CALLS': str(self.root / 'calls'), 'FIXTURE_KEY': 'HKCU:\\' + self.subkey,
               'FIXTURE_MODE': mode}
        p = subprocess.run([PS, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', script],
                           cwd=self.root, env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(list(self.root.glob('moshi-install-*.ps1')), [])
        if error:
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(error, p.stderr)
        else:
            self.assertEqual(p.returncode, 0, p.stderr)
        return [json.loads(line) for line in p.stdout.splitlines()]

    def test_fresh_install_and_healthy_repeat(self):
        winreg.SetValueEx(self.key, 'MoshiHook', 0, winreg.REG_SZ, self.command)
        self.assertEqual(self.scenario('GetScript TestScript'), [{'Result': 'NotInstalled'}, False])
        winreg.DeleteValue(self.key, 'MoshiHook')
        self.assertEqual(self.scenario('SetScript GetScript TestScript SetScript'), [{'Result': 'Registered'}, True])
        self.assertEqual((self.root / 'calls').read_text().splitlines(), ['install', 'service'])
        self.assertEqual(winreg.QueryValueEx(self.key, 'MoshiHook'), (self.command, winreg.REG_SZ))

    def test_repair_only_registration(self):
        self.exe.parent.mkdir(parents=True)
        self.exe.touch()
        winreg.SetValueEx(self.key, 'OtherApp', 0, winreg.REG_SZ, self.command)
        for value, kind in [(None, None), (self.command, winreg.REG_MULTI_SZ), (self.command, winreg.REG_EXPAND_SZ),
                            (f'"{self.exe}" status', winreg.REG_SZ), (self.command + ' --extra', winreg.REG_SZ),
                            (r'"C:\other\moshi-hook.exe" serve', winreg.REG_SZ)]:
            with self.subTest(value=value, kind=kind):
                if kind:
                    winreg.SetValueEx(self.key, 'MoshiHook', 0, kind, [value] if kind == winreg.REG_MULTI_SZ else value)
                self.assertEqual(self.scenario('GetScript TestScript SetScript TestScript SetScript'),
                                 [{'Result': 'LogonRegistrationNeeded'}, False, True])
                self.assertEqual((self.root / 'calls').read_text().splitlines(), ['service'])
                (self.root / 'calls').unlink()
        self.assertEqual(winreg.QueryValueEx(self.key, 'OtherApp')[0], self.command)

    def test_installer_and_registration_failures_are_reported(self):
        for mode, error in [('installer-error', 'Moshi installer failed'), ('no-binary', 'installer did not create'),
                            ('service-error', 'Moshi service install failed (exit 17)'),
                            ('no-entry', 'did not register the expected'), ('wrong-entry', 'did not register the expected')]:
            with self.subTest(mode=mode):
                self.scenario('SetScript', mode=mode, error=error)
                self.assertEqual(self.scenario('TestScript'), [False])


if __name__ == '__main__':
    unittest.main()
