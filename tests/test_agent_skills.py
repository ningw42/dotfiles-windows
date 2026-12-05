"""Behavioral and repository-integration tests for unified dynamic agent skill publication.

All publisher mutations use real isolated temporary directories (including paths
with spaces, quotes, smart quotes, and non-ASCII characters). Only external
binary execution is substituted at the BinaryRunner port.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote


REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(TESTS_ROOT))
import llm_test_support  # noqa: E402
import manage_skills as publisher  # noqa: E402


CHEZMOI = llm_test_support.CHEZMOI
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003

STORE_REL = ".local/share/llm-agents/skill-store"
SOURCES_REL = f"{STORE_REL}/sources"
RECEIPT_REL = f"{STORE_REL}/.skill-publisher.json"
LOCK_REL = f"{STORE_REL}/.skill-publisher.lock"
WORK_REL = f"{STORE_REL}/.skill-publisher-work"

TARGET_ROOTS = {
    "agents": ".agents/skills",
    "claude": ".claude/skills",
    "codex": ".codex/skills",
}

# Independent contract table, not imported from the production checker.
EXPECTED_MATT_DEPENDENCIES = {
    "grill-me": ("grilling",),
    "grill-with-docs": ("grilling", "domain-modeling"),
    "tdd": ("codebase-design",),
    "implement": ("code-review", "tdd"),
    "implement-spec": ("code-review", "tdd", "setup-matt-pocock-skills"),
    "improve-codebase-architecture": ("codebase-design", "grilling", "domain-modeling"),
    "retro": ("writing-for-agents",),
    "wayfinder": (
        "grilling",
        "domain-modeling",
        "research",
        "prototype",
        "setup-matt-pocock-skills",
    ),
    "code-review": ("setup-matt-pocock-skills",),
    "to-spec": ("setup-matt-pocock-skills",),
    "to-tickets": ("setup-matt-pocock-skills",),
    "triage": ("grilling", "domain-modeling", "setup-matt-pocock-skills"),
}


def create_verified_junction(testcase, link: Path, target: Path) -> None:
    """Create a real Windows NTFS junction; never silently substitute a symlink."""

    if os.name != "nt":
        testcase.skipTest("NTFS junctions are Windows-only")
    link.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        testcase.skipTest(f"mklink /J unavailable: {res.stderr.strip() or res.stdout.strip()}")
    st = os.lstat(link)
    testcase.assertEqual(
        getattr(st, "st_reparse_tag", None),
        IO_REPARSE_TAG_MOUNT_POINT,
        f"expected NTFS mount-point junction at {link}",
    )


def canonical_json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def inventory_digest(files):
    inventory = [
        [name, executable, hashlib.sha256(data).hexdigest()]
        for name, (data, executable) in sorted(files.items())
    ]
    return hashlib.sha256(canonical_json_bytes(inventory)).hexdigest()


def scan_regular_tree(root):
    result = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise AssertionError(f"unexpected link in regular tree: {path}")
        if path.is_file():
            result[relative] = (path.read_bytes(), bool(st.st_mode & 0o111))
    return result


def snapshot_entry(path):
    """Return a byte/target snapshot without following links."""

    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        return ("link", os.readlink(path))
    if stat.S_ISREG(st.st_mode):
        return ("file", path.read_bytes(), bool(st.st_mode & 0o111))
    if not stat.S_ISDIR(st.st_mode):
        return ("other", stat.S_IFMT(st.st_mode))
    entries = {}
    with os.scandir(path) as iterator:
        for entry in sorted(iterator, key=lambda item: item.name):
            entries[entry.name] = snapshot_entry(Path(entry.path))
    return ("directory", entries)


def managed_snapshot(home):
    return {
        "store": snapshot_entry(home / STORE_REL),
        "agents": snapshot_entry(home / ".agents" / "skills"),
        "claude": snapshot_entry(home / ".claude" / "skills"),
        "codex": snapshot_entry(home / ".codex" / "skills"),
    }


def path_mtimes(path):
    result = {}
    if not os.path.lexists(path):
        return result

    def visit(current, relative):
        st = os.lstat(current)
        result[relative] = st.st_mtime_ns
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            with os.scandir(current) as iterator:
                for entry in sorted(iterator, key=lambda item: item.name):
                    child_relative = f"{relative}/{entry.name}" if relative else entry.name
                    visit(Path(entry.path), child_relative)

    visit(path, "")
    return result


def directory_symlinks_available():
    with tempfile.TemporaryDirectory(prefix="skill-symlink-probe-") as temporary:
        root = Path(temporary)
        target = root / "target"
        link = root / "link"
        target.mkdir()
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
            return link.is_symlink()
        except (NotImplementedError, OSError):
            return False


SYMLINKS_AVAILABLE = directory_symlinks_available()
SYMLINK_REASON = "directory symlinks are unavailable for isolated publication tests"


def normalized_link_target(path):
    """Normalize Windows' extended namespace spelling without resolving a link."""

    value = os.readlink(path)
    if os.name == "nt":
        folded = value.casefold()
        if folded.startswith("\\\\?\\unc\\"):
            value = "\\\\" + value[8:]
        elif folded.startswith("\\??\\unc\\"):
            value = "\\\\" + value[8:]
        elif folded.startswith("\\\\?\\") or folded.startswith("\\??\\"):
            value = value[4:]
        return os.path.normcase(value.replace("/", "\\"))
    return value


def skill_bytes(name, *, description="fixture skill", body="body\n", bom=False, crlf=False):
    newline = "\r\n" if crlf else "\n"
    text = (
        f"---{newline}"
        f"name: {name}{newline}"
        f"description: {description}{newline}"
        f"---{newline}"
        f"{body.replace(chr(10), newline)}"
    )
    data = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + data) if bom else data


