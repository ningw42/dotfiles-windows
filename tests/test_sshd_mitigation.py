"""Exercise the WinGet Script resource against a disposable HKCU key, never HKLM or sshd."""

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
MANIFEST = ROOT / 'configuration.dsc.yaml'
ID = 'OpenSSHServerJunctionCompatibility'
IMAGE_KEY = r'HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\sshd.exe'
PS = shutil.which('powershell.exe')


def resource(identifier):
    match = re.search(rf'(?ms)^      id: {identifier}\n(.*?)(?=^    - resource:|\Z)', MANIFEST.read_text('utf-8'))
    if not match:
        raise AssertionError(f'Missing DSC resource: {identifier}')
    return match[1]


class ServiceOrderingTests(unittest.TestCase):
    def test_policy_is_elevated_and_precedes_service_start(self):
        block = resource(ID)
        self.assertIn('securityContext: elevated', block)
        self.assertIn('        - OpenSSHServerFirewall\n', block)
        self.assertIn('        - OpenSSHServerDefaultShell\n', block)
        self.assertIn(f'        - {ID}\n', resource('OpenSSHServerService'))


@unittest.skipUnless(os.name == 'nt' and PS, 'requires Windows PowerShell')
class SshdMitigationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'fixture.ps1'
        self.subkey = rf'Software\chezmoi-sshd-test-{uuid.uuid4()}'
        self.key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.subkey)
        self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, self.subkey)
        self.addCleanup(self.key.Close)
        self.scripts = {}
        for name, body in re.findall(r'(?m)^        (TestScript|SetScript|GetScript): \|\n((?:^          .*\n)+)', resource(ID)):
            self.assertEqual(body.count(IMAGE_KEY), 1)
            body = body.replace(IMAGE_KEY, 'HKEY_CURRENT_USER\\' + self.subkey)
            self.assertNotRegex(body, r'(?i)HKEY_LOCAL_MACHINE|HKLM')
            self.scripts[name] = textwrap.dedent(body)
        self.assertEqual(set(self.scripts), {'TestScript', 'SetScript', 'GetScript'})

    def scenario(self, state, *actions):
        self.path.write_text("$ErrorActionPreference = 'Stop'\n"
                             "function Get-Service($Name) { if ($Name -ne 'sshd') { throw 'wrong service' }; "
                             "[pscustomobject]@{Status=$env:FIXTURE_STATE} }\n"
                             "function Restart-Service($Name) { if ($Name -ne 'sshd') { throw 'wrong service' }; 'restart' }\n"
                             + '\n'.join('& {\n' + self.scripts[action] + '\n}' for action in actions), 'utf-8')
        result = subprocess.run([PS, '-NoProfile', '-NonInteractive', '-File', self.path],
                                env={**os.environ, 'FIXTURE_STATE': state}, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_merge_repairs_only_installer_bit_and_restarts_running_service_once(self):
        state = bytes(range(18)) + b'\x95\xab\xcd'
        winreg.SetValueEx(self.key, 'MitigationOptions', 0, winreg.REG_BINARY, state)
        self.assertEqual(self.scenario('Running', 'TestScript', 'SetScript', 'TestScript', 'SetScript'), ['False', 'restart', 'True'])
        self.assertEqual(winreg.QueryValueEx(self.key, 'MitigationOptions'), (state[:18] + b'\x85' + state[19:], winreg.REG_BINARY))

    def test_upstream_mask_is_cleared_without_starting_stopped_service(self):
        winreg.SetValueEx(self.key, 'MitigationOptions', 0, winreg.REG_BINARY, bytes(18) + b'\x10')
        self.assertEqual(self.scenario('Stopped', 'TestScript', 'SetScript', 'TestScript'), ['False', 'True'])
        self.assertEqual(winreg.QueryValueEx(self.key, 'MitigationOptions')[0], bytes(19))

    def test_no_opt_in_does_not_create_or_replace_a_value(self):
        self.assertEqual(self.scenario('Running', 'TestScript', 'SetScript'), ['True'])
        with self.assertRaises(FileNotFoundError):
            winreg.QueryValueEx(self.key, 'MitigationOptions')
        for kind, value in [(winreg.REG_QWORD, 17), (winreg.REG_BINARY, b'\xff' * 8)]:
            with self.subTest(kind=kind):
                winreg.SetValueEx(self.key, 'MitigationOptions', 0, kind, value)
                self.assertEqual(self.scenario('Running', 'TestScript', 'SetScript'), ['True'])
                self.assertEqual(winreg.QueryValueEx(self.key, 'MitigationOptions'), (value, kind))
