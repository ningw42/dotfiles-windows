"""Render the real agent configs with and without a fake native Moshi executable."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from llm_test_support import CHEZMOI, POWERSHELL, prepare_source, render_template


CHANGE_HOOK = ".chezmoiscripts/run_onchange_before_moshi-integrations.ps1.tmpl"
CSC = Path(os.environ.get("SystemRoot", "/")) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"


def expected_hooks(exe):
    """Independent examples of exactly what we append to each agent's config."""
    command = f'cmd.exe /d /c call "{exe}" '
    handler = {"type": "command", "command": command + "claude-hook", "shell": "powershell", "async": True}
    background = [{"hooks": [handler]}]
    questions = [{"matcher": matcher, "hooks": [handler]} for matcher in ("AskUserQuestion", "ExitPlanMode")]
    return {
        "claude": {
            "Notification": [{"matcher": "permission_prompt", "hooks": [handler]}],
            "PermissionRequest": [{"hooks": [{**handler, "async": False}]}],
            "PostToolUse": questions, "PreToolUse": questions,
            "SessionEnd": background, "SessionStart": background, "Stop": background, "UserPromptSubmit": background,
        },
        "codex": {event: [{"hooks": [{"command": command + "codex-hook", "type": "command"}]}]
                  for event in ("PermissionRequest", "SessionStart", "Stop", "UserPromptSubmit")},
    }


def trust(group, event_name):
    # Codex 0.174 hooks/list: hash the normalized declaration's canonical UTF-8 bytes.
    normalized = {**group, "event_name": event_name,
                  "hooks": [{"async": False, "timeout": 600, **h} for h in group["hooks"]]}
    data = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"trusted_hash": "sha256:" + hashlib.sha256(data.encode()).hexdigest()}


def prepare_future_contract(source):
    """Model a reviewed upstream release that adds two PreToolUse groups (not a copy of the hook table)."""
    prepare_source(source)
    contract = source / ".chezmoitemplates/moshi/hooks"
    contract.rename(contract.with_name("current-hooks"))
    contract.write_text('''{{- $hooks := includeTemplate "moshi/current-hooks" . | mustFromJson -}}
{{- if and .executable (eq .target "codex") -}}
{{- $groups := index $hooks "Stop" -}}
{{- $_ := set $hooks "PreToolUse" (concat $groups (list (dict "matcher" "Bash" "hooks" (index $groups 0).hooks))) -}}
{{- end -}}
{{- $hooks | mustToJson -}}''', encoding="utf-8")