def write_bytes(path, data, *, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if executable:
        os.chmod(path, 0o755)
    return path


def write_skill(root, relative, name=None, **kwargs):
    relative_path = Path(relative)
    declared_name = name if name is not None else relative_path.name
    marker = root / relative_path / "SKILL.md" if relative != "." else root / "SKILL.md"
    write_bytes(marker, skill_bytes(declared_name, **kwargs))
    return marker


class FakeRunner:
    """In-memory BinaryRunner test double recording invocations cleanly."""

    def __init__(self, *, stdout_map=None, moshi_handler=None):
        self.stdout_map = dict(stdout_map or {})
        self.moshi_handler = moshi_handler
        self.stdout_calls = []
        self.moshi_calls = []

    def run_stdout(self, executable, args):
        self.stdout_calls.append((Path(executable), tuple(args)))
        key = Path(executable).name
        if key not in self.stdout_map:
            raise AssertionError(f"Unexpected stdout binary call: {executable} {args}")
        value = self.stdout_map[key]
        if callable(value):
            return value(Path(executable), tuple(args))
        if isinstance(value, Exception):
            raise value
        return value

    def run_moshi_install(self, executable, stage, targets):
        self.moshi_calls.append((Path(executable), Path(stage), tuple(targets)))
        if self.moshi_handler is None:
            raise AssertionError(f"Unexpected moshi-install call: {executable} {targets}")
        self.moshi_handler(Path(executable), Path(stage), tuple(targets))


class PublisherCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="agent-skills-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def source_root(self, source_id="example", suffix=None):
        name = suffix or source_id
        root = self.home / "inputs" / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    def archive_decl(self, root, **extra):
        return {"directory": root.relative_to(self.home).as_posix(), **extra}

    def simple_archive(self, source_id="example", skill_name="one", *, extra_files=None, **extra):
        root = self.source_root(source_id)
        write_skill(root, f"skills/{skill_name}", skill_name)
        for name, data in (extra_files or {}).items():
            write_bytes(root / name, data)
        return root, {"archives": {source_id: self.archive_decl(root, **extra)}}

    def publish(self, catalog, **kwargs):
        return publisher.publish(self.home, catalog, **kwargs)

    def require_symlinks(self):
        if not SYMLINKS_AVAILABLE:
            self.skipTest(SYMLINK_REASON)


class ArchivePublicationTests(PublisherCase):
    def test_universal_archive_publishes_to_central_store_and_agents_plus_claude_only(self):
        self.require_symlinks()
        root, catalog = self.simple_archive(
            extra_files={"LICENSE": b"MIT license\n", "skills/one/references/doc.md": b"doc\n"}
        )

        preview = self.publish(catalog, dry_run=True)
        self.assertFalse((self.home / STORE_REL).exists())
        self.assertFalse((self.home / ".agents").exists())
        self.assertFalse((self.home / ".claude").exists())

        report = self.publish(catalog)
        self.assertEqual(report.actions, preview.actions)
        self.assertEqual(dict(report.sources), {"example": ("one",)})
        self.assertEqual(report.skipped, ())
        self.assertEqual(report.removed, ())
        self.assertEqual(dict(report.targets), {"agents": ("one",), "claude": ("one",)})

        store_source = self.home / SOURCES_REL / "example"
        expected_target = store_source / "skills" / "one"
        self.assertEqual((store_source / "LICENSE").read_bytes(), b"MIT license\n")
        self.assertFalse((expected_target / "LICENSE").exists())
        self.assertEqual((expected_target / "SKILL.md").read_bytes(), (root / "skills/one/SKILL.md").read_bytes())
        self.assertEqual((expected_target / "references/doc.md").read_bytes(), b"doc\n")

        for alias in ("agents", "claude"):
            link = self.home / TARGET_ROOTS[alias] / "one"
            self.assertTrue(link.is_symlink())
            self.assertEqual(normalized_link_target(link), os.path.normcase(str(expected_target)))
            self.assertEqual(Path(normalized_link_target(link)).name, "one")

        # Universal archives never link into Codex, Copilot, or OpenCode roots.
        for unused in (".codex/skills/one", ".copilot/skills/one", ".config/opencode/skills/one"):
            self.assertFalse(os.path.lexists(self.home / unused))

        # No Claude marketplace or plugin manifest is synthesized.
        self.assertFalse(os.path.lexists(store_source / ".claude-plugin"))
        self.assertFalse(os.path.lexists(self.home / ".config/claude-code-chezmoi"))

        receipt = json.loads((self.home / RECEIPT_REL).read_text("utf-8"))
        self.assertEqual(set(receipt), {"schema", "sources"})
        self.assertEqual(receipt["schema"], 1)
        self.assertEqual(
            receipt["sources"]["example"]["digest"],
            inventory_digest(scan_regular_tree(store_source)),
        )
        self.assertEqual(
            receipt["sources"]["example"]["links"],
            {"agents": {"one": "skills/one"}, "claude": {"one": "skills/one"}},
        )

        # Idempotent no-op preserves timestamps.
        watched = [
            store_source,
            self.home / ".agents/skills/one",
            self.home / ".claude/skills/one",
            self.home / RECEIPT_REL,
            self.home / LOCK_REL,
        ]
        before = {str(p): path_mtimes(p) for p in watched}
        time.sleep(0.02)
        second = self.publish(catalog)
        self.assertEqual(second.actions, ())
        self.assertEqual({str(p): path_mtimes(p) for p in watched}, before)

    def test_filtered_archive_auto_retains_root_license_supports_marker_include_and_exclusions(self):
        self.require_symlinks()
        root = self.source_root("humanlayer")
        write_skill(root, "plugins/show-me/skills/show-me", "show-me")
        write_bytes(root / "plugins/show-me/skills/show-me/references/guide.md", b"guide\n")
        write_bytes(root / "plugins/show-me/skills/show-me/agents/openai.yaml", b"policy: off\n")
        write_skill(root, "plugins/other/skills/other", "other")
        write_bytes(root / "LICENSE", b"Apache-2.0\n")

        # Include only the skill marker; support tree is retained, exclusion wins,
        # and root LICENSE is preserved at store root without being listed in include.
        catalog = {
            "archives": {
                "humanlayer": self.archive_decl(
                    root,
                    include=["plugins/show-me/skills/show-me/SKILL.md"],
                    exclude=["plugins/show-me/skills/show-me/agents/openai.yaml"],
                )
            }
        }
        report = self.publish(catalog)
        self.assertEqual(dict(report.sources), {"humanlayer": ("show-me",)})

        store_source = self.home / SOURCES_REL / "humanlayer"
        skill_dir = store_source / "skills" / "show-me"
        self.assertEqual((store_source / "LICENSE").read_bytes(), b"Apache-2.0\n")
        self.assertEqual((skill_dir / "references/guide.md").read_bytes(), b"guide\n")
        self.assertFalse((skill_dir / "agents/openai.yaml").exists())
        self.assertFalse((skill_dir / "LICENSE").exists())
        self.assertFalse((store_source / "skills/other").exists())

        # Excluding LICENSE explicitly omits it from the store root.
        catalog["archives"]["humanlayer"]["exclude"].append("LICENSE")
        self.publish(catalog)
        self.assertFalse((store_source / "LICENSE").exists())

    def test_case_variant_root_license_or_license_dir_does_not_break_archive_publication(self):
        self.require_symlinks()
        root = self.source_root("case-lic")
        write_skill(root, "skills/one", "one")
        write_bytes(root / "license.md", b"lowercase license\n")
        write_bytes(root / "License/notice.txt", b"license subdir\n")
        report = self.publish({"archives": {"case-lic": self.archive_decl(root)}})
        self.assertEqual(dict(report.sources), {"case-lic": ("one",)})
        self.assertFalse((self.home / SOURCES_REL / "case-lic/LICENSE.md").exists())

        # Exact-case symlinked root LICENSE is still refused when not excluded.
        shutil.rmtree(root / "License")
        outside = self.root / "outside-license.txt"
        outside.write_bytes(b"outside\n")
        os.symlink(str(outside), str(root / "LICENSE"))
        with self.assertRaisesRegex(publisher.PublicationError, "symlink or reparse"):
            self.publish({"archives": {"case-lic": self.archive_decl(root)}}, dry_run=True)

    def test_catalog_file_rejects_unknown_top_level_toml_sections(self):
        cfg = self.root / "typo-catalog.toml"
        cfg.write_text(
            "[agent_skills.archives]\n"
            "[agent_skill.binaries.typo]\n"
            'executable = "foo.exe"\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(publisher.PublicationError, "unsupported top-level"):
            self.publish(cfg, dry_run=True)

    def test_root_skill_normalizes_directory_basename_without_injecting_root_license(self):
        self.require_symlinks()
        root = self.source_root("wrapper-repo")
        write_skill(root, ".", "root-skill")
        write_bytes(root / "references/info.md", b"info\n")
        write_bytes(root / "LICENSE", b"MIT\n")

        self.publish({"archives": {"wrapper-repo": self.archive_decl(root)}})
        store_source = self.home / SOURCES_REL / "wrapper-repo"
        expected_target = store_source / "skills" / "root-skill"
        self.assertEqual((store_source / "LICENSE").read_bytes(), b"MIT\n")
        self.assertEqual((expected_target / "references/info.md").read_bytes(), b"info\n")
        self.assertFalse((expected_target / "LICENSE").exists())
        for alias in ("agents", "claude"):
            link = self.home / TARGET_ROOTS[alias] / "root-skill"
            self.assertEqual(normalized_link_target(link), os.path.normcase(str(expected_target)))
            self.assertEqual(Path(normalized_link_target(link)).name, "root-skill")

    def test_unfiltered_plugin_and_marketplace_discovery_ignores_drafts_and_inert_templates(self):
        self.require_symlinks()
        # 1. Root plugin.json archive
        plugin_root = self.source_root("plug")
        for name in ("one", "two"):
            write_skill(plugin_root, f"skills/{name}", name)
        write_bytes(plugin_root / "skills/one/templates/example/SKILL.md", b"inert template\n")
        write_skill(plugin_root, "drafts/unlisted", "unlisted")
        write_bytes(plugin_root / "package.json", b'{"devDependencies":{"tooling":"1"}}')
        write_bytes(
            plugin_root / ".claude-plugin/plugin.json",
            canonical_json_bytes({"name": "plug", "skills": ["./skills/one", "./skills/two"]}),
        )

        # 2. Marketplace archive without root plugin.json
        market_root = self.source_root("mkt")
        for name in ("three", "four"):
            p = market_root / f"plugins/{name}"
            write_skill(p, f"skills/{name}", name)
            write_skill(p, f"drafts/unlisted-{name}", f"unlisted-{name}")
            write_bytes(p / ".claude-plugin/plugin.json", canonical_json_bytes({"name": name}))
        write_bytes(
            market_root / ".claude-plugin/marketplace.json",
            canonical_json_bytes({
                "name": "upstream",
                "plugins": [
                    {"name": "three", "source": "./plugins/three"},
                    {"name": "four", "source": "./plugins/four"},
                ],
            }),
        )
        write_bytes(market_root / "LICENSE.md", b"BSD\n")

        catalog = {
            "archives": {
                "plug": self.archive_decl(plugin_root),
                "mkt": self.archive_decl(market_root, exclude=["plugins/four"]),
            }
        }
        report = self.publish(catalog)
        self.assertEqual(dict(report.sources), {"mkt": ("three",), "plug": ("one", "two")})
        self.assertEqual(
            (self.home / SOURCES_REL / "plug/skills/one/templates/example/SKILL.md").read_bytes(),
            b"inert template\n",
        )
        self.assertEqual((self.home / SOURCES_REL / "mkt/LICENSE.md").read_bytes(), b"BSD\n")
        self.assertEqual(
            {p.name for p in (self.home / ".agents/skills").iterdir()},
            {"one", "two", "three"},
        )
        self.assertEqual(
            {p.name for p in (self.home / ".claude/skills").iterdir()},
            {"one", "two", "three"},
        )

    def test_archive_rejects_nested_skills_active_packages_lockfiles_and_bad_targets(self):
        nested = self.source_root(suffix="nested")
        write_skill(nested, "outer", "outer")
        write_skill(nested, "outer/inner", "inner")
        with self.assertRaisesRegex(publisher.PublicationError, "nested skill roots"):
            self.publish({"archives": {"ex": self.archive_decl(nested, include=["outer"])}}, dry_run=True)

        pkg = self.source_root(suffix="pkg")
        write_skill(pkg, "skills/one", "one")
        write_bytes(pkg / "skills/one/package.json", b'{"scripts":{"postinstall":"bad"}}')
        with self.assertRaisesRegex(publisher.PublicationError, "scripts"):
            self.publish({"archives": {"ex": self.archive_decl(pkg)}}, dry_run=True)

        lock = self.source_root(suffix="lock")
        write_skill(lock, "skills/one", "one")
        write_bytes(lock / "skills/one/package-lock.json", b"{}\n")
        with self.assertRaisesRegex(publisher.PublicationError, "lockfile"):
            self.publish({"archives": {"ex": self.archive_decl(lock)}}, dry_run=True)

        good, _ = self.simple_archive("good")
        for bad_targets, pattern in (
            (["agents", "codex"], "agents.*codex|duplicate"),
            ([], "nonempty"),
            (["copilot"], "unsupported target|unknown target"),
            (["agents", "agents"], "duplicate target"),
        ):
            with self.subTest(targets=bad_targets):
                with self.assertRaisesRegex(publisher.PublicationError, pattern):
                    self.publish(
                        {"archives": {"good": self.archive_decl(good, targets=bad_targets)}},
                        dry_run=True,
                    )

    def test_matt_and_custom_archive_requires_dependencies_are_enforced(self):
        root = self.source_root("mattpocock-skills")
        all_skills = sorted(
            set(EXPECTED_MATT_DEPENDENCIES)
            | {dep for deps in EXPECTED_MATT_DEPENDENCIES.values() for dep in deps}
        )
        for name in all_skills:
            write_skill(root, f"skills/{name}", name)

        # Complete closure succeeds
        report = self.publish(
            {"archives": {"mattpocock-skills": self.archive_decl(root)}}, dry_run=True
        )
        self.assertEqual(dict(report.sources), {"mattpocock-skills": tuple(all_skills)})

        def closure(start_skill):
            needed = set()
            stack = [start_skill]
            while stack:
                cur = stack.pop()
                if cur in needed:
                    continue
                needed.add(cur)
                stack.extend(EXPECTED_MATT_DEPENDENCIES.get(cur, ()))
            return sorted(needed)

        # Filtering to each skill's transitive closure minus one required companion fails closed.
        for skill, missing, pattern in (
            ("implement", "tdd", r"implement.*tdd"),
            ("implement-spec", "tdd", r"implement-spec.*tdd"),
            ("implement-spec", "code-review", r"implement-spec.*code-review"),
            ("implement-spec", "setup-matt-pocock-skills", r"requires selected skills.*setup-matt-pocock-skills"),
            ("retro", "writing-for-agents", r"retro.*writing-for-agents"),
            ("triage", "grilling", r"triage.*grilling"),
            ("wayfinder", "setup-matt-pocock-skills", r"wayfinder.*setup-matt-pocock-skills"),
        ):
            with self.subTest(skill=skill, missing=missing):
                selected = [f"skills/{name}" for name in closure(skill) if name != missing]
                with self.assertRaisesRegex(publisher.PublicationError, pattern):
                    self.publish(
                        {
                            "archives": {
                                "mattpocock-skills": self.archive_decl(root, include=selected)
                            }
                        },
                        dry_run=True,
                    )

        # Custom intra-source requires works on any archive source
        custom = self.source_root("custom")
        write_skill(custom, "skills/alpha", "alpha")
        write_skill(custom, "skills/beta", "beta")
        with self.assertRaisesRegex(publisher.PublicationError, "alpha.*beta"):
            self.publish(
                {
                    "archives": {
                        "custom": self.archive_decl(
                            custom,
                            include=["skills/alpha"],
                            requires={"alpha": ["beta"]},
                        )
                    }
                },
                dry_run=True,
            )


class BinaryStdoutPublicationTests(PublisherCase):
    def make_exe(self, base, relative):
        exe = base.joinpath(*relative.split("/"))
        return write_bytes(exe, b"fixture binary marker\n")

    def test_native_stdout_binary_publishes_with_defaults_and_custom_args(self):
        self.require_symlinks()
        self.make_exe(self.home, "scoop/apps/tool/current/tool.exe")
        native = skill_bytes("tool", description="Native CLI skill", body="# Tool\nUTF-8 café\n")
        runner = FakeRunner(stdout_map={"tool.exe": native})
        catalog = {
            "binaries": {
                "tool": {
                    "executable": "scoop/apps/tool/current/tool.exe",
                }
            }
        }

        report = self.publish(catalog, runner=runner)
        self.assertEqual(len(runner.stdout_calls), 1)
        self.assertEqual(runner.stdout_calls[0][1], ("--skill",))
        self.assertEqual(dict(report.sources), {"tool": ("tool",)})
        self.assertEqual(dict(report.targets), {"agents": ("tool",), "claude": ("tool",)})

        target = self.home / SOURCES_REL / "tool/skills/tool"
        self.assertEqual((target / "SKILL.md").read_bytes(), native)
        for alias in ("agents", "claude"):
            link = self.home / TARGET_ROOTS[alias] / "tool"
            self.assertTrue(link.is_symlink())
            self.assertEqual(normalized_link_target(link), os.path.normcase(str(target)))
        for unused in (".codex/skills/tool", ".copilot/skills/tool", ".config/opencode/skills/tool"):
            self.assertFalse(os.path.lexists(self.home / unused))

        # Custom args are forwarded verbatim.
        catalog["binaries"]["tool"]["args"] = ["docs", "--emit-skill"]
        self.publish(catalog, runner=runner)
        self.assertEqual(runner.stdout_calls[1][1], ("docs", "--emit-skill"))

        # Native mode rejects malformed name headers and malformed/null/unterminated/duplicate/bad-block descriptions.
        for bad in (
            b"# plain markdown without frontmatter\n",
            skill_bytes("wrong-name", description="mismatch"),
            b"---\nname:tool\ndescription: missing separator\n---\nbody\n",
            b"---\nname: tool#suffix\ndescription: bad comment sep\n---\nbody\n",
            b'---\nname: "tool"#suffix\ndescription: bad quoted comment sep\n---\nbody\n',
            b"---\nname: tool\n  extra\ndescription: bad continuation\n---\nbody\n",
            b"---\nname: tool\ndescription:   \n---\nbody\n",
            b'---\nname: tool\ndescription: ""\n---\nbody\n',
            b"---\nname: tool\ndescription: ''\n---\nbody\n",
            b'---\nname: tool\ndescription: "   "\n---\nbody\n',
            b'---\nname: tool\ndescription: "\\t\\n"\n---\nbody\n',
            b'---\nname: tool\ndescription: "bad\\q"\n---\nbody\n',
            b'---\nname: tool\ndescription: "ok"#nospace\n---\nbody\n',
            b"---\nname: tool\ndescription: 'ok' extra\n---\nbody\n",
            b"---\nname: tool\ndescription: Render: a diagram\n---\nbody\n",
            b"---\nname: tool\ndescription: trailing:\n---\nbody\n",
            b"---\nname: tool\ndescription: # comment only\n---\nbody\n",
            b"---\nname: tool\ndescription: |\n---\nbody\n",
            b"---\nname: tool\ndescription: |4\n  only two spaces\n---\nbody\n",
            b"---\nname: tool\ndescription: >\n    four spaces\n  two spaces dedent\n---\nbody\n",
            b"---\nname: tool\ndescription: |\n\ttab indented\n---\nbody\n",
            b"---\nname: tool\ndescription: |\n    line one\n  # comment ends block\n    resumed text\n---\nbody\n",
            b"---\nname: tool\ndescription: null\n---\nbody\n",
            b"---\nname: tool\ndescription: ~\n---\nbody\n",
            b"---\nname: tool\ndescription: Null\n---\nbody\n",
            b"---\nname: tool\ndescription: true\n---\nbody\n",
            b"---\nname: tool\ndescription: yes\n---\nbody\n",
            b"---\nname: tool\ndescription: 123\n---\nbody\n",
            b"---\nname: tool\ndescription: 0x10\n---\nbody\n",
            b'---\nname: tool\ndescription: "unterminated\n---\nbody\n',
            b"---\nname: tool\ndescription: 'unterminated\n---\nbody\n",
            b"---\nname: tool\ndescription: [not, string]\n---\nbody\n",
            b"---\nname: tool\ndescription: {nested: map}\n---\nbody\n",
            b"---\nname: tool\ndescription: |invalid\n  text\n---\nbody\n",
            b"---\nname: tool\ndescription: first valid\ndescription: second duplicate\n---\nbody\n",
        ):
            with self.subTest(bad=bad[:60]):
                bad_runner = FakeRunner(stdout_map={"tool.exe": bad})
                before = managed_snapshot(self.home)
                for dry_run in (True, False):
                    with self.assertRaises(publisher.PublicationError):
                        self.publish(catalog, dry_run=dry_run, runner=bad_runner)
                self.assertEqual(managed_snapshot(self.home), before)

        # Valid name separators/quotes/comments, quoted colons, and properly indented block scalars are accepted.
        for valid_desc in (
            b'---\nname: tool # valid comment\ndescription: "Render: a diagram" # ok\n---\nbody\n',
            b"---\nname: \"tool\"\ndescription: 'Render: a diagram'\n---\nbody\n",
            b"---\nname: 'tool'\ndescription: |4\n    Four spaces.\n      Six spaces.\n---\nbody\n",
            b"---\nname: tool\ndescription: >\n  Line one.\n\n  Line two.\n---\nbody\n",
        ):
            with self.subTest(valid=valid_desc[:60]):
                self.publish(catalog, runner=FakeRunner(stdout_map={"tool.exe": valid_desc}))
                self.assertEqual((target / "SKILL.md").read_bytes(), valid_desc)

    def test_manual_wrapper_stdout_binary_synthesizes_frontmatter_and_guards_drift(self):
        self.require_symlinks()
        self.make_exe(self.home, "scoop/apps/herdr-core/current/herdr-core.exe")
        manual_v1 = b"# hc manual (herdr-core)\n\n" + "Fixture café manual.\n".encode("utf-8")
        manual_v2 = b"# hc manual (herdr-core)\r\n\r\nUpdated runtime manual.\r\n"
        current_output = [manual_v1]
        runner = FakeRunner(stdout_map={"herdr-core.exe": lambda _exe, _args: current_output[0]})
        catalog = {
            "binaries": {
                "herdr-core": {
                    "executable": "scoop/apps/herdr-core/current/herdr-core.exe",
                    "description": "Control HerdR Core with hc.",
                    "expect_prefix": "# hc manual (herdr-core)",
                    "preamble": "Use `hc`, not `herdr`. If `HC_TERMINAL_ID` is absent, ask the user once this session.",
                }
            }
        }

        self.publish(catalog, runner=runner)
        marker = self.home / SOURCES_REL / "herdr-core/skills/herdr-core/SKILL.md"
        first = marker.read_bytes()
        self.assertTrue(first.startswith(b"---\nname: herdr-core\ndescription: \"Control HerdR Core with hc.\"\n---\n\n"))
        self.assertIn(b"`HC_TERMINAL_ID`", first)
        self.assertNotIn(b"Generated by chezmoi", first)
        self.assertTrue(first.endswith(manual_v1))

        # No-op preserves timestamps.
        mtime = marker.stat().st_mtime_ns
        time.sleep(0.02)
        self.assertEqual(self.publish(catalog, runner=runner).actions, ())
        self.assertEqual(marker.stat().st_mtime_ns, mtime)

        # Update preserves CRLF manual bytes verbatim.
        current_output[0] = manual_v2
        self.publish(catalog, runner=runner)
        second = marker.read_bytes()
        self.assertTrue(second.endswith(manual_v2))
        self.assertNotEqual(second, first)

        # Drift or newly introduced native frontmatter halts publication and preserves prior skill.
        before = managed_snapshot(self.home)
        for bad in (
            b"",
            b"usage: hc",
            b"# hc manual (herdr-core)\n   \n\t\n",
            b"# hc manual (herdr-core) extra\n\nbody\n",
            b"---\nname: herdr-core\ndescription: native now\n---\nbody\n",
            b"\xff# hc manual (herdr-core)\n\nbody\n",
            b"\xef\xbb\xbf# hc manual (herdr-core)\n\nbody\n",
        ):
            with self.subTest(bad=bad[:32]):
                current_output[0] = bad
                with self.assertRaises(publisher.PublicationError):
                    self.publish(catalog, runner=runner)
                self.assertEqual(managed_snapshot(self.home), before)

    def test_executable_anchoring_user_home_separation_env_and_scoop_junction(self):
        self.require_symlinks()
        user_home = self.root / "user ' ‘quoted’ 雪"
        local_app = self.root / "local app ' 雪"
        roaming_app = self.root / "roaming app ' 雪"
        dest_home = self.root / "dest ' ‘quoted’ 雪"
        dest_home.mkdir()

        # Scoop-style version junction inside user_home (real NTFS junction on Windows).
        version_dir = user_home / "scoop/apps/herdr-core/0.1.22"
        self.make_exe(version_dir, "herdr-core.exe")
        current_link = user_home / "scoop/apps/herdr-core/current"
        if os.name == "nt":
            create_verified_junction(self, current_link, version_dir)
        else:
            os.symlink(str(version_dir), str(current_link), target_is_directory=True)

        self.make_exe(local_app, "Programs/Custom Tool/tool.exe")
        self.make_exe(roaming_app, "Vendor/roaming-tool.exe")
        runner = FakeRunner(
            stdout_map={
                "herdr-core.exe": skill_bytes("herdr-core"),
                "tool.exe": skill_bytes("env-tool"),
                "roaming-tool.exe": skill_bytes("roaming-tool"),
            }
        )
        catalog = {
            "binaries": {
                "herdr-core": {"executable": "scoop/apps/herdr-core/current/herdr-core.exe"},
                "env-tool": {"executable": "{LOCALAPPDATA}/Programs/Custom Tool/tool.exe"},
                "roaming-tool": {"executable": "{APPDATA}/Vendor/roaming-tool.exe"},
            }
        }
        report = publisher.publish(
            dest_home,
            catalog,
            user_home=user_home,
            env={"LOCALAPPDATA": str(local_app), "APPDATA": str(roaming_app)},
            runner=runner,
        )
        self.assertEqual(set(report.sources), {"env-tool", "herdr-core", "roaming-tool"})
        self.assertEqual(
            runner.stdout_calls[0][0],
            local_app / "Programs/Custom Tool/tool.exe",
        )
        self.assertEqual(
            runner.stdout_calls[1][0],
            user_home / "scoop/apps/herdr-core/current/herdr-core.exe",
        )
        self.assertEqual(
            runner.stdout_calls[2][0],
            roaming_app / "Vendor/roaming-tool.exe",
        )

        # Redirected parent (junction or symlink) and redirected leaf escaping anchor are refused BEFORE calling runner.
        outside = self.root / "outside-exe-dir"
        outside_exe = self.make_exe(outside, "evil.exe")
        calls_before = len(runner.stdout_calls)

        parent_escape_dir = user_home / "scoop/apps/escaped"
        if os.name == "nt":
            create_verified_junction(self, parent_escape_dir, outside)
        else:
            parent_escape_dir.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside), str(parent_escape_dir), target_is_directory=True)
        with self.assertRaisesRegex(publisher.PublicationError, "escapes its anchor"):
            publisher.publish(
                dest_home,
                {"binaries": {"escaped": {"executable": "scoop/apps/escaped/evil.exe"}}},
                user_home=user_home,
                runner=runner,
                dry_run=True,
            )
        self.assertEqual(len(runner.stdout_calls), calls_before)

        leaf_escape = local_app / "Programs/leaf-escape.exe"
        os.symlink(str(outside_exe), str(leaf_escape))
        with self.assertRaisesRegex(publisher.PublicationError, "escapes its anchor"):
            publisher.publish(
                dest_home,
                {"binaries": {"leaf-esc": {"executable": "{LOCALAPPDATA}/Programs/leaf-escape.exe"}}},
                user_home=user_home,
                env={"LOCALAPPDATA": str(local_app)},
                runner=runner,
                dry_run=True,
            )
        self.assertEqual(len(runner.stdout_calls), calls_before)

        # Reject disallowed placeholders, non-relative paths, traversal, and wrapper-only keys without description.
        bad_decls = [
            {"executable": "{PATH}/tool.exe"},
            {"executable": "{USERPROFILE}/tool.exe"},
            {"executable": "{LOCALAPPDATA}"},
            {"executable": "{LOCALAPPDATA}/{APPDATA}/tool.exe"},
            {"executable": "C:/Windows/tool.exe"},
            {"executable": "../escape/tool.exe"},
            {"executable": r"scoop\tool.exe"},
            {"executable": "tool.exe", "expect_prefix": "# hdr"},
            {"executable": "tool.exe", "preamble": "note"},
            {"executable": "tool.exe", "directory": "inputs/x"},
        ]
        for decl in bad_decls:
            with self.subTest(decl=decl):
                with self.assertRaises(publisher.PublicationError):
                    self.publish({"binaries": {"bad-bin": decl}}, dry_run=True, runner=runner)

    def test_missing_required_binary_hints_and_optional_binary_skips_retires_or_fails_on_error(self):
        self.require_symlinks()
        # 1. Missing required binary fails preflight with provisioning hint.
        with self.assertRaisesRegex(
            publisher.PublicationError,
            r"herdr-core.*missing.*winget configure -f configuration\.dsc\.yaml",
        ):
            self.publish(
                {"binaries": {"herdr-core": {"executable": "scoop/apps/herdr-core/current/herdr-core.exe"}}},
                runner=FakeRunner(),
            )
        self.assertFalse((self.home / STORE_REL).exists())

        # 2. Absent optional binary skips cleanly alongside active archive.
        _, archive_catalog = self.simple_archive("alpha", "one")
        exe_rel = "scoop/apps/opt/current/opt.exe"
        catalog = {
            **archive_catalog,
            "binaries": {
                "opt-skill": {"executable": exe_rel, "required": False},
            },
        }
        report = self.publish(catalog, runner=FakeRunner())
        self.assertEqual(report.skipped, ("opt-skill",))
        self.assertEqual(dict(report.sources), {"alpha": ("one",)})

        # 3. Installing optional binary publishes it.
        exe_path = self.make_exe(self.home, exe_rel)
        runner = FakeRunner(stdout_map={"opt.exe": skill_bytes("opt-skill")})
        report = self.publish(catalog, runner=runner)
        self.assertEqual(report.skipped, ())
        self.assertEqual(set(report.sources), {"alpha", "opt-skill"})
        self.assertTrue((self.home / ".agents/skills/opt-skill").is_symlink())
        self.assertTrue((self.home / ".claude/skills/opt-skill").is_symlink())

        # 4. Present optional binary that fails raises error and preserves published skill (does NOT retire).
        before = managed_snapshot(self.home)
        failing_runner = FakeRunner(
            stdout_map={"opt.exe": publisher.PublicationError("binary exited with status 19")}
        )
        with self.assertRaisesRegex(publisher.PublicationError, "exit|status 19"):
            self.publish(catalog, runner=failing_runner)
        self.assertEqual(managed_snapshot(self.home), before)

        # 5. Uninstalling optional binary cleanly retires its store tree and symlinks while keeping alpha.
        exe_path.unlink()
        retired = self.publish(catalog, runner=FakeRunner())
        self.assertEqual(retired.skipped, ("opt-skill",))
        self.assertEqual(retired.removed, ("opt-skill",))
        self.assertFalse(os.path.lexists(self.home / SOURCES_REL / "opt-skill"))
        self.assertFalse(os.path.lexists(self.home / ".agents/skills/opt-skill"))
        self.assertFalse(os.path.lexists(self.home / ".claude/skills/opt-skill"))
        self.assertTrue((self.home / ".agents/skills/one").is_symlink())


