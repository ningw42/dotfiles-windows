"""Exercise the Scoop DSC resources without installing fonts or contacting GitHub."""

import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PS = shutil.which('powershell.exe') or shutil.which('pwsh')


def resource(name):
    doc = (ROOT / 'configuration.dsc.yaml').read_text('utf-8')
    body = re.search(rf'(?ms)^      id: {name}\n(.*?)(?=^    - resource:|\Z)', doc)[1]
    scripts = {key: textwrap.dedent(code) for key, code in re.findall(
        r'(?m)^        (TestScript|SetScript|GetScript): \|\n((?:^          .*\n)+)', body)}
    return body, scripts


@unittest.skipUnless(PS, 'requires PowerShell')
class FontProvisioningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='font dsc ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        shims = self.root / 'scoop/shims'
        shims.mkdir(parents=True)
        (shims / 'git.ps1').write_text(r'''
switch ($args[2]) {
    'config' { if ($wrongOrigin) { 'https://example.org/bucket' } else { 'https://github.com/ningw42/scoop-bucket' } }
    'ls-remote' { if ($offline) { exit 1 }; "new`tHEAD" }
    'rev-parse' { Get-Content -LiteralPath "$($args[1])/.git/HEAD" }
    default { throw "Unexpected git command: $args" }
}
exit 0
''', encoding='utf-8')
        (shims / 'scoop.ps1').write_text(r'''
Add-Content -LiteralPath "$env:USERPROFILE/calls" -Value ($args -join ' ')
if ($fail) { exit 23 }
if ($skip) { exit 0 }
$base = "$env:USERPROFILE/scoop"
$bucket = "$base/buckets/personal"
if ($args[0] -eq 'bucket' -or $args.Count -eq 1) {
    $null = New-Item -Type Directory -Force -Path "$bucket/.git", "$bucket/bucket"
    Set-Content "$bucket/.git/HEAD" 'new'
    foreach ($name in 'iosevkata', 'sarasa-fixed-sc') {
        Set-Content "$bucket/bucket/$name.json" '{"version":"2.0"}'
    }
} else {
    $name = $args[1] -replace '^personal/', ''
    $dest = "$base/apps/$name/current"
    $null = New-Item -Type Directory -Force -Path $dest
    Set-Content "$dest/scoop-install.json" '{"bucket":"personal"}'
    Copy-Item "$bucket/bucket/$name.json" "$dest/scoop-manifest.json" -Force
}
exit 0
''', encoding='utf-8')
        self.script = self.root / 'scenario.ps1'
        self.prelude = "$ErrorActionPreference = 'Stop'\n$env:USERPROFILE = $PSScriptRoot\n"
        for name in ('ScoopBucketPersonal', 'ScoopFonts'):
            body, scripts = resource(name)
            if name == 'ScoopFonts':
                self.assertIn('- ScoopBucketPersonal\n', body)
                self.assertIn('- ScoopYaziDeps\n', body)
                self.assertIn('securityContext: current', body)
            for key, code in scripts.items():
                code = code.replace('scoop.cmd', 'scoop.ps1').replace('git.exe', 'git.ps1')
                self.prelude += f'function {key}-{name} {{\n{code}\n}}\n'

    def run_ps(self, code, error=None):
        self.script.write_text(self.prelude + code, 'utf-8')
        result = subprocess.run(
            [PS, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned', '-File', self.script],
            cwd=self.root, text=True, capture_output=True, timeout=20,
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_fresh_then_repeat(self):
        self.assertEqual(self.run_ps('''
TestScript-ScoopBucketPersonal
SetScript-ScoopBucketPersonal
TestScript-ScoopBucketPersonal
TestScript-ScoopFonts
SetScript-ScoopFonts
TestScript-ScoopFonts
SetScript-ScoopFonts
(GetScript-ScoopFonts).Result
'''), ['False', 'True', 'False', 'True', 'Installed'])
        self.assertEqual((self.root / 'calls').read_text().splitlines(), [
            'bucket add personal https://github.com/ningw42/scoop-bucket',
            'install personal/iosevkata', 'install personal/sarasa-fixed-sc'])

    def test_refresh_existing_bucket_and_only_update_outdated_font(self):
        self.assertEqual(self.run_ps('''
SetScript-ScoopBucketPersonal
SetScript-ScoopFonts
Set-Content scoop/buckets/personal/.git/HEAD 'old'
Set-Content scoop/apps/iosevkata/current/scoop-manifest.json '{"version":"1.0"}'
$offline = $true
TestScript-ScoopBucketPersonal
$offline = $false
TestScript-ScoopBucketPersonal
SetScript-ScoopBucketPersonal
TestScript-ScoopFonts
SetScript-ScoopFonts
TestScript-ScoopFonts
'''), ['True', 'False', 'False', 'True'])
        self.assertEqual((self.root / 'calls').read_text().splitlines()[3:], ['update', 'update iosevkata'])

    def test_refuses_unexpected_personal_bucket_origin(self):
        self.run_ps('SetScript-ScoopBucketPersonal; $wrongOrigin = $true; TestScript-ScoopBucketPersonal',
                    'does not point to ningw42/scoop-bucket')

    def test_nonzero_exit_and_silent_update_failure(self):
        self.run_ps('SetScript-ScoopBucketPersonal; $fail = $true; SetScript-ScoopFonts', 'exit 23')
        self.run_ps('''
SetScript-ScoopFonts
Set-Content scoop/apps/iosevkata/current/scoop-manifest.json '{"version":"1.0"}'
$skip = $true
SetScript-ScoopFonts
''', 'did not install personal/iosevkata')

    def test_does_not_update_a_same_named_app_from_another_bucket(self):
        self.run_ps('''
SetScript-ScoopBucketPersonal
SetScript-ScoopFonts
Set-Content scoop/apps/iosevkata/current/scoop-install.json '{"bucket":"other"}'
SetScript-ScoopFonts
''', 'not from the personal bucket')