@unittest.skipUnless(os.name == "nt" and CHEZMOI, "Windows and chezmoi required")
class MoshiDeclarationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="moshi declarations ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "profile 雪 & ‘smart’ quotes"
        self.local = self.home / "redirected local data"
        self.exe = self.home / "scoop/apps/moshi-hook/current/moshi-hook.exe"
        self.exe.parent.mkdir(parents=True)

    def render(self, path, **kwargs):
        return render_template(path, home=str(self.home), local_app_data=self.local, **kwargs)

    def configs(self):
        return (
            json.loads(self.render("dot_claude/settings.json.tmpl")),
            json.loads(self.render("dot_codex/hooks.json.tmpl"))["hooks"],
            tomllib.loads(self.render("dot_codex/config.toml.tmpl")),
        )

    def test_only_a_native_file_enables_declarations(self):
        probe = '{{ includeTemplate "moshi/executable" . }}'
        # An unrelated standalone install must not enable managed hooks.
        unmanaged = self.local / "Programs/Moshi Hook/bin/moshi-hook.exe"
        unmanaged.parent.mkdir(parents=True)
        unmanaged.touch()
        self.exe.mkdir()
        self.assertEqual(self.render(None, text=probe), "")
        self.exe.rmdir()
        self.exe.touch()  # a marker only; the resolver must not run it
        self.assertEqual(self.render(None, text=probe), str(self.exe))
        data = {"chezmoi": {"os": "linux", "homeDir": str(self.home)}}
        self.assertEqual(render_template(None, text=probe, local_app_data=self.local, extra_data=data), "")

    def test_install_appends_only_reviewed_handlers_and_trust(self):
        base_claude, base_hooks, base_config = self.configs()
        self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", base_claude["env"])
        self.assertNotIn("daemon_auto_start", base_config["features"])
        self.assertEqual(set(base_claude["hooks"]), {"PreToolUse", "Notification"})
        self.assertEqual(set(base_hooks), {"PreToolUse"})
        self.assertEqual(len(base_config["hooks"]["state"]), 1)

        self.exe.touch()
        # Never grant trust based on an existing/deployed hooks.json.
        deployed = self.home / ".codex/hooks.json"
        deployed.parent.mkdir()
        deployed.write_text(json.dumps({"hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "echo unrelated"}]},
        ]}}), encoding="utf-8")
        claude, hooks, config = self.configs()
        base_claude["env"]["CLAUDE_CODE_PLUGIN_DIRS"] = (self.home / ".claude/moshi-plugin").as_posix()
        expected = expected_hooks(self.exe)
        for event, groups in expected["claude"].items():
            base_claude["hooks"].setdefault(event, []).extend(groups)
        self.assertEqual(claude, base_claude)

        base_config["features"]["daemon_auto_start"] = False
        for event, groups in expected["codex"].items():
            installed = base_hooks.setdefault(event, [])
            name = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
            for group in groups:
                base_config["hooks"]["state"][f"{deployed}:{name}:{len(installed)}:0"] = trust(group, name)
                installed.append(group)
        self.assertEqual(hooks, base_hooks)
        self.assertEqual(config, base_config)

    def test_future_pretooluse_groups_follow_the_rtk_group_and_its_trust(self):
        self.exe.touch()
        with patch("llm_test_support.prepare_source", prepare_future_contract):
            _, hooks, config = self.configs()
        groups = hooks["PreToolUse"]
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0]["hooks"][0]["command"], "rtk hook codex")
        self.assertEqual(groups[1], hooks["Stop"][0])
        self.assertEqual(groups[2], {**groups[1], "matcher": "Bash"})
        for index, group in enumerate(groups):
            key = f'{self.home / ".codex/hooks.json"}:pre_tool_use:{index}:0'
            self.assertEqual(config["hooks"]["state"][key], trust(group, "pre_tool_use"))

    @unittest.skipUnless(POWERSHELL and CSC.is_file(), "PowerShell and Windows .NET Framework compiler required")
    def test_rendered_onchange_script_transports_declarations_and_tracks_their_changes(self):
        version = self.home / "version.cs"
        version.write_text('class Cli { static int Main(string[] a) { if (a.Length != 1 || a[0] != "version") '
                           'return 1; System.Console.WriteLine("fixture-version"); return 0; } }', encoding="utf-8")
        subprocess.run([CSC, "/nologo", f"/out:{self.exe}", version], cwd=self.home, check=True, capture_output=True, timeout=30)
        # A stable source path (also containing smart quotes) lets us compare the
        # actual run_onchange bodies and receive the real PowerShell -> Python stdin.
        source = self.home / "sources"
        receiver = source / ".chezmoitemplates/moshi/generate_hooks.py"
        receiver.parent.mkdir(parents=True)
        receiver.write_text("import sys\nassert len(sys.argv) == 1\nprint(sys.stdin.read().strip())\n", encoding="utf-8")
        data = {"chezmoi": {"homeDir": str(self.home), "destDir": str(self.home), "sourceDir": str(source), "os": "windows"}}

        def render_script():
            return render_template(CHANGE_HOOK, extra_data=data, local_app_data=self.local)

        def receive(script):
            path = self.home / "publish.ps1"
            path.write_text(script, encoding="utf-8")
            result = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", path, "-PythonExecutable", sys.executable],
                cwd=self.home, capture_output=True, check=True, timeout=30,
            )
            return json.loads(base64.b64decode(result.stdout.strip(), validate=True))

        script = render_script()
        self.assertEqual(script, render_script())
        # Default invocation must require Scoop's managed Python rather than bare PATH python.
        expected_python = (self.home / "scoop/apps/python/current/python.exe").as_posix()
        self.assertIn(base64.b64encode(expected_python.encode("utf-8")).decode("ascii"), script)
        path = self.home / "publish.ps1"
        path.write_text(script, encoding="utf-8")
        missing = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", path],
            cwd=self.home, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertNotEqual(missing.returncode, 0)
        unwrapped = re.sub(r"\r?\n\s*\|\s*", " ", re.sub(r"\x1b\[[0-9;]*m", "", missing.stderr))
        self.assertIn("Managed Python is missing", unwrapped)
        self.assertIn("/scoop/apps/python/current/python.exe", unwrapped)
        expected = {"exe": str(self.exe), "home": str(self.home), "hooks": expected_hooks(self.exe)}
        self.assertEqual(receive(script), expected)
        with patch("llm_test_support.prepare_source", prepare_future_contract):
            changed = render_script()
        self.assertNotEqual(script, changed)
        extra = expected["hooks"]["codex"]["Stop"][0]
        expected["hooks"]["codex"]["PreToolUse"] = [extra, {**extra, "matcher": "Bash"}]
        self.assertEqual(receive(changed), expected)


if __name__ == "__main__":
    unittest.main()