class MoshiInstallPublicationTests(PublisherCase):
    def make_moshi_env(self):
        local_app = self.root / "LocalAppData ' 雪"
        exe = write_bytes(
            local_app / "Programs/Moshi Hook/bin/moshi-hook.exe",
            b"fixture moshi binary\n",
        )
        return local_app, exe

    def moshi_catalog(self, **overrides):
        decl = {
            "executable": "{LOCALAPPDATA}/Programs/Moshi Hook/bin/moshi-hook.exe",
            "mode": "moshi-install",
            "required": False,
            "targets": ["claude", "codex"],
            **overrides,
        }
        return {"binaries": {"moshi-visuals": decl}}

    def test_moshi_install_publishes_per_client_variants_handles_divergence_and_retires(self):
        self.require_symlinks()
        local_app, exe = self.make_moshi_env()
        shared_bytes = skill_bytes("moshi-visuals", description="Inline visuals", body="identical v1\n")
        payloads = {"claude": shared_bytes, "codex": shared_bytes}

        def emit(_exe, stage, targets):
            self.assertEqual(targets, ("claude", "codex"))
            # Realistic non-skill files emitted by moshi-hook install must be ignored cleanly.
            write_bytes(stage / ".claude/settings.json", b"{}\n")
            write_bytes(stage / ".claude/moshi-plugin/hooks/register.ts", b"export {}\n")
            write_bytes(stage / ".codex/config.toml", b"[features]\nhooks = true\n")
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", payloads["claude"])
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", payloads["codex"])

        runner = FakeRunner(moshi_handler=emit)
        env = {"LOCALAPPDATA": str(local_app)}
        catalog = self.moshi_catalog()

        report = self.publish(catalog, env=env, runner=runner)
        self.assertEqual(dict(report.sources), {"moshi-visuals": ("moshi-visuals",)})
        self.assertEqual(
            dict(report.targets),
            {"claude": ("moshi-visuals",), "codex": ("moshi-visuals",)},
        )
        self.assertFalse(os.path.lexists(self.home / ".agents/skills/moshi-visuals"))

        claude_link = self.home / ".claude/skills/moshi-visuals"
        codex_link = self.home / ".codex/skills/moshi-visuals"
        claude_store = self.home / SOURCES_REL / "moshi-visuals/targets/claude/moshi-visuals"
        codex_store = self.home / SOURCES_REL / "moshi-visuals/targets/codex/moshi-visuals"
        self.assertEqual(normalized_link_target(claude_link), os.path.normcase(str(claude_store)))
        self.assertEqual(normalized_link_target(codex_link), os.path.normcase(str(codex_store)))
        self.assertEqual(Path(normalized_link_target(claude_link)).name, "moshi-visuals")
        self.assertEqual(Path(normalized_link_target(codex_link)).name, "moshi-visuals")

        # Diverging per-client content updates in place without retargeting either symlink.
        claude_stat = os.lstat(claude_link)
        codex_stat = os.lstat(codex_link)
        payloads["codex"] = skill_bytes("moshi-visuals", description="Codex visuals", body="codex v2\n")
        update_report = self.publish(catalog, env=env, runner=runner)
        self.assertEqual(
            update_report.actions,
            ("update source moshi-visuals", "write ownership receipt"),
        )
        self.assertTrue(os.path.samestat(claude_stat, os.lstat(claude_link)))
        self.assertTrue(os.path.samestat(codex_stat, os.lstat(codex_link)))
        self.assertEqual((claude_link / "SKILL.md").read_bytes(), payloads["claude"])
        self.assertEqual((codex_link / "SKILL.md").read_bytes(), payloads["codex"])

        # Uninstalling Moshi cleanly retires store and both symlinks.
        exe.unlink()
        retired = self.publish(catalog, env=env, runner=FakeRunner())
        self.assertEqual(retired.skipped, ("moshi-visuals",))
        self.assertEqual(retired.removed, ("moshi-visuals",))
        self.assertFalse(os.path.lexists(self.home / SOURCES_REL / "moshi-visuals"))
        self.assertFalse(os.path.lexists(claude_link))
        self.assertFalse(os.path.lexists(codex_link))

    def test_moshi_install_rejects_skill_inventory_drift_symlinks_and_bad_frontmatter(self):
        self.require_symlinks()
        local_app, _ = self.make_moshi_env()
        env = {"LOCALAPPDATA": str(local_app)}
        catalog = self.moshi_catalog()
        valid = skill_bytes("moshi-visuals", description="ok")

        def missing_codex(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)

        def extra_support_file(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".claude/skills/moshi-visuals/extra.md", b"unexpected\n")
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)

        def extra_skill_dir(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".claude/skills/bonus-skill/SKILL.md", skill_bytes("bonus-skill"))

        def unexpected_agents_skill(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".agents/skills/moshi-visuals/SKILL.md", valid)

        def plugin_skill_file(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".claude/moshi-plugin/skills/new/SKILL.md", skill_bytes("new"))

        def plugin_empty_skills_dir(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)
            (stage / ".claude/moshi-plugin/skills").mkdir(parents=True)

        def plugin_stray_skill_md(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".claude/moshi-plugin/extra/SKILL.md", skill_bytes("extra"))

        def extra_empty_skill_subdir(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)
            (stage / ".claude/skills/moshi-visuals/empty-sub").mkdir(parents=True)

        def bad_frontmatter(_exe, stage, _targets):
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", skill_bytes("wrong-name"))
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)

        def symlink_in_stage(_exe, stage, _targets):
            outside = self.root / "outside-moshi.md"
            outside.write_bytes(valid)
            (stage / ".claude/skills/moshi-visuals").mkdir(parents=True)
            os.symlink(str(outside), str(stage / ".claude/skills/moshi-visuals/SKILL.md"))
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)

        for label, handler, pattern in (
            ("missing-codex", missing_codex, "inventory drift|missing"),
            ("extra-support", extra_support_file, "inventory drift|unexpected"),
            ("extra-skill", extra_skill_dir, "inventory drift|unexpected"),
            ("unexpected-agents", unexpected_agents_skill, "inventory drift|unexpected"),
            ("plugin-skill-file", plugin_skill_file, "inventory drift|unexpected"),
            ("plugin-empty-skills", plugin_empty_skills_dir, "inventory drift|unexpected"),
            ("plugin-stray-skill", plugin_stray_skill_md, "inventory drift|unexpected"),
            ("extra-empty-subdir", extra_empty_skill_subdir, "inventory drift|unexpected"),
            ("bad-frontmatter", bad_frontmatter, "frontmatter name"),
            ("symlink-in-stage", symlink_in_stage, "symlink or reparse"),
        ):
            with self.subTest(case=label):
                with self.assertRaisesRegex(publisher.PublicationError, pattern):
                    self.publish(catalog, env=env, runner=FakeRunner(moshi_handler=handler))
                self.assertFalse((self.home / STORE_REL).exists())

    def test_moshi_scratch_stays_outside_home_even_when_temp_env_is_under_home(self):
        self.require_symlinks()
        local_app, _ = self.make_moshi_env()
        valid = skill_bytes("moshi-visuals", description="Inline visuals")
        observed_stages = []

        def emit(_exe, stage, _targets):
            observed_stages.append(stage)
            write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", valid)
            write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", valid)

        in_home_temp = self.home / "AppData/Local/Temp"
        in_home_temp.mkdir(parents=True)
        env = {
            "LOCALAPPDATA": str(local_app),
            "TEMP": str(in_home_temp),
            "TMP": str(in_home_temp),
            "TMPDIR": str(in_home_temp),
        }
        before = snapshot_entry(self.home)
        runner = FakeRunner(moshi_handler=emit)
        self.publish(self.moshi_catalog(), dry_run=True, env=env, runner=runner)
        self.assertEqual(snapshot_entry(self.home), before)
        self.assertEqual(len(observed_stages), 1)
        stage_resolved = observed_stages[0].resolve()
        home_resolved = self.home.resolve()
        self.assertNotIn(home_resolved, (stage_resolved, *stage_resolved.parents))

        # When every configured scratch location falls inside home, fail cleanly before writing under home.
        blocked_env = {
            "LOCALAPPDATA": str(local_app),
            "TEMP": str(in_home_temp),
            "TMP": str(in_home_temp),
            "TMPDIR": str(in_home_temp),
            "SystemRoot": str(self.home / "win"),
            "WINDIR": str(self.home / "win"),
            "PUBLIC": str(in_home_temp),
            "ProgramData": str(in_home_temp),
        }
        if os.name == "nt":
            with self.assertRaisesRegex(publisher.PublicationError, "outside destination home"):
                self.publish(self.moshi_catalog(), dry_run=True, env=blocked_env, runner=runner)
            self.assertEqual(snapshot_entry(self.home), before)

    def test_moshi_install_validation_and_global_collision_with_absent_optional_binary(self):
        # Forbids agents target (explicit or default) and stdout-only options.
        bad_overrides = [
            {"targets": ["agents", "claude"]},
            {"targets": None},
            {"args": ["--skill"]},
            {"description": "manual wrapper"},
            {"expect_prefix": "# header"},
            {"preamble": "note"},
            {"directory": "inputs/x"},
        ]
        for overrides in bad_overrides:
            with self.subTest(overrides=overrides):
                decl = {
                    "executable": "{LOCALAPPDATA}/Programs/Moshi Hook/bin/moshi-hook.exe",
                    "mode": "moshi-install",
                    "required": False,
                    "targets": ["claude", "codex"],
                }
                for key, value in overrides.items():
                    if value is None:
                        decl.pop(key, None)
                    else:
                        decl[key] = value
                with self.assertRaises(publisher.PublicationError):
                    self.publish({"binaries": {"moshi-visuals": decl}}, dry_run=True, env={}, runner=FakeRunner())

        # Global collision: archive cannot publish 'moshi-visuals' even when optional binary is absent.
        root = self.source_root("rogue")
        write_skill(root, "skills/moshi-visuals", "moshi-visuals")
        catalog = {
            "archives": {"rogue": self.archive_decl(root)},
            **self.moshi_catalog(),
        }
        with self.assertRaisesRegex(publisher.PublicationError, "moshi-visuals"):
            self.publish(catalog, dry_run=True, env={}, runner=FakeRunner())


@contextlib.contextmanager
def held_writer_lock(home):
    """Hold the contract's byte-range writer lock without publisher internals."""

    path = home / LOCK_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"chezmoi skill publisher lock\n")
    lock_file = path.open("r+b", buffering=0)
    try:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


@unittest.skipUnless(SYMLINKS_AVAILABLE, SYMLINK_REASON)
class SafetyOwnershipAndRollbackTests(PublisherCase):
    def test_global_collisions_and_reserved_names_are_rejected_across_targets_and_kinds(self):
        first = self.source_root("first")
        second = self.source_root("second")
        write_skill(first, "skills/shared-name", "shared-name")
        write_skill(second, "skills/shared-name", "shared-name")
        # Even with disjoint target roots, global skill-name uniqueness applies.
        with self.assertRaisesRegex(publisher.PublicationError, "duplicate skill name"):
            self.publish(
                {
                    "archives": {
                        "first": self.archive_decl(first, targets=["agents"]),
                        "second": self.archive_decl(second, targets=["claude"]),
                    }
                },
                dry_run=True,
            )

        # Reserved names block both archive and binary skills.
        for name in ("herdr", "traceability"):
            with self.subTest(reserved_archive=name):
                root = self.source_root(suffix=f"res-{name}")
                write_skill(root, f"skills/{name}", name)
                with self.assertRaisesRegex(publisher.PublicationError, "reserved"):
                    self.publish(
                        {"archives": {"ex": self.archive_decl(root)}},
                        reserved_names=("herdr", "traceability"),
                        dry_run=True,
                    )
            with self.subTest(reserved_binary=name):
                with self.assertRaisesRegex(publisher.PublicationError, "reserved"):
                    self.publish(
                        {"binaries": {name: {"executable": "tool.exe", "required": False}}},
                        reserved_names=("herdr", "traceability"),
                        dry_run=True,
                        runner=FakeRunner(),
                    )

    def test_repair_movement_across_sources_and_missing_archive_error(self):
        root, catalog = self.simple_archive("first", "one")
        self.publish(catalog)

        # 1. Deleting store tree repairs store while preserving both dangling symlinks.
        before = managed_snapshot(self.home)
        agents_link = self.home / ".agents/skills/one"
        claude_link = self.home / ".claude/skills/one"
        agents_stat = os.lstat(agents_link)
        claude_stat = os.lstat(claude_link)
        shutil.rmtree(self.home / SOURCES_REL / "first")
        repair = self.publish(catalog)
        self.assertEqual(repair.actions, ("repair source first",))
        self.assertEqual(managed_snapshot(self.home), before)
        self.assertTrue(os.path.samestat(agents_stat, os.lstat(agents_link)))
        self.assertTrue(os.path.samestat(claude_stat, os.lstat(claude_link)))

        # 2. Deleting only the Claude symlink repairs only Claude.
        claude_link.unlink()
        link_repair = self.publish(catalog)
        self.assertEqual(link_repair.actions, ("repair claude skill one",))
        self.assertTrue(os.path.samestat(agents_stat, os.lstat(agents_link)))
        self.assertTrue(claude_link.is_symlink())

        # 3. Missing archive directory fails preflight and never retires existing skill.
        before_missing = managed_snapshot(self.home)
        shutil.rmtree(root)
        with self.assertRaises(publisher.PublicationError):
            self.publish(catalog)
        self.assertEqual(managed_snapshot(self.home), before_missing)

        # 4. Moving skill from archive to binary retargets both roots atomically and retires old archive.
        write_bytes(self.home / "bin/one.exe", b"bin\n")
        runner = FakeRunner(stdout_map={"one.exe": skill_bytes("one", body="from binary\n")})
        moved = self.publish({"binaries": {"one": {"executable": "bin/one.exe"}}}, runner=runner)
        self.assertEqual(moved.removed, ("first",))
        self.assertIn("retarget agents skill one", moved.actions)
        self.assertIn("retarget claude skill one", moved.actions)
        expected = self.home / SOURCES_REL / "one/skills/one"
        self.assertEqual(normalized_link_target(agents_link), os.path.normcase(str(expected)))
        self.assertEqual(normalized_link_target(claude_link), os.path.normcase(str(expected)))
        self.assertFalse(os.path.lexists(self.home / SOURCES_REL / "first"))

    def test_unowned_modified_redirected_and_case_colliding_outputs_are_refused(self):
        root, catalog = self.simple_archive("example", "one")

        # Foreign Claude directory blocks all publication without mutating anything (even on fresh home).
        foreign_claude = self.home / ".claude/skills/one"
        write_bytes(foreign_claude / "mine.txt", b"preserve\n")
        before_fresh = snapshot_entry(self.home)
        with self.assertRaisesRegex(publisher.PublicationError, "unowned claude skill"):
            self.publish(catalog, dry_run=True)
        self.assertEqual(snapshot_entry(self.home), before_fresh)
        with self.assertRaisesRegex(publisher.PublicationError, "unowned claude skill"):
            self.publish(catalog)
        self.assertEqual(snapshot_entry(self.home), before_fresh)
        shutil.rmtree(foreign_claude)

        # Case-spelling collision in .agents/skills is refused.
        collision = self.home / ".agents/skills/One"
        write_bytes(collision / "mine.txt", b"case\n")
        with self.assertRaisesRegex(publisher.PublicationError, "case-spelling collision"):
            self.publish(catalog)
        shutil.rmtree(collision)

        # Publish cleanly, then tamper with store file, add empty dir, and redirect symlink target.
        self.publish(catalog)
        marker = self.home / SOURCES_REL / "example/skills/one/SKILL.md"
        original = marker.read_bytes()
        marker.write_bytes(original + b"edited\n")
        with self.assertRaisesRegex(publisher.PublicationError, "does not match its receipt"):
            self.publish(catalog)
        marker.write_bytes(original)

        # Manually added empty directory in managed store blocks BOTH update and retirement and is preserved.
        empty_dir = self.home / SOURCES_REL / "example/skills/one/user-empty-dir"
        empty_dir.mkdir()
        write_bytes(root / "skills/one/SKILL.md", skill_bytes("one", body="updated\n"))
        before_empty = managed_snapshot(self.home)
        with self.assertRaisesRegex(publisher.PublicationError, "unexpected empty directory"):
            self.publish(catalog)
        self.assertEqual(managed_snapshot(self.home), before_empty)
        self.assertTrue(empty_dir.is_dir())
        with self.assertRaisesRegex(publisher.PublicationError, "unexpected empty directory"):
            self.publish({"archives": {}, "binaries": {}})
        self.assertEqual(managed_snapshot(self.home), before_empty)
        self.assertTrue(empty_dir.is_dir())
        empty_dir.rmdir()
        write_bytes(root / "skills/one/SKILL.md", original)

        # Foreign slot arriving mid-transaction (introduced via the designated _create_directory_link
        # probe before the second ownership check) is refused and preserved.
        write_skill(root, "skills/two", "two")
        arriving_slot = self.home / ".claude/skills/two"
        original_create_link = publisher._create_directory_link

        def inject_arriving_slot(link, target):
            original_create_link(link, target)
            if not arriving_slot.exists():
                write_bytes(arriving_slot / "user-arrived.txt", b"keep\n")

        with mock.patch.object(
            publisher, "_create_directory_link", side_effect=inject_arriving_slot
        ):
            with self.assertRaisesRegex(publisher.PublicationError, "unowned claude skill.*appeared"):
                self.publish(catalog)
        self.assertEqual((arriving_slot / "user-arrived.txt").read_bytes(), b"keep\n")
        shutil.rmtree(arriving_slot)
        shutil.rmtree(root / "skills/two")

        claude_link = self.home / ".claude/skills/one"
        claude_link.unlink()
        other = self.home / "other-dir"
        other.mkdir()
        os.symlink(str(other), str(claude_link), target_is_directory=True)
        with self.assertRaisesRegex(publisher.PublicationError, "target is not owned"):
            self.publish(catalog)

    def test_reparse_points_in_archive_and_output_parents_are_refused(self):
        root = self.source_root()
        write_skill(root, "skills/one", "one")
        outside = self.root / "outside"
        write_bytes(outside / "secret.txt", b"secret\n")

        # Symlink inside selected archive is refused.
        os.symlink(str(outside / "secret.txt"), str(root / "skills/one/link.txt"))
        with self.assertRaisesRegex(publisher.PublicationError, "symlink or reparse point"):
            self.publish({"archives": {"example": self.archive_decl(root)}}, dry_run=True)
        (root / "skills/one/link.txt").unlink()

        # Windows NTFS junction inside selected archive is refused (verified real junction).
        if os.name == "nt":
            junction = root / "skills/one/junc"
            create_verified_junction(self, junction, outside)
            with self.assertRaisesRegex(publisher.PublicationError, "symlink or reparse point"):
                self.publish({"archives": {"example": self.archive_decl(root)}}, dry_run=True)
            junction.rmdir()

        # Redirected output parent (.claude) is refused without escaping into outside.
        os.symlink(str(outside), str(self.home / ".claude"), target_is_directory=True)
        with self.assertRaisesRegex(publisher.PublicationError, "symlink or reparse point"):
            self.publish({"archives": {"example": self.archive_decl(root)}})
        self.assertEqual([p.name for p in outside.iterdir()], ["secret.txt"])

    @unittest.skipUnless(os.name == "nt", "Windows symlink kind and dangling lock checks")
    def test_windows_file_symlink_and_dangling_lock_symlink_are_refused(self):
        _, catalog = self.simple_archive("example", "one")
        self.publish(catalog)

        # File-type symlink (not directory symlink) is refused even when pointing to the owned target.
        link = self.home / ".claude/skills/one"
        target_str = os.readlink(link)
        view = self.home / SOURCES_REL / "example"
        saved = self.root / "saved-view"
        link.unlink()
        view.rename(saved)
        os.symlink(target_str, str(link), target_is_directory=False)
        saved.rename(view)
        with self.assertRaisesRegex(publisher.PublicationError, "not a real directory symlink"):
            self.publish(catalog)

        # Dangling lock symlink is refused without creating its target.
        fresh = self.root / "fresh-lock-home"
        fresh.mkdir()
        src = fresh / "inputs/ex"
        write_skill(src, "skills/one", "one")
        lock = fresh / LOCK_REL
        lock.parent.mkdir(parents=True)
        lock_target = self.root / "must-not-be-created"
        os.symlink(str(lock_target), str(lock), target_is_directory=False)
        with self.assertRaisesRegex(publisher.PublicationError, "symlink or reparse point"):
            publisher.publish(fresh, {"archives": {"ex": {"directory": "inputs/ex"}}})
        self.assertFalse(os.path.lexists(lock_target))

    def test_excluded_subtree_is_not_traversed_and_missing_include_preserves_existing(self):
        root = self.source_root()
        write_skill(root, "skills/one", "one")
        ignored = root / "ignored"
        outside = self.root / "outside-ignored"
        write_bytes(outside / "keep.txt", b"keep\n")
        ignored.mkdir()
        os.symlink(str(outside), str(ignored / "dir-link"), target_is_directory=True)
        catalog = {
            "archives": {
                "example": self.archive_decl(root, include=["."], exclude=["ignored"])
            }
        }
        self.publish(catalog)
        before = managed_snapshot(self.home)

        # Missing explicit include fails preflight and does NOT retire published skills.
        broken = {
            "archives": {
                "example": self.archive_decl(root, include=["skills/one", "skills/does-not-exist"])
            }
        }
        with self.assertRaisesRegex(publisher.PublicationError, "does not exist"):
            self.publish(broken)
        self.assertEqual(managed_snapshot(self.home), before)

    def test_invalid_receipts_and_lock_contention_and_leftover_work_are_refused(self):
        _, catalog = self.simple_archive("example", "one")

        # Writer lock contention (contending publisher fails nonblocking without deleting the in-use lock)
        with held_writer_lock(self.home):
            with self.assertRaisesRegex(publisher.PublicationError, "another skill publisher"):
                self.publish(catalog)
        self.assertTrue((self.home / LOCK_REL).is_file())
        self.assertEqual((self.home / LOCK_REL).read_bytes(), b"chezmoi skill publisher lock\n")
        self.assertFalse((self.home / RECEIPT_REL).exists())

        # Foreign lock marker preserved in BOTH dry-run and live runs without creating outputs.
        lock = self.home / LOCK_REL
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_bytes(b"foreign lock\n")
        before_foreign_lock = snapshot_entry(self.home)
        for dry_run in (True, False):
            with self.subTest(foreign_lock_dry_run=dry_run):
                with self.assertRaisesRegex(publisher.PublicationError, "foreign or incomplete marker"):
                    self.publish(catalog, dry_run=dry_run)
                self.assertEqual(snapshot_entry(self.home), before_foreign_lock)
        lock.unlink()

        # Dangling/reparse lock is also rejected by dry-run without creating target or outputs.
        dangling_target = self.root / "dryrun-must-not-create"
        os.symlink(str(dangling_target), str(lock), target_is_directory=False)
        with self.assertRaisesRegex(publisher.PublicationError, "symlink or reparse point"):
            self.publish(catalog, dry_run=True)
        self.assertFalse(os.path.lexists(dangling_target))
        self.assertFalse((self.home / RECEIPT_REL).exists())
        lock.unlink()

        # Directory in lock slot is rejected by dry-run too.
        lock.mkdir()
        with self.assertRaisesRegex(publisher.PublicationError, "not a regular file"):
            self.publish(catalog, dry_run=True)
        lock.rmdir()

        # Leftover staging workspace halts with manual-inspection diagnostic
        work = self.home / WORK_REL
        write_bytes(work / "evidence.txt", b"crash evidence\n")
        with self.assertRaisesRegex(publisher.PublicationError, "inspect it manually"):
            self.publish(catalog)
        self.assertEqual((work / "evidence.txt").read_bytes(), b"crash evidence\n")
        shutil.rmtree(work)

        # Invalid receipts (including legacy marketplace schema, uppercase names, duplicate JSON keys, cross-source dupes)
        receipt = self.home / RECEIPT_REL
        invalid_receipts = [
            b"{broken",
            canonical_json_bytes({"schema": 1, "sources": {}, "marketplace": "0" * 64}),
            canonical_json_bytes({"schema": True, "sources": {}}),
            b'{"schema":1,"sources":{"a":{"digest":"' + b"0" * 64 + b'","links":{"agents":{"one":"skills/one"}}},"a":{"digest":"' + b"0" * 64 + b'","links":{"agents":{"two":"skills/two"}}}}}',
            canonical_json_bytes({
                "schema": 1,
                "sources": {"Upper": {"digest": "0" * 64, "links": {"agents": {"one": "skills/one"}}}},
            }),
            canonical_json_bytes({
                "schema": 1,
                "sources": {
                    "s1": {"digest": "0" * 64, "links": {"agents": {"one": "skills/one"}}},
                    "s2": {"digest": "0" * 64, "links": {"claude": {"one": "skills/one"}}},
                },
            }),
            canonical_json_bytes({
                "schema": 1,
                "sources": {"ex": {"digest": "0" * 64, "links": {"agents": {"one": "skills/two"}}}},
            }),
            canonical_json_bytes({
                "schema": 1,
                "sources": {
                    "ex": {
                        "digest": "0" * 64,
                        "links": {"agents": {"one": "skills/one"}, "codex": {"one": "skills/one"}},
                    }
                },
            }),
        ]
        for data in invalid_receipts:
            with self.subTest(receipt=data[:50]):
                receipt.write_bytes(data)
                with self.assertRaises(publisher.PublicationError):
                    self.publish(catalog)
                self.assertEqual(receipt.read_bytes(), data)

    def test_concurrent_binary_apply_serializes_under_writer_lock_preventing_stale_overwrite(self):
        write_bytes(self.home / "bin/tool.exe", b"bin\n")
        catalog = {"binaries": {"tool": {"executable": "bin/tool.exe"}}}

        entered = threading.Event()
        release = threading.Event()
        errors_a = []
        second_calls = []

        class PausedRunner:
            def run_stdout(self, executable, args):
                entered.set()
                release.wait(timeout=10)
                return skill_bytes("tool", body="version-1\n")

            def run_moshi_install(self, executable, stage, targets):
                raise AssertionError("unexpected")

        class ContendingRunner:
            def run_stdout(self, executable, args):
                second_calls.append(executable)
                return skill_bytes("tool", body="version-2\n")

            def run_moshi_install(self, executable, stage, targets):
                raise AssertionError("unexpected")

        def run_first():
            try:
                self.publish(catalog, runner=PausedRunner())
            except BaseException as exc:
                errors_a.append(exc)

        worker = threading.Thread(target=run_first)
        worker.start()
        try:
            self.assertTrue(entered.wait(timeout=10), "first publisher did not enter runner")
            # Second overlapping apply MUST fail nonblocking immediately without running its binary.
            with self.assertRaisesRegex(publisher.PublicationError, "another skill publisher"):
                self.publish(catalog, runner=ContendingRunner())
            self.assertEqual(second_calls, [])
        finally:
            release.set()
            worker.join(timeout=10)
        self.assertEqual(errors_a, [])
        self.assertEqual(
            (self.home / SOURCES_REL / "tool/skills/tool/SKILL.md").read_bytes(),
            skill_bytes("tool", body="version-1\n"),
        )

    def test_multi_root_link_failure_retarget_rollback_probe_and_fresh_home_restoration(self):
        first_root, initial = self.simple_archive("first", "one")
        self.publish(initial)
        before = managed_snapshot(self.home)

        # 1. Fail on creating the second target root's link for 'two' without depending on internal staging layout.
        write_skill(first_root, "skills/two", "two")
        original_link = publisher._create_directory_link
        two_calls = [0]

        def fail_second_link_for_two(link, target):
            if Path(link).name == "two":
                two_calls[0] += 1
                if two_calls[0] == 2:
                    raise OSError("injected second-root link failure")
            return original_link(link, target)

        with mock.patch.object(publisher, "_create_directory_link", side_effect=fail_second_link_for_two):
            with self.assertRaisesRegex(publisher.PublicationError, "previous outputs were restored"):
                self.publish(initial)
        self.assertEqual(two_calls[0], 2)
        self.assertEqual(managed_snapshot(self.home), before)
        self.assertFalse((self.home / WORK_REL).exists())
        shutil.rmtree(first_root / "skills/two")

        # 2. Displacing/retargeting two existing directory links (agents + claude) from source A to B rolls back on receipt failure.
        second_root, replacement = self.simple_archive("second", "one")
        write_bytes(second_root / "skills/one/SKILL.md", skill_bytes("one", body="from second\n"))
        with mock.patch.object(
            publisher, "_write_receipt", side_effect=OSError("injected receipt failure")
        ):
            with self.assertRaisesRegex(publisher.PublicationError, "previous outputs were restored"):
                self.publish(replacement)
        self.assertEqual(managed_snapshot(self.home), before)
        expected_target = os.path.normcase(str(self.home / SOURCES_REL / "first/skills/one"))
        self.assertEqual(normalized_link_target(self.home / ".agents/skills/one"), expected_target)
        self.assertEqual(normalized_link_target(self.home / ".claude/skills/one"), expected_target)
        self.assertFalse(os.path.lexists(self.home / SOURCES_REL / "second"))
        self.assertFalse((self.home / WORK_REL).exists())

        # 3. Symlink privilege probe runs before ANY mutating transaction (content-only update AND retirement),
        # while dry-run and unchanged no-op stay zero-write and succeed without probing.
        with mock.patch.object(
            publisher, "_create_directory_link", side_effect=OSError("privilege missing")
        ):
            self.assertEqual(self.publish(initial, dry_run=True).actions, ())
            self.assertEqual(self.publish(initial).actions, ())
            # Content-only update (zero link changes) must fail probe and preserve live outputs.
            write_bytes(first_root / "skills/one/SKILL.md", skill_bytes("one", body="v2 content\n"))
            with self.assertRaisesRegex(publisher.PublicationError, "previous outputs were restored"):
                self.publish(initial)
            self.assertEqual(managed_snapshot(self.home), before)
            # Retirement (zero link creations) must also fail probe and preserve live outputs.
            with self.assertRaisesRegex(publisher.PublicationError, "previous outputs were restored"):
                self.publish({"archives": {}, "binaries": {}})
            self.assertEqual(managed_snapshot(self.home), before)

        # 4. Missing symlink privilege during probe AND fresh lock-marker fsync failure
        # both restore the ENTIRE fresh home cleanly (including lock and store parent dirs).
        fresh_home = self.root / "fresh-no-symlink"
        fresh_home.mkdir()
        fresh_src = fresh_home / "inputs/ex"
        write_skill(fresh_src, "skills/one", "one")
        before_fresh = snapshot_entry(fresh_home)
        with mock.patch.object(
            publisher, "_create_directory_link", side_effect=OSError("privilege missing")
        ):
            with self.assertRaisesRegex(publisher.PublicationError, "previous outputs were restored"):
                publisher.publish(fresh_home, {"archives": {"ex": {"directory": "inputs/ex"}}})
        self.assertEqual(snapshot_entry(fresh_home), before_fresh)
        self.assertFalse((fresh_home / ".local").exists())
        self.assertFalse((fresh_home / ".agents").exists())
        self.assertFalse((fresh_home / ".claude").exists())

        with mock.patch.object(os, "fsync", side_effect=OSError("fixture disk error")):
            with self.assertRaisesRegex(publisher.PublicationError, "fixture disk error"):
                publisher.publish(fresh_home, {"archives": {"ex": {"directory": "inputs/ex"}}})
        self.assertEqual(snapshot_entry(fresh_home), before_fresh)
        self.assertFalse((fresh_home / ".local").exists())

    def test_post_commit_cleanup_failure_preserves_committed_state_and_reports_success(self):
        root, catalog = self.simple_archive("example", "one")
        self.publish(catalog)
        write_bytes(root / "skills/one/SKILL.md", skill_bytes("one", body="committed v2\n"))

        with mock.patch.object(
            publisher, "_cleanup_work", side_effect=OSError("injected cleanup failure")
        ):
            with self.assertRaisesRegex(publisher.PublicationError, "publication committed") as raised:
                self.publish(catalog)
        self.assertTrue(raised.exception.committed)
        self.assertIsNotNone(raised.exception.report)
        self.assertEqual(
            (self.home / ".claude/skills/one/SKILL.md").read_bytes(),
            skill_bytes("one", body="committed v2\n"),
        )
        self.assertTrue((self.home / WORK_REL).exists())
        with self.assertRaisesRegex(publisher.PublicationError, "inspect it manually"):
            self.publish(catalog)


class LocalBinaryRunnerSmokeTests(unittest.TestCase):
    def test_local_runner_through_publish_handles_utf8_invalid_utf8_errors_timeouts_and_moshi_sandbox(self):
        if not SYMLINKS_AVAILABLE:
            self.skipTest(SYMLINK_REASON)
        with tempfile.TemporaryDirectory(prefix="runner ' ‘quoted’ 雪 ") as temporary:
            root = Path(temporary)
            home = root / "home ' 雪"
            home.mkdir()
            script = root / "emit ' skill 雪.py"
            script.write_text(
                "import sys, time\n"
                "mode = sys.argv[1]\n"
                "if mode == 'ok':\n"
                "    sys.stdout.buffer.write(\n"
                "        '---\\nname: real-tool\\ndescription: Real UTF-8 café\\n---\\nline1\\r\\ncafé\\r\\n'.encode('utf-8')\n"
                "    )\n"
                "elif mode == 'bad-utf8':\n"
                "    sys.stdout.buffer.write(b'---\\nname: real-tool\\ndescription: \\xff\\xfe\\n---\\n')\n"
                "elif mode == 'fail':\n"
                "    sys.stderr.write('boom stderr\\n')\n"
                "    sys.exit(17)\n"
                "elif mode == 'slow':\n"
                "    time.sleep(5)\n",
                encoding="utf-8",
            )
            # Place a thin executable wrapper inside user_home so publish() resolves it within anchor.
            user_home = root / "user-home"
            if os.name == "nt":
                wrapper = user_home / "bin/real-tool.cmd"
                write_bytes(
                    wrapper,
                    f'@"{sys.executable}" "{script}" %*\r\n'.encode("utf-8"),
                )
                exe_rel = "bin/real-tool.cmd"
            else:
                wrapper = user_home / "bin/real-tool"
                write_bytes(
                    wrapper,
                    f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n'.encode("utf-8"),
                )
                os.chmod(wrapper, 0o755)
                exe_rel = "bin/real-tool"

            def make_catalog(mode_arg):
                return {
                    "binaries": {
                        "real-tool": {
                            "executable": exe_rel,
                            "args": [mode_arg],
                        }
                    }
                }

            # 1. Valid UTF-8 + CRLF publishes cleanly through real LocalBinaryRunner.
            report = publisher.publish(
                home,
                make_catalog("ok"),
                user_home=user_home,
                runner=publisher.LocalBinaryRunner(timeout=10.0),
            )
            self.assertEqual(dict(report.sources), {"real-tool": ("real-tool",)})
            published = (home / SOURCES_REL / "real-tool/skills/real-tool/SKILL.md").read_bytes()
            self.assertEqual(
                published,
                "---\nname: real-tool\ndescription: Real UTF-8 café\n---\nline1\r\ncafé\r\n".encode("utf-8"),
            )
            before = managed_snapshot(home)

            # 2. Invalid UTF-8 emitted by real subprocess is refused and preserves prior outputs.
            with self.assertRaisesRegex(publisher.PublicationError, "UTF-8"):
                publisher.publish(
                    home,
                    make_catalog("bad-utf8"),
                    user_home=user_home,
                    runner=publisher.LocalBinaryRunner(timeout=10.0),
                )
            self.assertEqual(managed_snapshot(home), before)

            # 3. Non-zero exit and timeout are refused and preserve prior outputs.
            with self.assertRaisesRegex(publisher.PublicationError, "status 17.*boom stderr"):
                publisher.publish(
                    home,
                    make_catalog("fail"),
                    user_home=user_home,
                    runner=publisher.LocalBinaryRunner(timeout=10.0),
                )
            self.assertEqual(managed_snapshot(home), before)

            with self.assertRaisesRegex(publisher.PublicationError, "timed out"):
                publisher.publish(
                    home,
                    make_catalog("slow"),
                    user_home=user_home,
                    runner=publisher.LocalBinaryRunner(timeout=0.3),
                )
            self.assertEqual(managed_snapshot(home), before)

            # 4. Default LocalBinaryRunner loads the authoritative repo generate_hooks.py sandbox.
            fake_exe = root / "moshi-hook.exe"
            real_stage = root / "real-moshi-stage"
            real_stage.mkdir()
            observed_calls = []

            def inspect_moshi_subprocess(args, *, cwd, env, stdin, **kw):
                observed_calls.append((args, cwd, env, stdin))
                return subprocess.CompletedProcess(args, 0, b"", b"")

            with mock.patch.dict(
                os.environ,
                {"SystemRoot": str(root), "CODEX_HOME": "live", "MOSHI_PAIRING_TOKEN": "secret"},
            ), mock.patch.object(subprocess, "run", side_effect=inspect_moshi_subprocess):
                publisher.LocalBinaryRunner().run_moshi_install(
                    fake_exe, real_stage, ("claude", "codex")
                )
            self.assertEqual(len(observed_calls), 1)
            call_args, call_cwd, call_env, call_stdin = observed_calls[0]
            self.assertEqual(call_args, [fake_exe, "install", "--target", "claude,codex"])
            self.assertEqual(call_cwd, real_stage)
            self.assertEqual(call_stdin, subprocess.DEVNULL)
            self.assertNotIn("CODEX_HOME", call_env)
            self.assertNotIn("MOSHI_PAIRING_TOKEN", call_env)
            self.assertTrue(call_env["MOSHI_SOCKET_PATH"].startswith(r"\\.\pipe\chezmoi-moshi-"))


class CliContractTests(PublisherCase):
    def setUp(self):
        super().setUp()
        self.user_home = self.root / "user-profile"
        self.user_home.mkdir()
        self.config = self.root / "agent-skills.toml"
        root = self.source_root("example")
        write_skill(root, "skills/one", "one")
        write_bytes(self.user_home / "scoop/apps/tool/current/tool.exe", b"bin\n")
        self.config.write_text(
            '[agent_skills.archives.example]\n'
            'directory = "inputs/example"\n\n'
            '[agent_skills.binaries.opt-absent]\n'
            'executable = "scoop/apps/missing/current/missing.exe"\n'
            'required = false\n',
            encoding="utf-8",
        )

    def run_cli(self, *arguments, config=None, expect_exit=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = publisher.main([
                "--home", str(self.home),
                "--user-home", str(self.user_home),
                "--config", str(self.config if config is None else config),
                *arguments,
            ])
        self.assertEqual(status, expect_exit, stderr.getvalue())
        return stdout.getvalue(), stderr.getvalue()

    def test_cli_preview_publish_noop_and_zero_marketplace_instructions(self):
        self.require_symlinks()
        before = snapshot_entry(self.home)
        preview_out, preview_err = self.run_cli("--dry-run")
        self.assertEqual(preview_err, "")
        self.assertEqual(snapshot_entry(self.home), before)
        self.assertIn("Publication preview:", preview_out)
        self.assertIn("would publish source example", preview_out)
        self.assertIn("Skipped absent optional binaries: opt-absent", preview_out)
        self.assertNotIn("claude plugin", preview_out)

        real_out, real_err = self.run_cli()
        self.assertEqual(real_err, "")
        self.assertIn("Publication actions:", real_out)
        self.assertIn("publish source example", real_out)
        self.assertNotIn("claude plugin", real_out)

        noop_out, _ = self.run_cli()
        self.assertIn("already up to date", noop_out)
        self.assertNotIn("claude plugin", noop_out)

    def test_cli_reserves_static_repo_skills_and_retired_herdr_but_allows_herdr_core(self):
        # Retired 'herdr' and static repo skills (e.g. 'traceability') are reserved.
        for name in ("herdr", "traceability"):
            with self.subTest(name=name):
                root = self.source_root(f"bad-{name}")
                write_skill(root, f"skills/{name}", name)
                cfg = self.root / f"bad-{name}.toml"
                cfg.write_text(
                    f'[agent_skills.archives.bad]\ndirectory = "inputs/bad-{name}"\n',
                    encoding="utf-8",
                )
                _, stderr = self.run_cli("--dry-run", config=cfg, expect_exit=1)
                self.assertIn("reserved", stderr)
                self.assertIn(name, stderr)

        # 'herdr-core' is NOT reserved because the unified publisher owns it now.
        root = self.source_root("ok-herdr-core")
        write_skill(root, "skills/herdr-core", "herdr-core")
        cfg = self.root / "ok-herdr-core.toml"
        cfg.write_text(
            '[agent_skills.archives.ok]\ndirectory = "inputs/ok-herdr-core"\n',
            encoding="utf-8",
        )
        self.run_cli("--dry-run", config=cfg, expect_exit=0)


class RepositoryDeclarationTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.catalog_path = REPO_ROOT / ".chezmoidata" / "agent-skills.toml"
        cls.catalog = tomllib.loads(cls.catalog_path.read_text("utf-8"))
        cls.pins_data = tomllib.loads((REPO_ROOT / ".chezmoidata.toml").read_text("utf-8"))

    def test_catalog_declares_exact_archives_and_binaries_and_pins_stay_separate(self):
        self.assertNotIn("agent_skills", self.pins_data)
        agent_skills = self.catalog["agent_skills"]
        self.assertEqual(set(agent_skills), {"archives", "binaries"})

        archives = agent_skills["archives"]
        self.assertEqual(set(archives), {"mattpocock-skills", "humanlayer"})
        self.assertEqual(
            archives["mattpocock-skills"],
            {"directory": ".local/share/llm-agents/plugins/mattpocock-skills"},
        )
        self.assertEqual(
            archives["humanlayer"],
            {
                "directory": ".local/share/llm-agents/sources/humanlayer",
                "include": ["plugins/show-me/skills/show-me"],
                "exclude": ["plugins/show-me/skills/show-me/agents/openai.yaml"],
            },
        )

        binaries = agent_skills["binaries"]
        self.assertEqual(set(binaries), {"herdr-core", "moshi-visuals"})
        self.assertEqual(
            binaries["herdr-core"]["executable"],
            "scoop/apps/herdr-core/current/herdr-core.exe",
        )
        self.assertEqual(binaries["herdr-core"]["expect_prefix"], "# hc manual (herdr-core)")
        self.assertIn("`HC_TERMINAL_ID`", binaries["herdr-core"]["preamble"])
        self.assertEqual(
            binaries["moshi-visuals"],
            {
                "executable": "{LOCALAPPDATA}/Programs/Moshi Hook/bin/moshi-hook.exe",
                "mode": "moshi-install",
                "required": False,
                "targets": ["claude", "codex"],
            },
        )

        pins = self.pins_data["external_resources"]["pins"]
        humanlayer = pins["humanlayer_skills"]
        self.assertEqual(set(humanlayer), {"url", "sha256", "update"})
        self.assertRegex(humanlayer["sha256"], r"^[0-9a-f]{64}$")
        matt = pins["mattpocock_skills"]
        self.assertEqual(set(matt), {"url", "sha256", "update"})
        self.assertEqual(
            matt["url"],
            "https://github.com/mattpocock/skills/archive/refs/tags/"
            f"{quote(matt['update']['tag'], safe='')}.tar.gz",
        )

    @unittest.skipUnless(SYMLINKS_AVAILABLE, SYMLINK_REASON)
    def test_repository_catalog_end_to_end_publishes_archives_and_binaries_and_preserves_static_skills(self):
        manifest_bytes = (
            REPO_ROOT / "tests/fixtures/mattpocock_skills_v1.3.1_plugin.json"
        ).read_bytes()
        upstream = json.loads(manifest_bytes)

        with tempfile.TemporaryDirectory(prefix="repo-catalog-e2e-") as temporary:
            root = Path(temporary)
            home = root / "home"
            user_home = root / "user-home"
            local_app = root / "localappdata"
            home.mkdir()
            user_home.mkdir()

            # Pre-seed static repo-authored skills in .agents/skills to verify non-interference.
            static_src = REPO_ROOT / "dot_agents" / "skills"
            static_names = sorted(p.name for p in static_src.iterdir() if p.is_dir())
            self.assertTrue(static_names)
            static_snapshots = {}
            for name in static_names:
                dest = home / ".agents/skills" / name
                shutil.copytree(static_src / name, dest)
                static_snapshots[name] = snapshot_entry(dest)

            # Populate Matt Pocock fixture (including upstream root AGENTS.md -> CLAUDE.md alias symlink).
            matt_root = home / ".local/share/llm-agents/plugins/mattpocock-skills"
            write_bytes(matt_root / ".claude-plugin/plugin.json", manifest_bytes)
            write_bytes(matt_root / "LICENSE", b"Matt MIT\n")
            write_bytes(matt_root / "CLAUDE.md", b"# Upstream instructions\n")
            os.symlink("CLAUDE.md", str(matt_root / "AGENTS.md"))
            for relative in upstream["skills"]:
                write_skill(matt_root, relative)
            write_skill(matt_root, "skills/in-progress/draft", "draft")
            write_bytes(matt_root / "skills/engineering/implement-spec/templates/spec.md", b"spec\n")

            # Populate HumanLayer fixture
            hl_root = home / ".local/share/llm-agents/sources/humanlayer"
            write_skill(hl_root, "plugins/show-me/skills/show-me", "show-me")
            write_bytes(hl_root / "plugins/show-me/skills/show-me/references/detail.md", b"detail\n")
            write_bytes(
                hl_root / "plugins/show-me/skills/show-me/agents/openai.yaml",
                b"policy:\n  allow_implicit_invocation: false\n",
            )
            write_skill(hl_root, "plugins/rpi/skills/rpi", "rpi")
            write_bytes(hl_root / "LICENSE", b"HumanLayer Apache\n")

            # Populate HerdR Core executable in user_home; omit Moshi initially.
            write_bytes(user_home / "scoop/apps/herdr-core/current/herdr-core.exe", b"hc\n")
            hc_manual = b"# hc manual (herdr-core)\n\nFixture manual.\n"
            moshi_skill = skill_bytes("moshi-visuals", description="Inline visuals")

            def moshi_emit(_exe, stage, _targets):
                write_bytes(stage / ".claude/skills/moshi-visuals/SKILL.md", moshi_skill)
                write_bytes(stage / ".codex/skills/moshi-visuals/SKILL.md", moshi_skill)

            runner = FakeRunner(
                stdout_map={"herdr-core.exe": hc_manual},
                moshi_handler=moshi_emit,
            )
            expected_reserved = tuple(sorted({"herdr", *static_names}))

            report = publisher.publish(
                home,
                self.catalog_path,
                reserved_names=expected_reserved,
                user_home=user_home,
                env={"LOCALAPPDATA": str(local_app)},
                runner=runner,
            )
            matt_names = {Path(r).name for r in upstream["skills"]}
            expected_universal = matt_names | {"show-me", "herdr-core"}
            self.assertEqual(report.skipped, ("moshi-visuals",))
            self.assertEqual(set(report.targets["agents"]), expected_universal)
            self.assertEqual(set(report.targets["claude"]), expected_universal)
            self.assertNotIn("codex", report.targets)
            self.assertEqual((home / SOURCES_REL / "humanlayer/LICENSE").read_bytes(), b"HumanLayer Apache\n")
            self.assertFalse((home / SOURCES_REL / "humanlayer/skills/show-me/agents/openai.yaml").exists())
            self.assertFalse((home / ".agents/skills/draft").exists())
            self.assertFalse((home / ".agents/skills/rpi").exists())

            # Install Moshi -> links ONLY in claude and codex, never agents.
            write_bytes(local_app / "Programs/Moshi Hook/bin/moshi-hook.exe", b"moshi\n")
            report_with_moshi = publisher.publish(
                home,
                self.catalog_path,
                reserved_names=expected_reserved,
                user_home=user_home,
                env={"LOCALAPPDATA": str(local_app)},
                runner=runner,
            )
            self.assertEqual(report_with_moshi.skipped, ())
            self.assertEqual(set(report_with_moshi.targets["agents"]), expected_universal)
            self.assertEqual(
                set(report_with_moshi.targets["claude"]),
                expected_universal | {"moshi-visuals"},
            )
            self.assertEqual(report_with_moshi.targets["codex"], ("moshi-visuals",))

            # Static repo-authored skills are untouched throughout.
            for name, expected in static_snapshots.items():
                self.assertEqual(snapshot_entry(home / ".agents/skills" / name), expected)

    def test_retired_files_are_absent_static_marketplace_and_ignore_rules_are_clean(self):
        obsolete = [
            "dot_config/claude-code-chezmoi/marketplace-base.json",
            ".chezmoiscripts/run_after_shared-agent-skills.ps1.tmpl",
            ".chezmoiscripts/run_after_herdr-core-skill.ps1.tmpl",
            "dot_local/share/llm-agents/skills/.chezmoiexternal.toml.tmpl",
        ]
        for relative in obsolete:
            with self.subTest(obsolete=relative):
                self.assertFalse((REPO_ROOT / relative).exists())

        static_marketplace = json.loads(
            (REPO_ROOT / "dot_config/claude-code-chezmoi/dot_claude-plugin/marketplace.json").read_text("utf-8")
        )
        self.assertEqual(
            static_marketplace,
            {
                "name": "chezmoi",
                "description": "Local marketplace managed by chezmoi for the claude-code-chezmoi MCP plugin.",
                "owner": {"name": "ningw"},
                "plugins": [
                    {
                        "name": "user-mcps",
                        "description": "User-scope MCP servers.",
                        "source": "./plugins/user-mcps",
                    }
                ],
            },
        )

        ignored = {
            line.strip()
            for line in (REPO_ROOT / ".chezmoiignore").read_text("utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        self.assertIn("manage_skills.py", ignored)
        self.assertIn(".local/share/llm-agents/skill-store/", ignored)
        self.assertIn("unified-agent-skills-spec.md", ignored)
        for retired in (
            ".config/claude-code-chezmoi/generated-skills/",
            ".config/claude-code-chezmoi/.claude-plugin/marketplace.json",
            ".config/claude-code-chezmoi/.skill-publisher*",
        ):
            self.assertNotIn(retired, ignored)

    def test_python_dsc_resource_is_version_aware_idempotent_and_uses_managed_scoop_paths(self):
        document = (REPO_ROOT / "configuration.dsc.yaml").read_text("utf-8")
        matches = list(
            re.finditer(
                r"(?ms)^    - resource: PSDscResources/Script\r?\n"
                r"      id: ScoopPython\r?\n"
                r"(?P<body>.*?)(?=^    - resource:|\Z)",
                document,
            )
        )
        self.assertEqual(len(matches), 1)
        body = matches[0].group("body").replace("\r\n", "\n")
        for fragment in (
            "dependsOn:\n        - ScoopBootstrap",
            '$python = "$env:USERPROFILE\\scoop\\apps\\python\\current\\python.exe"',
            "3.11.0",
            "Managed Python failed version verification after Scoop completed.",
        ):
            self.assertIn(fragment, body)


@unittest.skipUnless(CHEZMOI, "chezmoi is not on PATH; template rendering requires it")
class TemplateAndHookExecutionTests(unittest.TestCase):
    def test_claude_settings_enables_only_static_user_mcps_and_hook_is_windows_only(self):
        settings = json.loads(
            llm_test_support.render_template("dot_claude/settings.json.tmpl")
        )
        self.assertEqual(settings["enabledPlugins"], {"user-mcps@chezmoi": True})

        rendered_linux = llm_test_support.render_template(
            ".chezmoiscripts/run_after_agent-skills.ps1.tmpl",
            extra_data={"chezmoi": {"os": "linux"}},
        )
        self.assertEqual(rendered_linux.strip(), "")

    @unittest.skipUnless(POWERSHELL, "PowerShell is not on PATH; hook execution requires it")
    def test_unified_hook_transports_quoted_non_ascii_paths_and_handles_errors(self):
        with tempfile.TemporaryDirectory(prefix="skills-hook-exec ") as temporary:
            root = Path(temporary)
            user_home = root / "user ' ‘quoted’ 雪"
            dest_home = root / "dest ' ‘quoted’ 雪"
            source_dir = root / "source ' ‘quoted’ 雪"
            user_home.mkdir()
            dest_home.mkdir()
            rendered_hook = llm_test_support.render_template(
                ".chezmoiscripts/run_after_agent-skills.ps1.tmpl",
                home=user_home,
                dest_dir=dest_home,
                source_dir=source_dir,
            )
            hook_script = root / "run_after_agent-skills.ps1"
            hook_script.write_text(rendered_hook, encoding="utf-8")

            spy = root / "python spy.ps1"
            spy.write_text(
                "[IO.File]::WriteAllText($env:SPY_OUTPUT, "
                "(ConvertTo-Json -Compress -InputObject @($args)))\n"
                "$global:LASTEXITCODE = [int]$env:SPY_EXIT\n",
                encoding="utf-8",
            )
            spy_output = root / "spy-args.json"

            # Put a decoy python on PATH to prove the hook never falls back to unmanaged PATH Python.
            decoy_bin = root / "decoy-path"
            decoy_bin.mkdir()
            decoy_marker = root / "decoy-ran.txt"
            (decoy_bin / "python.cmd").write_text(
                f'@echo decoy > "{decoy_marker}"\r\n', encoding="utf-8"
            )

            def run_hook(*extra_args, exit_code=0, prepend_path=None):
                env = os.environ.copy()
                env["SPY_OUTPUT"] = str(spy_output)
                env["SPY_EXIT"] = str(exit_code)
                if prepend_path is not None:
                    env["PATH"] = f"{prepend_path}{os.pathsep}{env.get('PATH', '')}"
                return subprocess.run(
                    [
                        POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive",
                        "-ExecutionPolicy", "Bypass", "-File", str(hook_script),
                        *map(str, extra_args),
                    ],
                    capture_output=True, text=True, encoding="utf-8",
                    cwd=root, env=env, timeout=30, check=False,
                )

            # 1. Default encoded destDir, homeDir, and sourceDir transport verbatim with quotes and Unicode.
            res = run_hook("-PythonExecutable", spy, "-DryRun")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                json.loads(spy_output.read_text("utf-8-sig")),
                [
                    "-I", "-B", "-X", "utf8",
                    (source_dir / "manage_skills.py").as_posix(),
                    "--home", dest_home.as_posix(),
                    "--user-home", user_home.as_posix(),
                    "--dry-run",
                ],
            )
            spy_output.unlink()

            # 2. Missing default managed Scoop Python fails without falling back to PATH Python.
            missing = run_hook(prepend_path=decoy_bin)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("Managed Python is missing", missing.stderr)
            self.assertFalse(spy_output.exists())
            self.assertFalse(decoy_marker.exists())

            # 3. Non-zero exit code from publisher propagates cleanly.
            failed = run_hook("-PythonExecutable", spy, exit_code=23)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Agent skill publication failed (exit 23)", failed.stderr)


if __name__ == "__main__":
    unittest.main()
