#!/usr/bin/env python3
"""Publish dynamic agent skills from external archives and local binaries.

The publisher owns a single centralized backing store, one schema-1 ownership
receipt, one exclusive writer lock, and directory symlinks into canonical
harness skill roots.  It never fetches archives, installs Claude plugins, or
adopts unowned files.  Caught pre-commit failures roll back in reverse order;
abrupt process crash leaves the staging workspace for manual inspection.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import ntpath
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, NamedTuple, Protocol


STORE_REL = ".local/share/llm-agents/skill-store"
SOURCES_REL = f"{STORE_REL}/sources"
RECEIPT_REL = f"{STORE_REL}/.skill-publisher.json"
LOCK_REL = f"{STORE_REL}/.skill-publisher.lock"
WORK_REL = f"{STORE_REL}/.skill-publisher-work"
LOCK_MARKER = b"chezmoi skill publisher lock\n"

TARGET_ROOTS: Mapping[str, str] = MappingProxyType(
    {
        "agents": ".agents/skills",
        "claude": ".claude/skills",
        "codex": ".codex/skills",
    }
)
DEFAULT_TARGETS: tuple[str, ...] = ("agents", "claude")
MOSHI_ALLOWED_TARGETS: frozenset[str] = frozenset({"claude", "codex"})
_MOSHI_AGENT_ROOTS: tuple[str, ...] = (
    ".agents",
    ".claude",
    ".codex",
    ".copilot",
    ".config/opencode",
    ".pi",
)
_MOSHI_SKILL_ROOTS: frozenset[str] = frozenset(
    {
        ".agents/skills",
        ".claude/skills",
        ".codex/skills",
        ".copilot/skills",
        ".config/opencode/skills",
        ".pi/agent/skills",
    }
)
_ALLOWED_EXE_ENV_VARS: frozenset[str] = frozenset({"LOCALAPPDATA", "APPDATA"})
_ENV_PREFIX_RE = re.compile(r"\A\{([A-Za-z0-9_]+)\}/(.+)\Z")
_BINARY_COMMON_FIELDS = frozenset({"executable", "mode", "required", "targets"})
_BINARY_STDOUT_FIELDS = _BINARY_COMMON_FIELDS | frozenset(
    {"args", "description", "expect_prefix", "preamble"}
)

NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_HEADER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.S)
_HEADER_NAME_VALUE_RE = re.compile(
    r'\A(?:([a-z0-9-]+)|"([a-z0-9-]+)"|\'([a-z0-9-]+)\')(?:[ \t]+#.*)?[ \t]*\Z'
)
_BLOCK_SCALAR_RE = re.compile(
    r"\A[|>](?:[+-](?P<indent_a>[1-9])?|(?P<indent_b>[1-9])[+-]?)?(?:[ \t]+#.*)?[ \t]*\Z"
)
_DOUBLE_QUOTED_RE = re.compile(
    r'\A("(?:[^"\\]|\\.)*")(?:[ \t]+#.*)?[ \t]*\Z'
)
_SINGLE_QUOTED_RE = re.compile(
    r"\A'((?:[^']|'')*)'(?:[ \t]+#.*)?[ \t]*\Z"
)
_YAML_NUMBER_RE = re.compile(
    r"\A[+-]?(?:0x[0-9a-fA-F]+|0o[0-7]+|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)\Z"
)
_YAML_PLAIN_COLON_RE = re.compile(r":(?:[ \t]|\Z)")
_YAML_NONSTRING_PLAIN = frozenset(
    {"null", "~", "true", "false", "yes", "no", "on", "off", ".nan", ".inf", "+.inf", "-.inf"}
)
_YAML_UNSUPPORTED_LEAD = frozenset("-?:,[]{}#&*!|>'\"%@`")

_WINDOWS_INVALID = frozenset('<>:"\\|?*')
_WINDOWS_DEVICES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{number}" for number in range(1, 10)}
    | {f"lpt{number}" for number in range(1, 10)}
    | {f"com{number}" for number in "¹²³"}
    | {f"lpt{number}" for number in "¹²³"}
)
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IO_REPARSE_TAG_SYMLINK = 0xA000000C

_MANIFEST_PATH = ".claude-plugin/plugin.json"
_MARKETPLACE_PATH = ".claude-plugin/marketplace.json"
_ROOT_LICENSES: tuple[str, ...] = ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING")
_PACKAGE_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "pnpm-lock.yaml",
    }
)
_MATT_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "grill-me": ("grilling",),
    "grill-with-docs": ("grilling", "domain-modeling"),
    "tdd": ("codebase-design",),
    "implement": ("code-review", "tdd"),
    "implement-spec": ("code-review", "tdd", "setup-matt-pocock-skills"),
    "improve-codebase-architecture": (
        "codebase-design",
        "grilling",
        "domain-modeling",
    ),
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


class PublicationError(ValueError):
    """The requested publication was refused or could not be completed."""

    def __init__(
        self,
        message: str,
        *,
        committed: bool = False,
        report: Report | None = None,
    ) -> None:
        super().__init__(message)
        self.committed = committed
        self.report = report


class BinaryRunner(Protocol):
    """External binary execution port for local-binary skill sources."""

    def run_stdout(self, executable: Path, args: Sequence[str]) -> bytes:
        ...

    def run_moshi_install(
        self, executable: Path, stage: Path, targets: Sequence[str]
    ) -> None:
        ...


class LocalBinaryRunner:
    """Default production runner invoking local executables directly."""

    def __init__(self, *, timeout: float = 60.0) -> None:
        self._timeout = timeout

    def run_stdout(self, executable: Path, args: Sequence[str]) -> bytes:
        try:
            result = subprocess.run(
                [os.fspath(executable), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=self._timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise _error(
                f"binary {executable} timed out after {self._timeout:g}s"
            ) from exc
        except OSError as exc:
            raise _error(f"cannot execute binary {executable}: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            suffix = f": {detail}" if detail else ""
            raise _error(
                f"binary {executable} exited with status {result.returncode}{suffix}"
            )
        return result.stdout

    def run_moshi_install(
        self, executable: Path, stage: Path, targets: Sequence[str]
    ) -> None:
        generator_path = _absolute_path(
            Path(__file__).resolve().parent
            / ".chezmoitemplates"
            / "moshi"
            / "generate_hooks.py"
        )
        _assert_safe_existing_ancestors(
            generator_path, "moshi hook generator", require_leaf=True
        )
        st = os.lstat(generator_path)
        _reject_reparse(generator_path, st, "moshi hook generator")
        if not stat.S_ISREG(st.st_mode):
            raise _error(f"moshi hook generator is not a regular file: {generator_path}")
        spec = importlib.util.spec_from_file_location(
            "_chezmoi_moshi_generate_hooks", generator_path
        )
        if spec is None or spec.loader is None:
            raise _error(f"cannot load moshi hook generator from {generator_path}")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
            module.generate(executable, stage, targets=",".join(targets))
        except subprocess.TimeoutExpired as exc:
            raise _error(f"Moshi skill install timed out: {exc}") from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr
            detail = (
                stderr.decode("utf-8", errors="replace").strip()
                if isinstance(stderr, bytes)
                else str(stderr or "").strip()
            )
            suffix = f": {detail}" if detail else ""
            raise _error(
                f"Moshi skill install failed (exit {exc.returncode}){suffix}"
            ) from exc
        except (OSError, ValueError, AttributeError) as exc:
            raise _error(f"Moshi skill install failed: {exc}") from exc


@dataclass(frozen=True)
class PublishedFile:
    data: bytes
    executable: bool


@dataclass(frozen=True)
class Candidate:
    files: dict[str, PublishedFile]
    links: dict[str, dict[str, str]]
    digest: str

    @property
    def skill_names(self) -> tuple[str, ...]:
        return tuple(
            sorted({name for mapping in self.links.values() for name in mapping})
        )


@dataclass(frozen=True)
class Report:
    actions: tuple[str, ...]
    sources: Mapping[str, tuple[str, ...]]
    skipped: tuple[str, ...]
    removed: tuple[str, ...]
    targets: Mapping[str, tuple[str, ...]]


class _LinkKey(NamedTuple):
    target: str
    skill: str


@dataclass(frozen=True)
class _BinaryContext:
    home: Path
    user_home: Path
    env: Mapping[str, str]
    runner: BinaryRunner


@dataclass(frozen=True)
class _ReceiptSource:
    digest: str
    links: dict[str, dict[str, str]]


@dataclass(frozen=True)
class _Receipt:
    sources: dict[str, _ReceiptSource]


@dataclass
class _Plan:
    home: Path
    candidates: dict[str, Candidate]
    skipped: tuple[str, ...]
    old_receipt: _Receipt | None
    old_receipt_bytes: bytes | None
    receipt_bytes: bytes
    old_links: dict[_LinkKey, Path]
    new_links: dict[_LinkKey, Path]
    view_changes: dict[str, str]
    link_changes: dict[_LinkKey, str]
    receipt_change: bool
    actions: tuple[str, ...]
    report: Report


@dataclass(frozen=True)
class _Transfer:
    source: Path
    destination: Path
    witness: os.stat_result
    hardlink: bool = False


@dataclass
class _FileWrite:
    path: Path
    new: bytes
    old: bytes | None
    prepared: _Transfer | None = None
    preparing: bool = False


@dataclass
class _DirectoryAcquisition:
    path: Path
    state: str = "unattempted"
    witness: os.stat_result | None = None


@dataclass
class _TransactionRecord:
    work: _DirectoryAcquisition
    backed_views: list[tuple[_Transfer, str]]
    backed_links: list[tuple[_Transfer, Path]]
    installed_views: list[tuple[_Transfer, str]]
    created_links: list[tuple[_Transfer, Path]]
    file_writes: list[_FileWrite]
    created_directories: list[_DirectoryAcquisition]

    @classmethod
    def empty(cls, work: Path) -> _TransactionRecord:
        return cls(_DirectoryAcquisition(work), [], [], [], [], [], [])


def json_bytes(value: Any) -> bytes:
    """Return the publisher's canonical UTF-8 JSON representation."""

    return (
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def tree_digest(files: Mapping[str, PublishedFile]) -> str:
    """Hash a canonical inventory of relative names, modes, and file bytes."""

    inventory = [
        [name, file.executable, hashlib.sha256(file.data).hexdigest()]
        for name, file in sorted(files.items())
    ]
    return hashlib.sha256(json_bytes(inventory)).hexdigest()


def _error(message: str) -> PublicationError:
    return PublicationError(message)


def _validate_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or len(value) > 64 or not NAME_RE.fullmatch(value):
        raise _error(
            f"{label} must match [a-z0-9]+(?:-[a-z0-9]+)* and be at most 64 characters"
        )
    return value


def _validate_literal_path(value: Any, label: str, *, allow_dot: bool) -> str:
    if not isinstance(value, str):
        raise _error(f"{label} must be a string")
    if value == ".":
        if allow_dot:
            return value
        raise _error(f"{label} may not be '.'")
    if not value:
        raise _error(f"{label} may not be empty")
    if value.startswith("/") or value.startswith("\\"):
        raise _error(f"{label} must be relative")
    if "\\" in value:
        raise _error(f"{label} must use forward slashes")

    for component in value.split("/"):
        if component in {"", ".", ".."}:
            raise _error(f"{label} contains an empty, dot, or dot-dot component")
        if component.endswith((" ", ".")):
            raise _error(f"{label} contains a component ending in a space or dot")
        if any(char in _WINDOWS_INVALID for char in component):
            raise _error(f"{label} contains a Windows-invalid character")
        if any(unicodedata.category(char) == "Cc" for char in component):
            raise _error(f"{label} contains a control character")
        device_stem = component.split(".", 1)[0].casefold()
        if device_stem in _WINDOWS_DEVICES:
            raise _error(f"{label} contains reserved Windows device name {component!r}")
    return value


def _path_parts(value: str) -> tuple[str, ...]:
    return () if value == "." else tuple(value.split("/"))


def _is_prefix(left: Sequence[str], right: Sequence[str]) -> bool:
    return len(left) <= len(right) and tuple(left) == tuple(right[: len(left)])


def _is_reparse(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _reject_reparse(path: Path, st: os.stat_result, label: str) -> None:
    if stat.S_ISLNK(st.st_mode) or _is_reparse(st):
        raise _error(f"{label} is a symlink or reparse point: {path}")


def _absolute_path(value: os.PathLike[str] | str) -> Path:
    return Path(os.path.abspath(os.fspath(value)))


def _all_absolute_ancestors(path: Path) -> list[Path]:
    result: list[Path] = []
    current = path
    while True:
        result.append(current)
        if current.parent == current:
            break
        current = current.parent
    result.reverse()
    return result


def _assert_safe_existing_ancestors(
    path: Path, label: str, *, require_leaf: bool = False
) -> None:
    for ancestor in _all_absolute_ancestors(path):
        if not os.path.lexists(ancestor):
            if ancestor == path and require_leaf:
                raise _error(f"{label} does not exist: {path}")
            continue
        try:
            st = os.lstat(ancestor)
        except OSError as exc:
            raise _error(f"cannot inspect {label} ancestor {ancestor}: {exc}") from exc
        _reject_reparse(ancestor, st, label)
        if ancestor != path and not stat.S_ISDIR(st.st_mode):
            raise _error(f"{label} ancestor is not a directory: {ancestor}")
    if require_leaf and not os.path.lexists(path):
        raise _error(f"{label} does not exist: {path}")


def _scan_case_matches(parent: Path, name: str, label: str) -> list[str]:
    try:
        with os.scandir(parent) as entries:
            return [
                entry.name for entry in entries if entry.name.casefold() == name.casefold()
            ]
    except OSError as exc:
        raise _error(f"cannot inspect {label} parent {parent}: {exc}") from exc


def _exact_existing_path(base: Path, relative: str, label: str) -> Path:
    current = base
    for component in _path_parts(relative):
        st = os.lstat(current)
        _reject_reparse(current, st, label)
        if not stat.S_ISDIR(st.st_mode):
            raise _error(f"{label} parent is not a directory: {current}")
        matches = _scan_case_matches(current, component, label)
        if component not in matches:
            if matches:
                raise _error(
                    f"{label} does not use exact source path spelling: "
                    f"expected {component!r}, found {matches!r}"
                )
            raise _error(f"{label} does not exist: {current / component}")
        current = current / component
    return current


def _strict_output_chain(home: Path, relative: str, label: str) -> bool:
    """Validate existing components and casing; return whether the leaf exists."""

    current = home
    components = _path_parts(relative)
    if not components:
        return True
    for index, component in enumerate(components):
        if not os.path.lexists(current):
            return False
        st = os.lstat(current)
        _reject_reparse(current, st, label)
        if not stat.S_ISDIR(st.st_mode):
            raise _error(f"{label} parent is not a directory: {current}")
        matches = _scan_case_matches(current, component, label)
        if not matches:
            return False
        if matches != [component]:
            raise _error(
                f"case-spelling collision at {current / component}: found {matches!r}"
            )
        current = current / component
        if index < len(components) - 1:
            child_st = os.lstat(current)
            _reject_reparse(current, child_st, label)
            if not stat.S_ISDIR(child_st.st_mode):
                raise _error(f"{label} parent is not a directory: {current}")
    return True


def _strict_slot(parent: Path, name: str, label: str) -> Path | None:
    if not os.path.lexists(parent):
        return None
    parent_st = os.lstat(parent)
    _reject_reparse(parent, parent_st, label)
    if not stat.S_ISDIR(parent_st.st_mode):
        raise _error(f"{label} parent is not a directory: {parent}")
    matches = _scan_case_matches(parent, name, label)
    if not matches:
        return None
    if matches != [name]:
        raise _error(f"case-spelling collision for {label}: found {matches!r}")
    return parent / name


def _read_regular_bytes(path: Path, label: str) -> bytes:
    _assert_safe_existing_ancestors(path, label, require_leaf=True)
    try:
        before = os.lstat(path)
    except OSError as exc:
        raise _error(f"cannot inspect {label} {path}: {exc}") from exc
    _reject_reparse(path, before, label)
    if not stat.S_ISREG(before.st_mode):
        raise _error(f"{label} is not a regular file: {path}")

    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise _error(f"cannot open {label} {path}: {exc}") from exc
    try:
        opened = os.fstat(descriptor)
        after_open = os.lstat(path)
        _reject_reparse(path, after_open, label)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(after_open.st_mode)
            or not os.path.samestat(opened, after_open)
        ):
            raise _error(f"{label} changed while being opened: {path}")
        with os.fdopen(descriptor, "rb") as input_file:
            descriptor = -1
            data = input_file.read()
        after_read = os.lstat(path)
    except OSError as exc:
        raise _error(f"cannot read {label} {path}: {exc}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    _reject_reparse(path, after_read, label)
    if not stat.S_ISREG(after_read.st_mode) or not os.path.samestat(opened, after_read):
        raise _error(f"{label} changed while being read: {path}")
    return data


def _pairs_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _error(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _parse_json_bytes(data: bytes, label: str) -> Any:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _error(f"{label} is not valid UTF-8: {exc}") from exc
    try:
        return json.loads(text, object_pairs_hook=_pairs_object)
    except PublicationError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise _error(f"{label} is not valid JSON: {exc}") from exc


def _check_selected_path_collisions(files: Mapping[str, PublishedFile], label: str) -> None:
    seen_components: dict[tuple[str, ...], tuple[str, ...]] = {}
    file_paths: set[tuple[str, ...]] = set()
    for name in sorted(files):
        parts = tuple(name.split("/"))
        folded: list[str] = []
        actual: list[str] = []
        for component in parts:
            folded.append(component.casefold())
            actual.append(component)
            folded_key = tuple(folded)
            actual_key = tuple(actual)
            previous = seen_components.get(folded_key)
            if previous is not None and previous != actual_key:
                raise _error(
                    f"{label} contains a case-spelling collision between "
                    f"{'/'.join(previous)!r} and {'/'.join(actual_key)!r}"
                )
            seen_components[folded_key] = actual_key
            if folded_key in file_paths and len(folded_key) < len(parts):
                raise _error(f"{label} contains a file/directory-prefix collision at {name!r}")
        folded_parts = tuple(component.casefold() for component in parts)
        if any(
            len(other) > len(folded_parts) and _is_prefix(folded_parts, other)
            for other in file_paths
        ):
            raise _error(f"{label} contains a file/directory-prefix collision at {name!r}")
        file_paths.add(folded_parts)


def _validate_targets(
    value: Any,
    label: str,
    *,
    allowed: Iterable[str] | None = None,
) -> tuple[str, ...]:
    if value is None:
        targets = DEFAULT_TARGETS
    else:
        if not isinstance(value, list) or not value:
            raise _error(f"{label} targets must be a nonempty list")
        seen: set[str] = set()
        parsed: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise _error(f"{label} targets must contain only strings")
            if item not in TARGET_ROOTS:
                raise _error(
                    f"{label} has unsupported target {item!r}; allowed: {', '.join(sorted(TARGET_ROOTS))}"
                )
            if item in seen:
                raise _error(f"{label} has duplicate target {item!r}")
            seen.add(item)
            parsed.append(item)
        targets = tuple(sorted(parsed))

    target_set = set(targets)
    if "agents" in target_set and "codex" in target_set:
        raise _error(
            f"{label} cannot combine 'agents' and 'codex' targets (causes duplicate discovery in Codex)"
        )
    if allowed is not None:
        allowed_set = set(allowed)
        disallowed = sorted(target_set - allowed_set)
        if disallowed:
            raise _error(
                f"{label} has disallowed targets {disallowed!r}; allowed: {sorted(allowed_set)!r}"
            )
    return targets


def _is_plain_yaml_string(value: str) -> bool:
    if not value or value[0] in _YAML_UNSUPPORTED_LEAD:
        return False
    unquoted = re.sub(r"[ \t]+#.*\Z", "", value).strip()
    if not unquoted:
        return False
    if any(ord(ch) < 0x20 for ch in unquoted):
        return False
    if _YAML_PLAIN_COLON_RE.search(unquoted):
        return False
    if unquoted.casefold() in _YAML_NONSTRING_PLAIN:
        return False
    if _YAML_NUMBER_RE.fullmatch(unquoted):
        return False
    return True


def _collect_indented_continuation(lines: Sequence[str], start: int) -> list[str]:
    cont_lines: list[str] = []
    for next_line in lines[start:]:
        if not next_line.strip():
            cont_lines.append(next_line)
        elif next_line[0] in {" ", "\t"}:
            cont_lines.append(next_line)
        else:
            break
    return cont_lines


def _validate_block_scalar_body(
    cont_lines: Sequence[str], declared_indent: int | None
) -> bool:
    nonblank = [ln for ln in cont_lines if ln.strip()]
    if not nonblank:
        return False

    def leading_spaces(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    if declared_indent is not None:
        block_indent = declared_indent
    else:
        first_indent = leading_spaces(nonblank[0])
        if first_indent < 1:
            return False
        block_indent = first_indent

    seen_content = False
    in_trailing_comments = False
    for ln in cont_lines:
        if not ln.strip():
            if not seen_content and ("\t" in ln or leading_spaces(ln) > block_indent):
                return False
            continue
        spaces = leading_spaces(ln)
        if spaces < block_indent:
            if ln[spaces:].startswith("#"):
                in_trailing_comments = True
                continue
            return False
        if in_trailing_comments:
            if not ln[spaces:].startswith("#"):
                return False
            continue
        seen_content = True
    return seen_content


def _extract_header_name(header_text: str, label: str) -> str:
    lines = header_text.splitlines()
    matches = [index for index, line in enumerate(lines) if line.startswith("name:")]
    if len(matches) != 1:
        raise _error(f"skill marker {label} must declare exactly one top-level name")
    index = matches[0]
    raw_after = lines[index][len("name:") :]
    if not raw_after or raw_after[0] not in {" ", "\t"}:
        raise _error(f"skill marker {label} has an unsupported name declaration")
    cont_lines = _collect_indented_continuation(lines, index + 1)
    if any(ln.strip() and not ln.lstrip().startswith("#") for ln in cont_lines):
        raise _error(f"skill marker {label} has an unsupported name declaration")
    match = _HEADER_NAME_VALUE_RE.fullmatch(raw_after.strip())
    if match is None:
        raise _error(f"skill marker {label} has an unsupported name declaration")
    raw_name = match[1] or match[2] or match[3]
    return _validate_name(raw_name, f"skill name in {label}")


def _has_nonempty_description(header_text: str) -> bool:
    """Validate a consciously supported subset of YAML string scalars for description.

    Accepted forms (all others fail closed):
    1. Single-line double-quoted JSON-compatible string (`"..."` [+ `# comment`]).
    2. Single-line single-quoted YAML string (`'...'` [+ `# comment`]).
    3. Space-indented block scalar (`|` / `>` with enforced declared or first-line indent).
    4. Single-line plain unquoted string (no `: ` mapping colon, no YAML null/bool/num).
    """
    lines = header_text.splitlines()
    matches = [index for index, line in enumerate(lines) if line.startswith("description:")]
    if len(matches) != 1:
        return False
    index = matches[0]
    raw_after = lines[index][len("description:") :]
    if raw_after and raw_after[0] not in {" ", "\t"}:
        return False
    value = raw_after.strip()

    cont_lines = _collect_indented_continuation(lines, index + 1)
    nonblank_cont = [ln for ln in cont_lines if ln.strip()]
    has_noncomment_cont = any(not ln.lstrip().startswith("#") for ln in nonblank_cont)

    if not value or value.startswith("#"):
        return False

    block_match = _BLOCK_SCALAR_RE.fullmatch(value)
    if block_match is not None:
        declared_raw = block_match.group("indent_a") or block_match.group("indent_b")
        declared_indent = int(declared_raw) if declared_raw else None
        return _validate_block_scalar_body(cont_lines, declared_indent)

    if value.startswith('"'):
        dq = _DOUBLE_QUOTED_RE.fullmatch(value)
        if dq is None or has_noncomment_cont:
            return False
        try:
            decoded = json.loads(dq.group(1))
        except ValueError:
            return False
        return isinstance(decoded, str) and bool(decoded.strip())

    if value.startswith("'"):
        sq = _SINGLE_QUOTED_RE.fullmatch(value)
        if sq is None or has_noncomment_cont:
            return False
        decoded = sq.group(1).replace("''", "'")
        if any(ord(ch) < 0x20 and ch != "\t" for ch in decoded):
            return False
        return bool(decoded.strip())

    if has_noncomment_cont:
        return False
    return _is_plain_yaml_string(value)


def _validate_skill_marker(data: bytes, label: str) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _error(f"skill marker {label} is not valid UTF-8: {exc}") from exc
    header = _HEADER_RE.match(text)
    if header is None:
        raise _error(f"skill marker {label} is missing bounded frontmatter")
    skill_name = _extract_header_name(header[1], label)
    if not _has_nonempty_description(header[1]):
        raise _error(f"skill marker {label} must declare a nonempty description")
    return skill_name


def _is_excluded(relative: str, excludes: Sequence[str]) -> bool:
    relative_parts = _path_parts(relative)
    for exclusion in excludes:
        exclusion_parts = _path_parts(exclusion)
        if not exclusion_parts or _is_prefix(exclusion_parts, relative_parts):
            return True
    return False


def _select_files(
    source_id: str,
    source_root: Path,
    includes: Sequence[str],
    excludes: Sequence[str],
) -> dict[str, PublishedFile]:
    label = f"source {source_id!r}"

    # Includes are declarations and must exist even if an exclusion later wins.
    include_paths: list[tuple[str, Path]] = []
    for include in includes:
        path = (
            source_root
            if include == "."
            else _exact_existing_path(source_root, include, f"{label} include")
        )
        if not os.path.lexists(path):
            raise _error(f"{label} include does not exist: {include}")
        include_paths.append((include, path))

    files: dict[str, PublishedFile] = {}

    def visit(relative: str, path: Path) -> None:
        if _is_excluded(relative, excludes):
            return
        _validate_literal_path(relative, f"selected path in {label}", allow_dot=True)
        try:
            entry_stat = os.lstat(path)
        except OSError as exc:
            raise _error(f"cannot inspect selected path {path}: {exc}") from exc
        _reject_reparse(path, entry_stat, f"selected path in {label}")
        if stat.S_ISREG(entry_stat.st_mode):
            if relative == ".":
                raise _error(f"{label} root must be a directory")
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise _error(f"cannot read selected file {path}: {exc}") from exc
            selected = PublishedFile(data, bool(entry_stat.st_mode & 0o111))
            previous = files.get(relative)
            if previous is not None and previous != selected:
                raise _error(f"selected file changed during collection: {relative}")
            files[relative] = selected
            return
        if not stat.S_ISDIR(entry_stat.st_mode):
            raise _error(f"selected path is not a regular file or directory: {path}")
        try:
            with os.scandir(path) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            raise _error(f"cannot traverse selected directory {path}: {exc}") from exc
        for entry in entries:
            child_relative = entry.name if relative == "." else f"{relative}/{entry.name}"
            if _is_excluded(child_relative, excludes):
                continue
            visit(child_relative, Path(entry.path))

    for include, path in include_paths:
        visit(include, path)

    _check_selected_path_collisions(files, label)
    return files


def _validate_selected_metadata_paths(files: Mapping[str, PublishedFile], source_id: str) -> None:
    for name in sorted(files):
        parts = name.split("/")
        first = parts[0].casefold()
        if first in {".git", "commands"}:
            raise _error(f"source {source_id!r} selects unsupported root content {name!r}")
        folded = name.casefold()
        if folded == _MARKETPLACE_PATH.casefold():
            raise _error("a selected source may not provide .claude-plugin/marketplace.json")
        if len(parts) == 1 and folded in {".mcp.json", ".lsp.json"}:
            raise _error(f"a selected source may not provide {name}")
        if parts[-1].casefold() in _PACKAGE_LOCKFILES:
            raise _error(f"a selected source may not provide installer lockfile {name}")
        if parts[-1].casefold() == "skill.md" and parts[-1] != "SKILL.md":
            raise _error(f"skill marker must be named exactly SKILL.md: {name}")
        if parts[-1].casefold() == "package.json" and parts[-1] != "package.json":
            raise _error(f"package metadata must be named exactly package.json: {name}")


def _validate_package_files(files: Mapping[str, PublishedFile], source_id: str) -> None:
    for name, selected in sorted(files.items()):
        if name.split("/")[-1] != "package.json":
            continue
        package = _parse_json_bytes(selected.data, f"package.json {name!r} in {source_id!r}")
        if not isinstance(package, dict):
            raise _error(f"package.json {name!r} in {source_id!r} must contain an object")
        for field in ("dependencies", "devDependencies", "optionalDependencies", "scripts"):
            if package.get(field):
                raise _error(
                    f"package.json {name!r} in {source_id!r} has nonempty {field}"
                )


def _discover_skills(
    files: Mapping[str, PublishedFile],
    source_id: str,
    *,
    declared_roots: Sequence[str] | None = None,
) -> dict[str, str]:
    declared_markers = (
        None
        if declared_roots is None
        else {
            "SKILL.md" if root == "." else f"{root}/SKILL.md" for root in declared_roots
        }
    )
    markers = [
        name
        for name in sorted(files)
        if name.split("/")[-1] == "SKILL.md"
        and (declared_markers is None or name in declared_markers)
    ]
    skills: dict[str, str] = {}
    roots: list[str] = []
    for marker in markers:
        relative_directory = marker.rsplit("/", 1)[0] if "/" in marker else "."
        skill_name = _validate_skill_marker(files[marker].data, repr(marker))
        if relative_directory != ".":
            basename = relative_directory.rsplit("/", 1)[-1]
            if skill_name != basename:
                raise _error(
                    f"skill {skill_name!r} does not match directory basename {basename!r}"
                )
        folded = skill_name.casefold()
        duplicate = next((name for name in skills if name.casefold() == folded), None)
        if duplicate is not None:
            raise _error(f"duplicate skill name {skill_name!r} in source {source_id!r}")
        skills[skill_name] = relative_directory
        roots.append(relative_directory)

    if not skills:
        raise _error(f"source {source_id!r} selection contains no skills")

    root_parts = [(root, _path_parts(root)) for root in roots]
    for index, (left_name, left) in enumerate(root_parts):
        for right_name, right in root_parts[index + 1 :]:
            if _is_prefix(left, right) or _is_prefix(right, left):
                raise _error(
                    f"source {source_id!r} contains nested skill roots "
                    f"{left_name!r} and {right_name!r}"
                )
    return dict(sorted(skills.items()))


def _normalize_plugin_path(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise _error(f"{label} must be a path string")
    normalized = value[2:] if value.startswith("./") else value
    if value == "./":
        normalized = "."
    elif normalized.endswith("/"):
        normalized = normalized[:-1]
    return _validate_literal_path(normalized, label, allow_dot=True)


def _path_values(value: Any, label: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        raise _error(f"{label} must be a path string or a list of path strings")
    if any(not isinstance(item, str) for item in value):
        raise _error(f"{label} must contain only path strings")
    return value


def _optional_input(root: Path, relative: str) -> Path | None:
    """Find conventional metadata without accepting aliases or following links."""

    if not _strict_output_chain(root, relative, "upstream declaration"):
        return None
    path = root.joinpath(*_path_parts(relative))
    _reject_reparse(path, os.lstat(path), "upstream declaration")
    return path


def _declared_skill_roots(root: Path, manifest: Mapping[str, Any]) -> list[str]:
    if "skills" in manifest:
        locations = _path_values(manifest["skills"], "manifest skills")
        if not locations:
            raise _error("manifest skills must not be empty")
    elif _optional_input(root, "skills") is not None:
        locations = ["skills"]
    elif _optional_input(root, "SKILL.md") is not None:
        locations = ["."]
    else:
        raise _error(f"upstream has no declared or conventional skill locations: {root}")

    roots: list[str] = []
    for value in locations:
        relative = _normalize_plugin_path(value, "declared skill location")
        path = _exact_existing_path(root, relative, "declared skill location")
        _reject_reparse(path, os.lstat(path), "declared skill location")
        if not path.is_dir():
            raise _error(f"declared skill location must be a directory: {relative!r}")
        if _optional_input(path, "SKILL.md") is not None:
            roots.append(relative)
            continue
        found = []
        with os.scandir(path) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                child = Path(entry.path)
                entry_stat = entry.stat(follow_symlinks=False)
                _reject_reparse(child, entry_stat, "declared skill collection")
                if stat.S_ISDIR(entry_stat.st_mode) and _optional_input(child, "SKILL.md") is not None:
                    found.append(entry.name if relative == "." else f"{relative}/{entry.name}")
        if not found:
            raise _error(f"declared skill location contains no immediate skills: {relative!r}")
        roots.extend(found)
    return list(dict.fromkeys(roots))


def _default_plugin_files(
    source_id: str, root: Path, excludes: Sequence[str]
) -> tuple[dict[str, PublishedFile], list[str]]:
    manifest_path = _optional_input(root, _MANIFEST_PATH)
    manifest = (
        {}
        if manifest_path is None
        else _parse_json_bytes(
            _read_regular_bytes(manifest_path, "upstream plugin manifest"),
            "upstream plugin manifest",
        )
    )
    if not isinstance(manifest, dict):
        raise _error("upstream plugin manifest must contain an object")
    skill_roots = _declared_skill_roots(root, manifest)
    return _select_files(source_id, root, list(dict.fromkeys(skill_roots)), excludes), skill_roots


def _default_source_files(
    source_id: str, root: Path, excludes: Sequence[str]
) -> tuple[dict[str, PublishedFile], list[str]]:
    if _optional_input(root, _MANIFEST_PATH) is not None:
        return _default_plugin_files(source_id, root, excludes)
    marketplace_path = _optional_input(root, _MARKETPLACE_PATH)
    if marketplace_path is None:
        return _default_plugin_files(source_id, root, excludes)
    marketplace = _parse_json_bytes(
        _read_regular_bytes(marketplace_path, "upstream marketplace"),
        "upstream marketplace",
    )
    if not isinstance(marketplace, dict) or not isinstance(marketplace.get("plugins"), list):
        raise _error("upstream marketplace must contain a plugins list")

    files: dict[str, PublishedFile] = {}
    skill_roots: list[str] = []
    names: set[str] = set()
    plugin_roots: list[tuple[str, ...]] = []
    for entry in marketplace["plugins"]:
        if not isinstance(entry, dict):
            raise _error("upstream marketplace plugin must be an object")
        unsupported = set(entry) - {
            "name",
            "source",
            "description",
            "version",
            "author",
            "homepage",
            "repository",
            "license",
            "keywords",
            "category",
            "tags",
            "strict",
        }
        if unsupported or entry.get("strict", True) is not True:
            raise _error("upstream marketplace plugin requires unsupported component overrides")
        name = _validate_name(entry.get("name"), "upstream marketplace plugin name")
        if name in names:
            raise _error(f"duplicate upstream marketplace plugin name: {name!r}")
        names.add(name)
        prefix = _normalize_plugin_path(entry.get("source"), "marketplace plugin source")
        if prefix == ".":
            raise _error("marketplace plugin source '.' requires a root plugin manifest")
        parts = tuple(part.casefold() for part in _path_parts(prefix))
        if any(_is_prefix(parts, other) or _is_prefix(other, parts) for other in plugin_roots):
            raise _error(f"overlapping marketplace plugin sources: {prefix!r}")
        plugin_roots.append(parts)
        plugin_root = _exact_existing_path(root, prefix, "marketplace plugin source")
        _assert_safe_existing_ancestors(plugin_root, "marketplace plugin source", require_leaf=True)
        local_excludes = [
            "."
            if _is_prefix(_path_parts(exclude), _path_parts(prefix))
            else "/".join(_path_parts(exclude)[len(_path_parts(prefix)) :])
            for exclude in excludes
            if _is_prefix(_path_parts(exclude), _path_parts(prefix))
            or _is_prefix(_path_parts(prefix), _path_parts(exclude))
        ]
        if "." in local_excludes:
            continue
        selected, declared_roots = _default_plugin_files(name, plugin_root, local_excludes)
        _validate_selected_metadata_paths(selected, name)
        if not any(
            ("SKILL.md" if relative == "." else f"{relative}/SKILL.md") in selected
            for relative in declared_roots
        ):
            continue
        plugin_skills = _discover_skills(selected, name, declared_roots=declared_roots)
        skill_roots.extend(
            prefix if relative == "." else f"{prefix}/{relative}"
            for relative in plugin_skills.values()
        )
        _validate_package_files(selected, name)
        for path, data in selected.items():
            target = f"{prefix}/{path}"
            if target in files and files[target] != data:
                raise _error(f"overlapping marketplace plugin content: {target!r}")
            files[target] = data
    return files, skill_roots


def _validate_archive_requires(
    value: Any, source_id: str
) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping):
        raise _error(f"archive source {source_id!r} requires must be a mapping")
    rules: dict[str, tuple[str, ...]] = {}
    for skill, deps in value.items():
        skill_name = _validate_name(skill, f"archive {source_id!r} requires skill")
        if not isinstance(deps, list):
            raise _error(
                f"archive {source_id!r} requires[{skill_name!r}] must be a list of skill names"
            )
        validated_deps = tuple(
            dict.fromkeys(
                _validate_name(dep, f"archive {source_id!r} dependency for {skill_name!r}")
                for dep in deps
            )
        )
        rules[skill_name] = validated_deps
    return rules


def _check_dependencies(
    source_id: str,
    skills: Mapping[str, str],
    rules: Mapping[str, Sequence[str]],
) -> None:
    selected = set(skills)
    for skill, dependencies in sorted(rules.items()):
        if skill not in selected:
            continue
        missing = [dep for dep in dependencies if dep not in selected]
        if missing:
            raise _error(
                f"skill {skill!r} in source {source_id!r} requires selected skills {', '.join(missing)}"
            )


def _retain_root_licenses(
    source_root: Path,
    excludes: Sequence[str],
    normalized_files: dict[str, PublishedFile],
) -> None:
    wanted = set(_ROOT_LICENSES)
    try:
        with os.scandir(source_root) as entries:
            exact_matches = sorted(
                (entry for entry in entries if entry.name in wanted),
                key=lambda item: item.name,
            )
    except OSError as exc:
        raise _error(f"cannot inspect archive root {source_root}: {exc}") from exc

    for entry in exact_matches:
        license_name = entry.name
        if _is_excluded(license_name, excludes):
            continue
        license_path = Path(entry.path)
        st = entry.stat(follow_symlinks=False)
        _reject_reparse(license_path, st, "upstream root license")
        if not stat.S_ISREG(st.st_mode):
            continue
        data = _read_regular_bytes(license_path, f"upstream root license {license_name!r}")
        normalized_files[license_name] = PublishedFile(data, bool(st.st_mode & 0o111))


def _build_archive_candidate(
    home: Path,
    source_id: str,
    declaration: Any,
    output_roots: Sequence[str],
) -> Candidate:
    _validate_name(source_id, "archive source ID")
    if not isinstance(declaration, Mapping):
        raise _error(f"archive source {source_id!r} declaration must be a mapping")
    unknown = set(declaration) - {"directory", "include", "exclude", "targets", "requires"}
    if unknown:
        raise _error(
            f"archive source {source_id!r} has unsupported fields: {sorted(unknown)!r}"
        )
    if "directory" not in declaration:
        raise _error(f"archive source {source_id!r} requires directory")

    targets = _validate_targets(declaration.get("targets"), f"archive source {source_id!r}")
    if "requires" in declaration:
        requires_rules = _validate_archive_requires(declaration["requires"], source_id)
    elif source_id == "mattpocock-skills":
        requires_rules = _MATT_DEPENDENCIES
    else:
        requires_rules = {}

    directory = _validate_literal_path(
        declaration["directory"], f"archive source {source_id!r} directory", allow_dot=True
    )
    directory_folded = tuple(part.casefold() for part in _path_parts(directory))
    for output_root in output_roots:
        output_folded = tuple(part.casefold() for part in _path_parts(output_root))
        if _is_prefix(directory_folded, output_folded) or _is_prefix(
            output_folded, directory_folded
        ):
            raise _error(
                f"archive source {source_id!r} directory overlaps output root {output_root!r}"
            )

    includes_value = declaration.get("include")
    excludes_value = declaration.get("exclude", [])
    if "include" in declaration and (not isinstance(includes_value, list) or not includes_value):
        raise _error(f"archive source {source_id!r} include must be a nonempty list")
    if not isinstance(excludes_value, list):
        raise _error(f"archive source {source_id!r} exclude must be a list")
    includes = [
        _validate_literal_path(value, f"archive source {source_id!r} include", allow_dot=True)
        for value in includes_value or []
    ]
    excludes = [
        _validate_literal_path(value, f"archive source {source_id!r} exclude", allow_dot=True)
        for value in excludes_value
    ]

    source_root = (
        home
        if directory == "."
        else _exact_existing_path(home, directory, f"archive source {source_id!r} directory")
    )
    _assert_safe_existing_ancestors(
        source_root, f"archive source {source_id!r} directory", require_leaf=True
    )
    source_stat = os.lstat(source_root)
    _reject_reparse(source_root, source_stat, f"archive source {source_id!r} directory")
    if not stat.S_ISDIR(source_stat.st_mode):
        raise _error(f"archive source {source_id!r} directory is not a directory")

    declared_roots = None
    if includes_value is None:
        files, declared_roots = _default_source_files(source_id, source_root, excludes)
    else:
        files = _select_files(source_id, source_root, includes, excludes)
    _validate_selected_metadata_paths(files, source_id)
    skills = _discover_skills(files, source_id, declared_roots=declared_roots)
    if includes_value is not None:
        files = _select_files(source_id, source_root, [*includes, *skills.values()], excludes)
        _validate_selected_metadata_paths(files, source_id)
        skills = _discover_skills(files, source_id)
    _validate_package_files(files, source_id)
    _check_dependencies(source_id, skills, requires_rules)

    # Normalize every skill tree to skills/<skill_name>/... so resolved symlink
    # basenames always match the declared skill name and never collide with
    # root license files retained at the source's backing store root.
    normalized_files: dict[str, PublishedFile] = {}
    skill_rel_paths: dict[str, str] = {}
    root_license_folded = {name.casefold() for name in _ROOT_LICENSES}
    for skill_name, skill_root in sorted(skills.items()):
        dest_root = f"skills/{skill_name}"
        skill_rel_paths[skill_name] = dest_root
        if skill_root == ".":
            for rel, selected in sorted(files.items()):
                if "/" not in rel and rel.casefold() in root_license_folded:
                    continue
                if rel.split("/", 1)[0].casefold() == ".claude-plugin":
                    continue
                normalized_files[f"{dest_root}/{rel}"] = selected
        else:
            prefix = f"{skill_root}/"
            for rel, selected in sorted(files.items()):
                if rel.startswith(prefix):
                    normalized_files[f"{dest_root}/{rel[len(prefix):]}"] = selected

    _retain_root_licenses(source_root, excludes, normalized_files)
    _check_selected_path_collisions(normalized_files, f"normalized source {source_id!r}")
    digest = tree_digest(normalized_files)
    links = {target: dict(sorted(skill_rel_paths.items())) for target in targets}
    return Candidate(
        files=dict(sorted(normalized_files.items())),
        links=links,
        digest=digest,
    )


def _load_catalog(
    catalog: Mapping[str, Any] | os.PathLike[str] | str,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    if isinstance(catalog, (str, os.PathLike)):
        raw = _read_regular_bytes(_absolute_path(catalog), "skill catalog")
        try:
            parsed = tomllib.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise _error(f"skill catalog is not valid TOML: {exc}") from exc
        if not isinstance(parsed, Mapping) or "agent_skills" not in parsed:
            raise _error("skill catalog is missing [agent_skills] table")
        extra_top = set(parsed) - {"agent_skills"}
        if extra_top:
            raise _error(
                f"skill catalog has unsupported top-level sections: {sorted(extra_top)!r}"
            )
        section = parsed["agent_skills"]
    elif isinstance(catalog, Mapping):
        if "agent_skills" in catalog and len(catalog) == 1:
            section = catalog["agent_skills"]
        else:
            section = catalog
    else:
        raise _error("skill catalog must be a mapping or path")

    if not isinstance(section, Mapping):
        raise _error("skill catalog [agent_skills] must be a mapping")
    unknown = set(section) - {"archives", "binaries"}
    if unknown:
        raise _error(f"skill catalog has unsupported sections: {sorted(unknown)!r}")
    archives = section.get("archives", {})
    binaries = section.get("binaries", {})
    if not isinstance(archives, Mapping):
        raise _error("skill catalog archives must be a mapping")
    if not isinstance(binaries, Mapping):
        raise _error("skill catalog binaries must be a mapping")
    return archives, binaries


def _path_is_within(path: Path, anchor: Path) -> bool:
    norm_path = _link_compare_value(str(path))
    norm_anchor = _link_compare_value(str(anchor))
    sep = "\\" if os.name == "nt" else "/"
    trimmed_path = norm_path.rstrip(sep) or norm_path
    trimmed_anchor = norm_anchor.rstrip(sep) or norm_anchor
    if trimmed_path == trimmed_anchor:
        return True
    prefix = trimmed_anchor if trimmed_anchor.endswith(sep) else trimmed_anchor + sep
    return trimmed_path.startswith(prefix)


def _create_outside_home_scratch(
    home: Path, env: Mapping[str, str], prefix: str
) -> tempfile.TemporaryDirectory[str]:
    home_abs = _absolute_path(home)
    home_resolved = Path(os.path.realpath(home_abs, strict=True))

    def env_val(key: str) -> str:
        if key in env:
            return env[key]
        return os.environ.get(key, "")

    raw_candidates: list[str] = [env_val("TMPDIR"), env_val("TEMP"), env_val("TMP")]
    if os.name == "nt":
        for sys_var in ("SystemRoot", "WINDIR"):
            sys_root = env_val(sys_var)
            if sys_root:
                raw_candidates.append(str(_absolute_path(sys_root) / "Temp"))
        for fallback_var in ("PUBLIC", "ProgramData"):
            val = env_val(fallback_var)
            if val:
                raw_candidates.append(val)
    else:
        raw_candidates.extend(("/tmp", "/var/tmp", "/usr/tmp"))

    seen: set[str] = set()
    for raw in raw_candidates:
        if not raw or not _is_absolute_path(raw):
            continue
        cand_abs = _absolute_path(raw)
        key = _link_compare_value(str(cand_abs))
        if key in seen:
            continue
        seen.add(key)
        # Never probe or touch any candidate inside the destination home.
        if _path_is_within(cand_abs, home_abs):
            continue
        try:
            cand_resolved = Path(os.path.realpath(cand_abs, strict=True))
        except OSError:
            continue
        if not cand_resolved.is_dir():
            continue
        if _path_is_within(cand_resolved, home_resolved):
            continue
        try:
            return tempfile.TemporaryDirectory(prefix=prefix, dir=cand_abs)
        except OSError:
            continue
    raise _error(
        f"cannot find a writable scratch directory outside destination home {home_abs}"
    )


def _resolve_binary_executable(
    source_id: str,
    executable: Any,
    *,
    required: bool,
    context: _BinaryContext,
) -> Path | None:
    label = f"binary source {source_id!r} executable"
    if not isinstance(executable, str) or not executable:
        raise _error(f"{label} must be a nonempty string")
    if "\\" in executable:
        raise _error(f"{label} must use forward slashes")

    if executable.startswith("{"):
        match = _ENV_PREFIX_RE.fullmatch(executable)
        if match is None:
            raise _error(
                f"{label} must use '{{LOCALAPPDATA}}/...' or '{{APPDATA}}/...' syntax"
            )
        var_name, relative = match.group(1), match.group(2)
        if var_name not in _ALLOWED_EXE_ENV_VARS:
            raise _error(
                f"{label} uses disallowed environment variable {{{var_name}}}; "
                f"allowed: {', '.join(sorted(_ALLOWED_EXE_ENV_VARS))}"
            )
        if "{" in relative or "}" in relative:
            raise _error(f"{label} may not contain nested variable placeholders")
        _validate_literal_path(relative, label, allow_dot=False)
        base_value = context.env.get(var_name, "")
        if not base_value:
            if required:
                raise _error(
                    f"required binary {source_id!r} needs environment variable {var_name} to be set"
                )
            return None
        if not _is_absolute_path(base_value):
            raise _error(
                f"environment variable {var_name} must be an absolute path for binary {source_id!r}"
            )
        anchor = _absolute_path(base_value)
    else:
        if "{" in executable or "}" in executable:
            raise _error(f"{label} may not contain variable placeholders outside the prefix")
        _validate_literal_path(executable, label, allow_dot=False)
        anchor = context.user_home
        relative = executable

    exe_path = anchor.joinpath(*relative.split("/"))
    try:
        resolved_anchor = Path(os.path.realpath(anchor, strict=True))
    except FileNotFoundError:
        if required:
            raise _error(
                f"required binary {source_id!r} is missing at {exe_path}; "
                "provision it first (for example, run 'winget configure -f configuration.dsc.yaml')"
            ) from None
        return None
    except OSError as exc:
        raise _error(f"cannot inspect anchor for {label} {anchor}: {exc}") from exc
    if not resolved_anchor.is_dir():
        raise _error(f"anchor for {label} is not a directory: {anchor}")

    # Allow in-anchor junctions/symlinks (such as Scoop's 'current' version
    # junction) while rejecting any parent or leaf that resolves outside anchor.
    current = anchor
    for part in relative.split("/"):
        current = current / part
        try:
            os.lstat(current)
        except FileNotFoundError:
            if required:
                raise _error(
                    f"required binary {source_id!r} is missing at {exe_path}; "
                    "provision it first (for example, run 'winget configure -f configuration.dsc.yaml')"
                ) from None
            return None
        except OSError as exc:
            raise _error(f"cannot inspect {label} {current}: {exc}") from exc
        try:
            resolved_current = Path(os.path.realpath(current, strict=True))
        except FileNotFoundError as exc:
            raise _error(
                f"{label} traverses a broken symlink or junction: {current}"
            ) from exc
        except OSError as exc:
            raise _error(f"cannot resolve {label} {current}: {exc}") from exc
        if not _path_is_within(resolved_current, resolved_anchor):
            raise _error(
                f"{label} escapes its anchor {anchor}: {current} resolves to {resolved_current}"
            )

    try:
        st = os.stat(exe_path)
    except OSError as exc:
        raise _error(f"cannot inspect {label} {exe_path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise _error(f"{label} is not a regular file: {exe_path}")
    return exe_path


def _wrap_manual_skill(
    source_id: str,
    raw_bytes: bytes,
    *,
    description: str,
    expect_prefix: str | None,
    preamble: str | None,
) -> bytes:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _error(f"binary {source_id!r} emitted invalid UTF-8: {exc}") from exc
    if text.startswith("\ufeff"):
        raise _error(f"binary {source_id!r} emitted a UTF-8 BOM; review its format before wrapping")
    if _HEADER_RE.match(text) is not None or text.startswith(("---\n", "---\r\n")):
        raise _error(
            f"binary {source_id!r} already emits YAML frontmatter; review its format instead of wrapping"
        )
    lines = text.splitlines()
    if not lines:
        raise _error(f"binary {source_id!r} emitted an empty manual")
    if expect_prefix is not None and lines[0] != expect_prefix:
        raise _error(
            f"binary {source_id!r} emitted an unexpected manual header: "
            f"expected {expect_prefix!r}, got {lines[0]!r}"
        )
    if not any(line.strip() for line in lines[1:]):
        raise _error(
            f"binary {source_id!r} emitted an empty or incomplete manual past line one"
        )
    header = (
        f"---\n"
        f"name: {source_id}\n"
        f"description: {json.dumps(description, ensure_ascii=False)}\n"
        f"---\n\n"
    )
    if preamble is not None:
        header += preamble.strip("\r\n") + "\n\n"
    wrapped = header.encode("utf-8") + raw_bytes
    declared = _validate_skill_marker(wrapped, f"wrapped binary {source_id!r}")
    if declared != source_id:
        raise _error(f"wrapped binary {source_id!r} frontmatter name mismatch: {declared!r}")
    return wrapped


def _build_moshi_binary_candidate(
    source_id: str,
    exe_path: Path,
    targets: tuple[str, ...],
    context: _BinaryContext,
) -> Candidate:
    with _create_outside_home_scratch(
        context.home, context.env, "chezmoi-moshi-skill-"
    ) as tmp_dir:
        stage = _absolute_path(tmp_dir)
        context.runner.run_moshi_install(exe_path, stage, targets)

        expected_files = {
            f"{TARGET_ROOTS[target]}/{source_id}/SKILL.md": target for target in targets
        }
        expected_skill_dirs = {
            f"{TARGET_ROOTS[target]}/{source_id}" for target in targets
        }
        expected_skill_roots = {TARGET_ROOTS[target] for target in targets}

        found_expected: dict[str, bytes] = {}
        found_skill_dirs: set[str] = set()
        unexpected: set[str] = set()

        def inspect_dir(directory: Path, prefix: str, *, in_skill_root: bool) -> None:
            try:
                with os.scandir(directory) as iterator:
                    entries = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise _error(f"cannot scan moshi stage directory {directory}: {exc}") from exc
            if in_skill_root and not entries and prefix not in expected_skill_roots:
                unexpected.add(prefix)
            for entry in entries:
                relative = f"{prefix}/{entry.name}"
                entry_path = Path(entry.path)
                try:
                    entry_stat = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise _error(
                        f"cannot inspect moshi stage entry {entry_path}: {exc}"
                    ) from exc
                _reject_reparse(entry_path, entry_stat, f"moshi stage {relative}")
                if stat.S_ISDIR(entry_stat.st_mode):
                    if in_skill_root:
                        found_skill_dirs.add(relative)
                        inspect_dir(entry_path, relative, in_skill_root=True)
                    elif relative in _MOSHI_SKILL_ROOTS:
                        inspect_dir(entry_path, relative, in_skill_root=True)
                    elif entry.name.casefold() == "skills":
                        unexpected.add(relative)
                        inspect_dir(entry_path, relative, in_skill_root=False)
                    else:
                        inspect_dir(entry_path, relative, in_skill_root=False)
                elif stat.S_ISREG(entry_stat.st_mode):
                    if relative in expected_files:
                        try:
                            found_expected[relative] = entry_path.read_bytes()
                        except OSError as exc:
                            raise _error(
                                f"cannot read moshi skill {entry_path}: {exc}"
                            ) from exc
                    elif in_skill_root or entry.name.casefold() == "skill.md":
                        unexpected.add(relative)
                else:
                    raise _error(f"moshi stage contains a nonregular file: {entry_path}")

        for agent_root in _MOSHI_AGENT_ROOTS:
            if not _strict_output_chain(stage, agent_root, f"moshi stage {agent_root}"):
                continue
            root_path = stage.joinpath(*agent_root.split("/"))
            root_stat = os.lstat(root_path)
            _reject_reparse(root_path, root_stat, f"moshi stage {agent_root}")
            if not stat.S_ISDIR(root_stat.st_mode):
                raise _error(f"moshi stage {agent_root} is not a directory: {root_path}")
            inspect_dir(root_path, agent_root, in_skill_root=False)

        if (
            set(found_expected) != set(expected_files)
            or found_skill_dirs != expected_skill_dirs
            or unexpected
        ):
            missing = sorted(set(expected_files) - set(found_expected))
            extra = sorted(unexpected | (found_skill_dirs - expected_skill_dirs))
            raise _error(
                f"Moshi skill inventory drift for {source_id!r}: "
                f"missing={missing!r}, unexpected={extra!r}"
            )

        files: dict[str, PublishedFile] = {}
        links: dict[str, dict[str, str]] = {}
        for rel_path, target in sorted(expected_files.items()):
            data = found_expected[rel_path]
            declared = _validate_skill_marker(
                data, f"Moshi {target} skill {rel_path!r}"
            )
            if declared != source_id:
                raise _error(
                    f"Moshi {target} skill {rel_path!r} frontmatter name is {declared!r}; "
                    f"expected {source_id!r}"
                )
            dest_root = f"targets/{target}/{source_id}"
            files[f"{dest_root}/SKILL.md"] = PublishedFile(data, False)
            links[target] = {source_id: dest_root}
        return Candidate(
            files=dict(sorted(files.items())),
            links=dict(sorted(links.items())),
            digest=tree_digest(files),
        )


def _build_stdout_binary_candidate(
    source_id: str,
    declaration: Mapping[str, Any],
    targets: tuple[str, ...],
    required: bool,
    context: _BinaryContext,
) -> Candidate | None:
    args_value = declaration.get("args", ["--skill"])
    if not isinstance(args_value, list) or any(not isinstance(item, str) for item in args_value):
        raise _error(f"binary source {source_id!r} args must be a list of strings")
    args = tuple(args_value)

    description = declaration.get("description")
    if description is not None and (not isinstance(description, str) or not description.strip()):
        raise _error(f"binary source {source_id!r} description must be a nonblank string")
    expect_prefix = declaration.get("expect_prefix")
    if expect_prefix is not None:
        if description is None:
            raise _error(
                f"binary source {source_id!r} expect_prefix requires description (manual-wrapper mode)"
            )
        if not isinstance(expect_prefix, str) or not expect_prefix:
            raise _error(f"binary source {source_id!r} expect_prefix must be a nonempty string")
    preamble = declaration.get("preamble")
    if preamble is not None:
        if description is None:
            raise _error(
                f"binary source {source_id!r} preamble requires description (manual-wrapper mode)"
            )
        if not isinstance(preamble, str) or not preamble.strip():
            raise _error(f"binary source {source_id!r} preamble must be a nonblank string")

    exe_path = _resolve_binary_executable(
        source_id, declaration["executable"], required=required, context=context
    )
    if exe_path is None:
        return None

    raw_bytes = context.runner.run_stdout(exe_path, args)
    if not isinstance(raw_bytes, bytes):
        raise _error(f"binary runner for {source_id!r} did not return bytes")

    if description is None:
        declared = _validate_skill_marker(raw_bytes, f"binary {source_id!r} stdout")
        if declared != source_id:
            raise _error(
                f"binary {source_id!r} emitted frontmatter name {declared!r}; expected {source_id!r}"
            )
        skill_data = raw_bytes
    else:
        skill_data = _wrap_manual_skill(
            source_id,
            raw_bytes,
            description=description,
            expect_prefix=expect_prefix,
            preamble=preamble,
        )

    dest_root = f"skills/{source_id}"
    files = {f"{dest_root}/SKILL.md": PublishedFile(skill_data, False)}
    links = {target: {source_id: dest_root} for target in targets}
    return Candidate(files=files, links=links, digest=tree_digest(files))


def _build_moshi_binary_source(
    source_id: str,
    declaration: Mapping[str, Any],
    targets: tuple[str, ...],
    required: bool,
    context: _BinaryContext,
) -> Candidate | None:
    exe_path = _resolve_binary_executable(
        source_id, declaration["executable"], required=required, context=context
    )
    if exe_path is None:
        return None
    return _build_moshi_binary_candidate(source_id, exe_path, targets, context)


_BINARY_MODES: Mapping[str, tuple[frozenset[str], frozenset[str] | None, Any]] = {
    "stdout": (_BINARY_STDOUT_FIELDS, None, _build_stdout_binary_candidate),
    "moshi-install": (
        _BINARY_COMMON_FIELDS,
        MOSHI_ALLOWED_TARGETS,
        _build_moshi_binary_source,
    ),
}


def _build_binary_candidate(
    source_id: str,
    declaration: Any,
    context: _BinaryContext,
) -> Candidate | None:
    _validate_name(source_id, "binary source ID")
    if not isinstance(declaration, Mapping):
        raise _error(f"binary source {source_id!r} declaration must be a mapping")

    mode = declaration.get("mode", "stdout")
    mode_spec = _BINARY_MODES.get(mode) if isinstance(mode, str) else None
    if mode_spec is None:
        raise _error(
            f"binary source {source_id!r} has unsupported mode {mode!r}; allowed: 'stdout', 'moshi-install'"
        )
    allowed_fields, allowed_targets, builder = mode_spec
    unknown = set(declaration) - allowed_fields
    if unknown:
        raise _error(
            f"binary source {source_id!r} ({mode} mode) has unsupported fields: {sorted(unknown)!r}"
        )
    if "executable" not in declaration:
        raise _error(f"binary source {source_id!r} requires executable")

    required = declaration.get("required", True)
    if not isinstance(required, bool):
        raise _error(f"binary source {source_id!r} required must be a boolean")

    targets = _validate_targets(
        declaration.get("targets"),
        f"binary source {source_id!r}",
        allowed=allowed_targets,
    )
    return builder(source_id, declaration, targets, required, context)


def _build_candidates(
    home: Path,
    archives: Mapping[str, Any],
    binaries: Mapping[str, Any],
    reserved_names: Iterable[str],
    context: _BinaryContext,
) -> tuple[dict[str, Candidate], tuple[str, ...]]:
    source_ids: dict[str, tuple[str, str]] = {}
    for kind, table in (("archive", archives), ("binary", binaries)):
        for source_id in table:
            _validate_name(source_id, f"{kind} source ID")
            folded = source_id.casefold()
            if folded in source_ids:
                prev_kind, prev_id = source_ids[folded]
                raise _error(
                    f"source IDs collide case-insensitively: {prev_kind} {prev_id!r} "
                    f"and {kind} {source_id!r}"
                )
            source_ids[folded] = (kind, source_id)

    reserved: dict[str, str] = {}
    for value in reserved_names:
        if not isinstance(value, str):
            raise _error("reserved skill names must be strings")
        reserved[value.casefold()] = value

    # Binary source IDs are their skill names; validate reservation immediately
    # even if an optional binary is currently absent on this host.
    declared_binary_skills: dict[str, str] = {}
    for source_id in sorted(binaries):
        folded = source_id.casefold()
        if folded in reserved:
            raise _error(
                f"binary skill {source_id!r} is reserved by {reserved[folded]!r}"
            )
        declared_binary_skills[folded] = source_id

    output_roots = (STORE_REL, *TARGET_ROOTS.values())
    candidates: dict[str, Candidate] = {}
    skipped: list[str] = []

    for source_id in sorted(archives):
        candidates[source_id] = _build_archive_candidate(
            home, source_id, archives[source_id], output_roots
        )

    for source_id in sorted(binaries):
        candidate = _build_binary_candidate(source_id, binaries[source_id], context)
        if candidate is None:
            skipped.append(source_id)
        else:
            candidates[source_id] = candidate

    discovered: dict[str, tuple[str, str]] = {}
    for source_id, candidate in sorted(candidates.items()):
        for skill_name in candidate.skill_names:
            folded = skill_name.casefold()
            if folded in reserved:
                raise _error(
                    f"selected skill {skill_name!r} is reserved by {reserved[folded]!r}"
                )
            if folded in declared_binary_skills and declared_binary_skills[folded] != source_id:
                raise _error(
                    f"duplicate skill name across sources: {skill_name!r} in "
                    f"{source_id!r} collides with binary {declared_binary_skills[folded]!r}"
                )
            if folded in discovered:
                previous_source, previous_name = discovered[folded]
                raise _error(
                    f"duplicate skill name across sources: {previous_name!r} in "
                    f"{previous_source!r} and {skill_name!r} in {source_id!r}"
                )
            discovered[folded] = (source_id, skill_name)
    return candidates, tuple(sorted(skipped))


def _parse_receipt(data: bytes) -> _Receipt:
    value = _parse_json_bytes(data, "ownership receipt")
    if not isinstance(value, dict) or set(value) != {"schema", "sources"}:
        raise _error("ownership receipt must contain exactly schema and sources")
    if (
        isinstance(value["schema"], bool)
        or not isinstance(value["schema"], int)
        or value["schema"] != 1
    ):
        raise _error("ownership receipt schema must be integer 1")
    if not isinstance(value["sources"], dict):
        raise _error("ownership receipt sources must be an object")

    global_skills: dict[str, tuple[str, str]] = {}
    sources: dict[str, _ReceiptSource] = {}
    for source_id, source_value in value["sources"].items():
        _validate_name(source_id, "receipt source ID")
        if not isinstance(source_value, dict) or set(source_value) != {"digest", "links"}:
            raise _error(
                f"receipt source {source_id!r} must contain exactly digest and links"
            )
        digest = source_value["digest"]
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise _error(f"receipt source {source_id!r} has an invalid digest")
        links_value = source_value["links"]
        if not isinstance(links_value, dict) or not links_value:
            raise _error(f"receipt source {source_id!r} links must be a nonempty object")
        _validate_targets(list(links_value), f"receipt source {source_id!r}")
        links: dict[str, dict[str, str]] = {}
        source_skills: set[str] = set()
        for target_alias, target_skills in links_value.items():
            if not isinstance(target_skills, dict) or not target_skills:
                raise _error(
                    f"receipt source {source_id!r} target {target_alias!r} links must be a nonempty object"
                )
            parsed_target: dict[str, str] = {}
            for skill_name, relative in target_skills.items():
                _validate_name(skill_name, "receipt skill name")
                relative_path = _validate_literal_path(
                    relative,
                    f"receipt path for skill {skill_name!r}",
                    allow_dot=False,
                )
                if relative_path.rsplit("/", 1)[-1] != skill_name:
                    raise _error(
                        f"receipt path {relative_path!r} basename does not match skill {skill_name!r}"
                    )
                parsed_target[skill_name] = relative_path
                source_skills.add(skill_name)
            links[target_alias] = dict(sorted(parsed_target.items()))
        for skill_name in source_skills:
            if skill_name in global_skills:
                prev_source, prev_name = global_skills[skill_name]
                raise _error(
                    f"receipt has duplicate skill {prev_name!r} in {prev_source!r} and {source_id!r}"
                )
            global_skills[skill_name] = (source_id, skill_name)
        sources[source_id] = _ReceiptSource(digest, dict(sorted(links.items())))
    return _Receipt(dict(sorted(sources.items())))


def _receipt_value(candidates: Mapping[str, Candidate]) -> dict[str, Any]:
    return {
        "schema": 1,
        "sources": {
            source_id: {
                "digest": candidate.digest,
                "links": {
                    target: dict(sorted(skill_map.items()))
                    for target, skill_map in sorted(candidate.links.items())
                },
            }
            for source_id, candidate in sorted(candidates.items())
        },
    }


def _scan_tree(path: Path, label: str) -> dict[str, PublishedFile]:
    try:
        root_stat = os.lstat(path)
    except OSError as exc:
        raise _error(f"cannot inspect {label} {path}: {exc}") from exc
    _reject_reparse(path, root_stat, label)
    if not stat.S_ISDIR(root_stat.st_mode):
        raise _error(f"{label} is not a real directory: {path}")
    files: dict[str, PublishedFile] = {}

    def walk(directory: Path, prefix: str) -> None:
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            raise _error(f"cannot scan {label} directory {directory}: {exc}") from exc
        if not entries:
            raise _error(f"{label} contains an unexpected empty directory: {directory}")
        for entry in entries:
            relative = entry.name if not prefix else f"{prefix}/{entry.name}"
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise _error(f"cannot inspect {label} entry {entry.path}: {exc}") from exc
            _reject_reparse(Path(entry.path), entry_stat, label)
            if stat.S_ISDIR(entry_stat.st_mode):
                walk(Path(entry.path), relative)
            elif stat.S_ISREG(entry_stat.st_mode):
                try:
                    data = Path(entry.path).read_bytes()
                except OSError as exc:
                    raise _error(f"cannot read {label} file {entry.path}: {exc}") from exc
                files[relative] = PublishedFile(data, bool(entry_stat.st_mode & 0o111))
            else:
                raise _error(f"{label} contains a nonregular file: {entry.path}")

    walk(path, "")
    _check_selected_path_collisions(files, label)
    return files


def _current_tree_digest(path: Path, label: str) -> str:
    return tree_digest(_scan_tree(path, label))


def _link_compare_value(value: str) -> str:
    if os.name != "nt":
        return value
    normalized = value.replace("/", "\\")
    folded = normalized.casefold()
    if folded.startswith("\\\\?\\unc\\"):
        normalized = "\\\\" + normalized[8:]
    elif folded.startswith("\\??\\unc\\"):
        normalized = "\\\\" + normalized[8:]
    elif folded.startswith("\\\\?\\"):
        normalized = normalized[4:]
    elif folded.startswith("\\??\\"):
        normalized = normalized[4:]
    return ntpath.normcase(normalized)


def _is_absolute_path(value: str) -> bool:
    return ntpath.isabs(value) if os.name == "nt" else os.path.isabs(value)


def _require_expected_link(path: Path, expected_target: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise _error(f"cannot inspect {label} {path}: {exc}") from exc
    if not stat.S_ISLNK(st.st_mode):
        raise _error(f"{label} is not a real directory symlink: {path}")
    if os.name == "nt":
        if getattr(st, "st_reparse_tag", _IO_REPARSE_TAG_SYMLINK) != _IO_REPARSE_TAG_SYMLINK:
            raise _error(f"{label} is a junction or unsupported reparse point: {path}")
        if not st.st_file_attributes & _FILE_ATTRIBUTE_DIRECTORY:
            raise _error(f"{label} is not a real directory symlink: {path}")
    try:
        stored = os.readlink(path)
    except OSError as exc:
        raise _error(f"cannot read {label} target {path}: {exc}") from exc
    if not _is_absolute_path(stored):
        raise _error(f"{label} target must be absolute: {path}")
    if _link_compare_value(stored) != _link_compare_value(str(expected_target)):
        raise _error(
            f"{label} target is not owned: expected {expected_target}, found {stored}"
        )
    if os.path.lexists(expected_target):
        target_stat = os.lstat(expected_target)
        _reject_reparse(expected_target, target_stat, f"{label} target")
        if not stat.S_ISDIR(target_stat.st_mode):
            raise _error(f"{label} does not target a real directory: {expected_target}")


def _link_matches(path: Path, expected_target: Path) -> bool:
    if not os.path.lexists(path):
        return False
    try:
        _require_expected_link(path, expected_target, "managed link")
    except PublicationError:
        return False
    return True


def _derive_links(
    home: Path, sources: Mapping[str, _ReceiptSource | Candidate]
) -> dict[_LinkKey, Path]:
    links: dict[_LinkKey, Path] = {}
    sources_root = home.joinpath(*SOURCES_REL.split("/"))
    for source_id, source in sorted(sources.items()):
        for target_alias, skill_map in sorted(source.links.items()):
            for skill_name, relative in sorted(skill_map.items()):
                links[_LinkKey(target_alias, skill_name)] = (
                    sources_root / source_id
                ).joinpath(*relative.split("/"))
    return links


def _target_root_path(home: Path, target_alias: str) -> Path:
    return home.joinpath(*TARGET_ROOTS[target_alias].split("/"))


def _validate_output_parents(home: Path, target_aliases: Iterable[str]) -> None:
    _assert_safe_existing_ancestors(home, "home", require_leaf=True)
    home_stat = os.lstat(home)
    _reject_reparse(home, home_stat, "home")
    if not stat.S_ISDIR(home_stat.st_mode):
        raise _error(f"home is not a directory: {home}")
    chains: list[tuple[str, str]] = [
        (STORE_REL, "skill store root"),
        (SOURCES_REL, "skill store sources root"),
    ]
    for alias in sorted(set(target_aliases)):
        chains.append((TARGET_ROOTS[alias], f"{alias} skills root"))
    for relative, label in chains:
        if _strict_output_chain(home, relative, label):
            path = home.joinpath(*relative.split("/"))
            st = os.lstat(path)
            _reject_reparse(path, st, label)
            if not stat.S_ISDIR(st.st_mode):
                raise _error(f"{label} is not a directory: {path}")


def _read_receipt(home: Path) -> tuple[_Receipt | None, bytes | None]:
    root = home.joinpath(*STORE_REL.split("/"))
    path = home.joinpath(*RECEIPT_REL.split("/"))
    slot = _strict_slot(root, path.name, "ownership receipt") if os.path.lexists(root) else None
    if slot is None:
        return None, None
    data = _read_regular_bytes(slot, "ownership receipt")
    return _parse_receipt(data), data


def _build_report(
    actions: Sequence[str],
    candidates: Mapping[str, Candidate],
    skipped: Sequence[str],
    removed: Sequence[str],
) -> Report:
    source_skills: dict[str, tuple[str, ...]] = {}
    target_skills: dict[str, set[str]] = {}
    for source_id, candidate in sorted(candidates.items()):
        source_skills[source_id] = candidate.skill_names
        for target_alias, mapping in candidate.links.items():
            target_skills.setdefault(target_alias, set()).update(mapping)
    return Report(
        actions=tuple(actions),
        sources=MappingProxyType(source_skills),
        skipped=tuple(sorted(skipped)),
        removed=tuple(sorted(removed)),
        targets=MappingProxyType(
            {alias: tuple(sorted(names)) for alias, names in sorted(target_skills.items())}
        ),
    )


def _inspect_existing_lock(home: Path) -> None:
    store_root = home.joinpath(*STORE_REL.split("/"))
    if not os.path.lexists(store_root):
        return
    lock_name = Path(LOCK_REL).name
    slot = _strict_slot(store_root, lock_name, "publisher lock")
    if slot is None:
        return
    st = os.lstat(slot)
    _reject_reparse(slot, st, "publisher lock")
    if not stat.S_ISREG(st.st_mode):
        raise _error(f"publisher lock is not a regular file: {slot}")
    try:
        data = slot.read_bytes()
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) in {32, 33}:
            raise _error("another skill publisher holds the writer lock") from exc
        raise _error(f"cannot inspect publisher lock {slot}: {exc}") from exc
    if data != LOCK_MARKER:
        raise _error(f"publisher lock has a foreign or incomplete marker: {slot}")


def _inspect_owned_slots(
    home: Path,
    old_sources: Mapping[str, _ReceiptSource],
    candidates: Mapping[str, Candidate],
    old_links: Mapping[_LinkKey, Path],
    new_links: Mapping[_LinkKey, Path],
    *,
    during_publication: bool,
) -> tuple[dict[str, bool], dict[_LinkKey, bool]]:
    sources_root = home.joinpath(*SOURCES_REL.split("/"))
    all_sources = sorted(set(old_sources) | set(candidates))
    view_present: dict[str, bool] = {}
    for source_id in all_sources:
        slot = _strict_slot(sources_root, source_id, f"publication {source_id!r}")
        present = slot is not None
        view_present[source_id] = present
        old_source = old_sources.get(source_id)
        if old_source is None:
            if present:
                if during_publication:
                    raise _error(
                        f"unowned publication {source_id!r} appeared during publication"
                    )
                raise _error(
                    f"unowned publication destination already exists: {sources_root / source_id}"
                )
            continue
        if present:
            digest = _current_tree_digest(slot, f"owned publication {source_id!r}")
            if digest != old_source.digest:
                if during_publication:
                    raise _error(
                        f"owned publication {source_id!r} changed during publication"
                    )
                raise _error(f"owned publication {source_id!r} does not match its receipt")

    all_link_keys = sorted(set(old_links) | set(new_links))
    link_present: dict[_LinkKey, bool] = {}
    for key in all_link_keys:
        target_root = _target_root_path(home, key.target)
        label = f"{key.target} skill {key.skill!r}"
        slot = _strict_slot(target_root, key.skill, label)
        present = slot is not None
        link_present[key] = present
        old_link = old_links.get(key)
        if present:
            if old_link is None:
                if during_publication:
                    raise _error(f"unowned {label} appeared during publication")
                raise _error(f"unowned {label} entry already exists: {slot}")
            _require_expected_link(slot, old_link, label)
    return view_present, link_present


def _preflight(
    home: Path,
    candidates: dict[str, Candidate],
    skipped: tuple[str, ...],
    receipt_bytes: bytes,
    *,
    inspect_lock: bool,
) -> _Plan:
    _validate_output_parents(home, ())
    store_root = home.joinpath(*STORE_REL.split("/"))
    work_path = home.joinpath(*WORK_REL.split("/"))

    if inspect_lock:
        _inspect_existing_lock(home)

    if os.path.lexists(store_root):
        work_slot = _strict_slot(store_root, work_path.name, "publisher work directory")
        if work_slot is not None:
            raise _error(
                f"publisher work directory already exists; inspect it manually: {work_slot}"
            )

    old_receipt, old_receipt_bytes = _read_receipt(home)
    old_sources = old_receipt.sources if old_receipt is not None else {}

    old_links = _derive_links(home, old_sources)
    new_links = _derive_links(home, candidates)
    active_aliases = {alias for alias, _ in set(old_links) | set(new_links)}
    _validate_output_parents(home, active_aliases)

    all_sources = sorted(set(old_sources) | set(candidates))
    all_link_keys = sorted(set(old_links) | set(new_links))
    view_present, link_present = _inspect_owned_slots(
        home,
        old_sources,
        candidates,
        old_links,
        new_links,
        during_publication=False,
    )

    view_changes: dict[str, str] = {}
    actions: list[str] = []
    for source_id in all_sources:
        old_source = old_sources.get(source_id)
        candidate = candidates.get(source_id)
        if old_source is None and candidate is not None:
            view_changes[source_id] = "publish"
            actions.append(f"publish source {source_id}")
        elif old_source is not None and candidate is None:
            view_changes[source_id] = "remove"
            actions.append(f"remove source {source_id}")
        elif old_source is not None and candidate is not None:
            if old_source.digest != candidate.digest:
                view_changes[source_id] = "update"
                actions.append(f"update source {source_id}")
            elif not view_present[source_id]:
                view_changes[source_id] = "repair"
                actions.append(f"repair source {source_id}")

    link_changes: dict[_LinkKey, str] = {}
    for key in all_link_keys:
        old_link = old_links.get(key)
        new_link = new_links.get(key)
        if old_link is None and new_link is not None:
            link_changes[key] = "create"
            actions.append(f"create {key.target} skill {key.skill}")
        elif old_link is not None and new_link is None:
            link_changes[key] = "remove"
            actions.append(f"remove {key.target} skill {key.skill}")
        elif old_link is not None and new_link is not None:
            if _link_compare_value(str(old_link)) != _link_compare_value(str(new_link)):
                link_changes[key] = "retarget"
                actions.append(f"retarget {key.target} skill {key.skill}")
            elif not link_present[key]:
                link_changes[key] = "repair"
                actions.append(f"repair {key.target} skill {key.skill}")

    receipt_change = old_receipt_bytes != receipt_bytes
    if receipt_change:
        actions.append("write ownership receipt")

    removed = sorted(set(old_sources) - set(candidates))
    report = _build_report(actions, candidates, skipped, removed)
    return _Plan(
        home=home,
        candidates=candidates,
        skipped=skipped,
        old_receipt=old_receipt,
        old_receipt_bytes=old_receipt_bytes,
        receipt_bytes=receipt_bytes,
        old_links=old_links,
        new_links=new_links,
        view_changes=view_changes,
        link_changes=link_changes,
        receipt_change=receipt_change,
        actions=tuple(actions),
        report=report,
    )


def _same_entry(path: Path, witness: os.stat_result) -> bool:
    _assert_safe_existing_ancestors(path.parent, "transaction path parent", require_leaf=False)
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        return False
    return (
        os.path.samestat(current, witness)
        and stat.S_IFMT(current.st_mode) == stat.S_IFMT(witness.st_mode)
    )


def _transfer_applied(transfer: _Transfer) -> bool:
    at_source = _same_entry(transfer.source, transfer.witness)
    at_destination = _same_entry(transfer.destination, transfer.witness)
    if at_destination and (transfer.hardlink or not os.path.lexists(transfer.source)):
        return True
    if at_source and not at_destination:
        return False
    raise _error(
        f"transaction transfer has uncertain completion: {transfer.source} -> {transfer.destination}"
    )


def _acquire_directory(acquisition: _DirectoryAcquisition) -> None:
    acquisition.state = "pending"
    try:
        os.mkdir(acquisition.path)
    except FileExistsError:
        acquisition.state = "refused"
        raise
    st = os.lstat(acquisition.path)
    _reject_reparse(acquisition.path, st, "transaction directory")
    if not stat.S_ISDIR(st.st_mode):
        raise _error(f"transaction directory is not a directory: {acquisition.path}")
    acquisition.witness = st
    acquisition.state = "owned"


def _owns_directory(acquisition: _DirectoryAcquisition) -> bool:
    if acquisition.state in {"unattempted", "refused"}:
        return False
    if acquisition.witness is None:
        if not os.path.lexists(acquisition.path):
            return False
        raise _error(f"directory acquisition is uncertain; preserve {acquisition.path}")
    if not _same_entry(acquisition.path, acquisition.witness):
        raise _error(f"transaction directory changed; preserve {acquisition.path}")
    return True


def _ensure_directory(
    path: Path, home: Path, created: list[_DirectoryAcquisition]
) -> None:
    if path == home:
        return
    try:
        relative = path.relative_to(home)
    except ValueError as exc:
        raise _error(f"refusing to create directory outside home: {path}") from exc
    current = home
    for component in relative.parts:
        slot = _strict_slot(current, component, f"output directory {path}")
        if slot is None:
            candidate = current / component
            acquisition = _DirectoryAcquisition(candidate)
            created.append(acquisition)
            try:
                _acquire_directory(acquisition)
            except FileExistsError:
                slot = _strict_slot(current, component, f"output directory {path}")
                if slot is None:
                    raise _error(f"output directory appeared with unsafe spelling: {candidate}")
            except OSError as exc:
                raise _error(f"cannot create output directory {candidate}: {exc}") from exc
            else:
                slot = candidate
        st = os.lstat(slot)
        _reject_reparse(slot, st, f"output directory {path}")
        if not stat.S_ISDIR(st.st_mode):
            raise _error(f"output parent is not a directory: {slot}")
        current = slot


def _open_lock_descriptor(path: Path, *, create: bool) -> int:
    if not create:
        st = os.lstat(path)
        _reject_reparse(path, st, "publisher lock")
        if not stat.S_ISREG(st.st_mode):
            raise _error(f"publisher lock is not a regular file: {path}")

    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        handle = create_file(
            str(path),
            0x80000000 | 0x40000000,
            0x1 | 0x2,
            None,
            1 if create else 3,  # CREATE_NEW / OPEN_EXISTING
            0x00200000 | 0x80,  # OPEN_REPARSE_POINT / NORMAL
            None,
        )
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = (wintypes.HANDLE,)
            close_handle.restype = wintypes.BOOL
            close_handle(handle)
            raise

    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    return os.open(path, flags, 0o644)


def _remove_created_lock_windows(
    path: Path,
    witness: os.stat_result,
    *,
    require_full_marker: bool,
) -> str | None:
    """Delete a lock file we created only if no other handle holds it.

    Returns ``None`` when deletion is verified (or another live writer now holds
    a handle to the lock), or a diagnostic string describing remaining evidence
    when safe deletion could not be proven.
    """

    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    set_file_info = kernel32.SetFileInformationByHandle
    set_file_info.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    set_file_info.restype = wintypes.BOOL

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    # dwShareMode=0 succeeds only when zero other processes hold any handle.
    handle = create_file(
        str(path),
        0x00010000 | 0x80000000,  # DELETE | GENERIC_READ
        0,
        None,
        3,  # OPEN_EXISTING
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    if handle == ctypes.c_void_p(-1).value:
        err = ctypes.get_last_error()
        if err in {2, 3, 32, 33}:
            # Already absent or legitimately opened by another concurrent writer.
            return None
        return f"cannot exclusively reopen newly created lock {path}: {ctypes.WinError(err)}"
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException as exc:
        close_handle(handle)
        return f"cannot wrap handle for newly created lock {path}: {exc}"
    try:
        st = os.fstat(descriptor)
        if not stat.S_ISREG(st.st_mode) or not os.path.samestat(st, witness):
            return f"newly created lock {path} identity changed before cleanup; preserved"
        data = os.read(descriptor, len(LOCK_MARKER) + 1)
        valid_owned = (
            data == LOCK_MARKER if require_full_marker else LOCK_MARKER.startswith(data)
        )
        if not valid_owned:
            return f"newly created lock {path} contents changed before cleanup; preserved"
        info = _FileDispositionInfo(1)
        ok = set_file_info(
            msvcrt.get_osfhandle(descriptor),
            4,  # FileDispositionInfo
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            return (
                f"SetFileInformationByHandle failed for newly created lock {path}: "
                f"{ctypes.WinError(err)}"
            )
    except OSError as exc:
        return f"error while deleting newly created lock {path}: {exc}"
    finally:
        os.close(descriptor)

    try:
        remaining = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"cannot verify removal of newly created lock {path}: {exc}"
    if os.path.samestat(remaining, witness):
        return f"newly created lock {path} remained after deletion request; inspect manually"
    return None


class _WriterLock:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.path = home.joinpath(*LOCK_REL.split("/"))
        self.file: BinaryIO | None = None
        self._windows_locked = False
        self._posix_locked = False
        self._created = False
        self._marker_written = False
        self._witness: os.stat_result | None = None
        self._created_dirs: list[_DirectoryAcquisition] = []
        self._committed = False

    def mark_committed(self) -> None:
        self._committed = True

    def _cleanup_created_dirs(self) -> list[str]:
        issues: list[str] = []
        for acquisition in reversed(self._created_dirs):
            if not os.path.lexists(acquisition.path):
                continue
            try:
                if not _owns_directory(acquisition):
                    issues.append(
                        f"newly created directory {acquisition.path} identity changed; preserved"
                    )
                    continue
                os.rmdir(acquisition.path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                # Non-empty directories (e.g. preserved recovery workspace or live writer)
                # are intentionally left intact.
                if exc.errno in {39, 17, 66} or getattr(exc, "winerror", None) == 145:
                    continue
                issues.append(f"could not remove newly created directory {acquisition.path}: {exc}")
            except PublicationError as exc:
                issues.append(str(exc))
        self._created_dirs.clear()
        return issues

    def _release_and_cleanup(self) -> str | None:
        issues: list[str] = []
        should_remove_lock = (
            self._created and not self._committed and self._witness is not None
        )
        witness = self._witness
        require_full_marker = self._marker_written

        if self.file is not None:
            descriptor = self.file.fileno()
            try:
                if should_remove_lock and os.name != "nt" and witness is not None:
                    try:
                        current_st = os.lstat(self.path)
                        if stat.S_ISLNK(current_st.st_mode) or _is_reparse(current_st):
                            issues.append(
                                f"newly created lock {self.path} became a reparse point; preserved"
                            )
                        elif not os.path.samestat(current_st, witness):
                            issues.append(
                                f"newly created lock {self.path} identity changed; preserved"
                            )
                        else:
                            os.unlink(self.path)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        issues.append(
                            f"could not unlink newly created lock {self.path}: {exc}"
                        )
                if self._windows_locked:
                    import msvcrt

                    self.file.seek(0)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                    self._windows_locked = False
                elif self._posix_locked:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                    self._posix_locked = False
            finally:
                self.file.close()
                self.file = None

        self._created = False
        self._witness = None
        self._marker_written = False

        if should_remove_lock and os.name == "nt" and witness is not None:
            win_issue = _remove_created_lock_windows(
                self.path, witness, require_full_marker=require_full_marker
            )
            if win_issue is not None:
                issues.append(win_issue)

        if not self._committed and self._created_dirs:
            issues.extend(self._cleanup_created_dirs())

        return "; ".join(issues) if issues else None

    def __enter__(self) -> _WriterLock:
        store_root = self.path.parent
        try:
            _ensure_directory(store_root, self.home, self._created_dirs)
            slot = _strict_slot(store_root, self.path.name, "publisher lock")
            created = slot is None
            try:
                descriptor = _open_lock_descriptor(self.path, create=created)
            except FileExistsError:
                created = False
                slot = _strict_slot(store_root, self.path.name, "publisher lock")
                if slot is None:
                    raise _error("publisher lock appeared with unsafe spelling")
                descriptor = _open_lock_descriptor(self.path, create=False)
            except OSError as exc:
                raise _error(f"cannot open publisher lock {self.path}: {exc}") from exc
            self.file = os.fdopen(descriptor, "r+b", buffering=0)
            st = os.fstat(descriptor)
            if not stat.S_ISREG(st.st_mode):
                raise _error(f"publisher lock is not a regular file: {self.path}")
            path_st = os.lstat(self.path)
            _reject_reparse(self.path, path_st, "publisher lock")
            if not os.path.samestat(st, path_st):
                raise _error("publisher lock changed while being opened")
            if created:
                # Establish ownership immediately after exclusive creation so any
                # locking/write/fsync failure cleans up this fresh lock safely.
                self._created = True
                self._witness = st
            try:
                if os.name == "nt":
                    import msvcrt

                    self.file.seek(0)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    self._windows_locked = True
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._posix_locked = True
            except (OSError, BlockingIOError) as exc:
                raise _error("another skill publisher holds the writer lock") from exc

            locked_path_stat = os.lstat(self.path)
            _reject_reparse(self.path, locked_path_stat, "publisher lock")
            if not os.path.samestat(st, locked_path_stat):
                raise _error("publisher lock changed after locking")
            self.file.seek(0)
            marker = self.file.read()
            if created:
                if marker:
                    self._created = False
                    self._witness = None
                    raise _error("new publisher lock unexpectedly contains data")
                self.file.seek(0)
                self.file.write(LOCK_MARKER)
                self.file.truncate()
                self.file.flush()
                os.fsync(descriptor)
                self._marker_written = True
            elif marker != LOCK_MARKER:
                raise _error(
                    f"publisher lock has a foreign or incomplete marker: {self.path}"
                )
            return self
        except BaseException as exc:
            cleanup_issue = self._release_and_cleanup()
            if cleanup_issue is not None:
                raise PublicationError(
                    f"{exc}; lock cleanup could not be verified, inspect remaining evidence: "
                    f"{cleanup_issue}"
                ) from exc
            raise

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        cleanup_issue = self._release_and_cleanup()
        if cleanup_issue is not None:
            if exc is not None:
                raise PublicationError(
                    f"{exc}; lock cleanup could not be verified, inspect remaining evidence: "
                    f"{cleanup_issue}"
                ) from exc
            raise PublicationError(
                f"lock cleanup could not be verified, inspect remaining evidence: {cleanup_issue}"
            )


def _verify_pre_mutation(plan: _Plan) -> None:
    home = plan.home
    active_aliases = {alias for alias, _ in set(plan.old_links) | set(plan.new_links)}
    _validate_output_parents(home, active_aliases)
    receipt_path = home.joinpath(*RECEIPT_REL.split("/"))
    store_root = receipt_path.parent
    receipt_slot = _strict_slot(store_root, receipt_path.name, "ownership receipt")
    if plan.old_receipt_bytes is None:
        if receipt_slot is not None:
            raise _error("ownership receipt appeared during publication")
    else:
        if receipt_slot is None:
            raise _error("ownership receipt disappeared during publication")
        if _read_regular_bytes(receipt_slot, "ownership receipt") != plan.old_receipt_bytes:
            raise _error("ownership receipt changed during publication")

    old_sources = plan.old_receipt.sources if plan.old_receipt else {}
    _inspect_owned_slots(
        home,
        old_sources,
        plan.candidates,
        plan.old_links,
        plan.new_links,
        during_publication=True,
    )


def _verify_new_outputs(plan: _Plan) -> None:
    home = plan.home
    sources_root = home.joinpath(*SOURCES_REL.split("/"))
    old_sources = plan.old_receipt.sources if plan.old_receipt else {}
    for source_id in sorted(set(old_sources) | set(plan.candidates)):
        path = sources_root / source_id
        candidate = plan.candidates.get(source_id)
        if candidate is None:
            if os.path.lexists(path):
                raise _error(f"removed publication reappeared before commit: {path}")
            continue
        if not os.path.lexists(path):
            raise _error(f"new publication is missing before commit: {path}")
        if _current_tree_digest(path, f"new publication {source_id!r}") != candidate.digest:
            raise _error(f"new publication {source_id!r} changed before commit")

    for key in sorted(set(plan.old_links) | set(plan.new_links)):
        path = _target_root_path(home, key.target) / key.skill
        target = plan.new_links.get(key)
        if target is None:
            if os.path.lexists(path):
                raise _error(f"removed {key.target} skill reappeared before commit: {path}")
            continue
        if not os.path.lexists(path):
            raise _error(f"new {key.target} skill is missing before commit: {path}")
        _require_expected_link(path, target, f"new {key.target} skill {key.skill!r}")


def _write_tree(path: Path, files: Mapping[str, PublishedFile]) -> None:
    for relative, selected in sorted(files.items()):
        destination = path.joinpath(*relative.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as output:
            output.write(selected.data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(destination, 0o755 if selected.executable else 0o644)


def _create_directory_link(link: Path, target: Path) -> None:
    """Filesystem seam for failure-injection tests."""

    os.symlink(str(target), str(link), target_is_directory=True)


def _install_directory_link(transfer: _Transfer) -> None:
    """Install an already-owned symlink without overwriting an arriving entry."""

    if transfer.hardlink:
        os.link(transfer.source, transfer.destination, follow_symlinks=False)
    else:
        os.rename(transfer.source, transfer.destination)


def _atomic_replace_file(write: _FileWrite) -> None:
    path = write.path
    descriptor: int | None = None
    temporary_name: str | None = None
    output: BinaryIO | None = None
    write.preparing = True
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        output = os.fdopen(descriptor, "wb")
        temporary = Path(temporary_name)
        write.prepared = _Transfer(temporary, path, os.fstat(descriptor), write.old is None)
        write.preparing = False
        output.write(write.new)
        output.flush()
        os.fsync(output.fileno())
        output.close()
        os.chmod(temporary, 0o644)
        if write.old is None:
            if os.path.lexists(path):
                raise _error(f"destination appeared before atomic write: {path}")
            try:
                os.link(temporary, path)
            except FileExistsError as exc:
                raise _error(f"destination appeared before atomic write: {path}") from exc
        else:
            if not os.path.lexists(path):
                raise _error(f"destination disappeared before atomic write: {path}")
            if _read_regular_bytes(path, f"atomic destination {path.name}") != write.old:
                raise _error(f"destination changed before atomic write: {path}")
            os.replace(temporary, path)
    except BaseException:
        if write.prepared is None and descriptor is not None and temporary_name is not None:
            try:
                write.prepared = _Transfer(
                    Path(temporary_name), path, os.fstat(descriptor), write.old is None
                )
                write.preparing = False
            except OSError:
                pass
        raise
    finally:
        if output is not None:
            output.close()
        elif descriptor is not None:
            os.close(descriptor)


def _cleanup_file_temporary(write: _FileWrite) -> None:
    prepared = write.prepared
    if prepared is None and write.preparing:
        raise _error(f"commit temporary acquisition is uncertain; inspect {write.path.parent}")
    if prepared is not None and os.path.lexists(prepared.source):
        if not _same_entry(prepared.source, prepared.witness):
            raise _error(f"prepared commit file changed; preserve {prepared.source}")
        prepared.source.unlink()


def _write_receipt(write: _FileWrite) -> None:
    """Receipt-write seam for failure-injection tests."""

    _atomic_replace_file(write)


def _cleanup_work(path: Path) -> None:
    """Post-commit/recovery cleanup seam for failure-injection tests."""

    shutil.rmtree(path)


def _remove_verified_tree(path: Path, digest: str) -> None:
    if not os.path.lexists(path):
        return
    if _current_tree_digest(path, f"transaction-installed publication {path.name!r}") != digest:
        raise _error(f"transaction-installed publication changed before recovery: {path}")
    shutil.rmtree(path)


def _restore_file(path: Path, new: bytes, old: bytes | None) -> None:
    if not os.path.lexists(path):
        if old is None:
            return
        raise _error(f"transaction output disappeared before recovery: {path}")
    current = _read_regular_bytes(path, f"transaction output {path.name}")
    if current != new:
        raise _error(f"transaction output changed before recovery: {path}")
    if old is None:
        path.unlink()
    else:
        restoration = _FileWrite(path, old, new)
        _atomic_replace_file(restoration)
        _cleanup_file_temporary(restoration)


def _restore_backup(transfer: _Transfer, label: str) -> None:
    if os.path.lexists(transfer.source):
        raise _error(f"cannot restore {label} over existing path: {transfer.source}")
    os.rename(transfer.destination, transfer.source)


def _recover(work: Path, record: _TransactionRecord) -> list[str]:
    failures: list[str] = []

    def attempt(description: str, operation: Any) -> None:
        try:
            operation()
        except BaseException as exc:
            failures.append(f"{description}: {exc}")

    for write in reversed(record.file_writes):
        def restore_write(w: _FileWrite = write) -> None:
            if w.prepared is not None and _transfer_applied(w.prepared):
                _restore_file(w.path, w.new, w.old)

        attempt(f"restore {write.path}", restore_write)

    for transfer, target in reversed(record.created_links):
        def remove_link(op: _Transfer = transfer, t: Path = target) -> None:
            if not _transfer_applied(op):
                return
            if not _link_matches(op.destination, t):
                raise _error(f"transaction-installed link changed before recovery: {op.destination}")
            op.destination.unlink()

        attempt(f"remove new link {transfer.destination}", remove_link)

    for transfer, digest in reversed(record.installed_views):
        def remove_view(op: _Transfer = transfer, d: str = digest) -> None:
            if _transfer_applied(op):
                _remove_verified_tree(op.destination, d)

        attempt(f"remove new publication {transfer.destination}", remove_view)

    for transfer, digest in reversed(record.backed_views):
        def restore_view(op: _Transfer = transfer, d: str = digest) -> None:
            if not _transfer_applied(op):
                if os.path.lexists(op.destination):
                    raise _error(f"unowned publication backup appeared: {op.destination}")
                return
            if _current_tree_digest(op.destination, "publication backup") != d:
                raise _error(f"publication backup changed: {op.destination}")
            _restore_backup(op, "publication")

        attempt(f"restore publication {transfer.source}", restore_view)

    for transfer, target in reversed(record.backed_links):
        def restore_link(op: _Transfer = transfer, t: Path = target) -> None:
            if not _transfer_applied(op):
                if os.path.lexists(op.destination):
                    raise _error(f"unowned link backup appeared: {op.destination}")
                return
            _require_expected_link(op.destination, t, "link backup")
            _restore_backup(op, "link")

        attempt(f"restore link {transfer.source}", restore_link)

    for write in record.file_writes:
        attempt(
            f"remove prepared commit file for {write.path}",
            lambda w=write: _cleanup_file_temporary(w),
        )

    for acquisition in reversed(record.created_directories):
        def remove_empty(a: _DirectoryAcquisition = acquisition) -> None:
            if _owns_directory(a):
                os.rmdir(a.path)

        attempt(f"remove transaction-created directory {acquisition.path}", remove_empty)

    if not failures:
        def cleanup_owned_work() -> None:
            if _owns_directory(record.work):
                _cleanup_work(work)

        attempt(f"remove work directory {work}", cleanup_owned_work)
    return failures


def _execute_plan(plan: _Plan, *, on_commit: Any = None) -> Report:
    if not plan.actions:
        return plan.report

    home = plan.home
    work = home.joinpath(*WORK_REL.split("/"))
    sources_root = home.joinpath(*SOURCES_REL.split("/"))
    receipt_path = home.joinpath(*RECEIPT_REL.split("/"))
    record = _TransactionRecord.empty(work)

    try:
        if os.path.lexists(work):
            raise _error(f"publisher work directory appeared during publication: {work}")
        _acquire_directory(record.work)

        # Probe directory-symlink privilege inside the transient workspace before
        # any live mutation (including content-only updates and retirements).
        probe_target = work / "link-probe-target"
        probe_link = work / "link-probe"
        os.mkdir(probe_target)
        _create_directory_link(probe_link, probe_target)
        probe_installed = work / "link-probe-installed"
        probe_transfer = _Transfer(
            probe_link, probe_installed, os.lstat(probe_link), os.name != "nt"
        )
        _install_directory_link(probe_transfer)
        _require_expected_link(probe_installed, probe_target, "directory-symlink probe")
        if not _same_entry(probe_installed, probe_transfer.witness):
            raise _error("directory-symlink installation did not preserve identity")
        probe_installed.unlink()
        if os.path.lexists(probe_link):
            probe_link.unlink()
        probe_target.rmdir()

        staged_views: dict[str, Path] = {}
        if any(change != "remove" for change in plan.view_changes.values()):
            new_root = work / "new"
            os.mkdir(new_root)
            for source_id, change in sorted(plan.view_changes.items()):
                if change == "remove":
                    continue
                candidate = plan.candidates[source_id]
                staged = new_root / source_id
                os.mkdir(staged)
                _write_tree(staged, candidate.files)
                if _current_tree_digest(staged, f"staged publication {source_id!r}") != candidate.digest:
                    raise _error(f"staged publication {source_id!r} failed digest verification")
                staged_views[source_id] = staged

        links_to_create = [
            key
            for key, change in plan.link_changes.items()
            if change in {"create", "retarget", "repair"}
        ]

        _verify_pre_mutation(plan)

        old_views_root: Path | None = None
        for source_id, change in sorted(plan.view_changes.items()):
            if change not in {"update", "remove"}:
                continue
            current = sources_root / source_id
            if not os.path.lexists(current):
                continue
            old_source = plan.old_receipt.sources[source_id] if plan.old_receipt else None
            if (
                old_source is None
                or _current_tree_digest(current, f"owned publication {source_id!r}")
                != old_source.digest
            ):
                raise _error(f"publication {source_id!r} changed immediately before backup")
            if old_views_root is None:
                old_views_root = work / "old-views"
                os.mkdir(old_views_root)
            backup = old_views_root / source_id
            if os.path.lexists(backup):
                raise _error(f"publication backup destination exists: {backup}")
            transfer = _Transfer(current, backup, os.lstat(current))
            record.backed_views.append((transfer, old_source.digest))
            os.rename(current, backup)

        for key, change in sorted(plan.link_changes.items()):
            if change not in {"remove", "retarget"}:
                continue
            current = _target_root_path(home, key.target) / key.skill
            if not os.path.lexists(current):
                continue
            expected = plan.old_links[key]
            _require_expected_link(
                current,
                expected,
                f"{key.target} skill {key.skill!r} immediately before backup",
            )
            backup_parent = work / "old-links" / key.target
            backup_parent.mkdir(parents=True, exist_ok=True)
            backup = backup_parent / key.skill
            if os.path.lexists(backup):
                raise _error(f"link backup destination exists: {backup}")
            transfer = _Transfer(current, backup, os.lstat(current))
            record.backed_links.append((transfer, expected))
            os.rename(current, backup)

        if staged_views:
            _ensure_directory(sources_root, home, record.created_directories)
            for source_id, staged in sorted(staged_views.items()):
                destination = sources_root / source_id
                if os.path.lexists(destination):
                    raise _error(
                        f"publication destination appeared during transaction: {destination}"
                    )
                transfer = _Transfer(staged, destination, os.lstat(staged))
                record.installed_views.append((transfer, plan.candidates[source_id].digest))
                os.rename(staged, destination)

        if links_to_create:
            for key in sorted(links_to_create):
                target_root = _target_root_path(home, key.target)
                _ensure_directory(target_root, home, record.created_directories)
                destination = target_root / key.skill
                target = plan.new_links[key]
                if os.path.lexists(destination):
                    raise _error(
                        f"{key.target} skill destination appeared during transaction: {destination}"
                    )
                staged_parent = work / "new-links" / key.target
                staged_parent.mkdir(parents=True, exist_ok=True)
                staged_link = staged_parent / key.skill
                _create_directory_link(staged_link, target)
                _require_expected_link(
                    staged_link, target, f"staged {key.target} skill {key.skill!r}"
                )
                transfer = _Transfer(
                    staged_link, destination, os.lstat(staged_link), os.name != "nt"
                )
                record.created_links.append((transfer, target))
                _install_directory_link(transfer)
                _require_expected_link(
                    destination, target, f"new {key.target} skill {key.skill!r}"
                )

        _verify_new_outputs(plan)

        if plan.receipt_change:
            write = _FileWrite(receipt_path, plan.receipt_bytes, plan.old_receipt_bytes)
            record.file_writes.append(write)
            _write_receipt(write)
    except BaseException as exc:
        failures = _recover(work, record)
        if failures:
            detail = "; ".join(failures)
            raise PublicationError(
                f"publication failed ({exc}); recovery was incomplete. "
                f"Preserve and inspect {work}: {detail}"
            ) from exc
        if record.work.state in {"unattempted", "refused"}:
            raise PublicationError(
                f"publication refused; unowned work was preserved: {exc}"
            ) from exc
        raise PublicationError(
            f"publication failed; previous outputs were restored: {exc}"
        ) from exc

    if on_commit is not None:
        on_commit()

    try:
        for write in record.file_writes:
            _cleanup_file_temporary(write)
        if not _owns_directory(record.work):
            raise _error(f"work directory ownership is uncertain; preserve {work}")
        _cleanup_work(work)
    except BaseException as exc:
        raise PublicationError(
            f"publication committed, but cleanup failed; preserve and inspect {work}: {exc}",
            committed=True,
            report=plan.report,
        ) from exc
    return plan.report


def _publish(
    home: os.PathLike[str] | str,
    catalog: Mapping[str, Any] | os.PathLike[str] | str,
    *,
    dry_run: bool,
    reserved_names: Iterable[str],
    user_home: os.PathLike[str] | str | None,
    env: Mapping[str, str] | None,
    runner: BinaryRunner | None,
) -> Report:
    home_path = _absolute_path(home)
    _assert_safe_existing_ancestors(home_path, "home", require_leaf=True)
    home_stat = os.lstat(home_path)
    _reject_reparse(home_path, home_stat, "home")
    if not stat.S_ISDIR(home_stat.st_mode):
        raise _error(f"home is not a directory: {home_path}")

    resolved_user_home = home_path if user_home is None else _absolute_path(user_home)
    if not resolved_user_home.is_dir():
        raise _error(f"user_home is not a directory: {resolved_user_home}")

    context = _BinaryContext(
        home=home_path,
        user_home=resolved_user_home,
        env=os.environ if env is None else env,
        runner=LocalBinaryRunner() if runner is None else runner,
    )

    archives, binaries = _load_catalog(catalog)

    if dry_run:
        candidates, skipped = _build_candidates(
            home_path,
            archives,
            binaries,
            reserved_names,
            context,
        )
        receipt_bytes = json_bytes(_receipt_value(candidates))
        plan = _preflight(
            home_path, candidates, skipped, receipt_bytes, inspect_lock=True
        )
        return plan.report

    with _WriterLock(home_path) as lock:
        candidates, skipped = _build_candidates(
            home_path,
            archives,
            binaries,
            reserved_names,
            context,
        )
        receipt_bytes = json_bytes(_receipt_value(candidates))
        plan = _preflight(
            home_path, candidates, skipped, receipt_bytes, inspect_lock=False
        )
        if not plan.actions:
            if os.path.lexists(home_path.joinpath(*RECEIPT_REL.split("/"))):
                lock.mark_committed()
            return plan.report
        return _execute_plan(plan, on_commit=lock.mark_committed)


def publish(
    home: os.PathLike[str] | str,
    catalog: Mapping[str, Any] | os.PathLike[str] | str,
    *,
    dry_run: bool = False,
    reserved_names: Iterable[str] = (),
    user_home: os.PathLike[str] | str | None = None,
    env: Mapping[str, str] | None = None,
    runner: BinaryRunner | None = None,
) -> Report:
    """Publish dynamic archive and binary skills beneath *home*.

    ``dry_run`` validates the catalog, builds candidates, runs full ownership
    preflight, and returns planned actions without mutating *home*.
    """

    try:
        return _publish(
            home,
            catalog,
            dry_run=bool(dry_run),
            reserved_names=reserved_names,
            user_home=user_home,
            env=env,
            runner=runner,
        )
    except PublicationError:
        raise
    except Exception as exc:
        raise PublicationError(str(exc)) from exc


def _repository_reserved_names(repository_root: Path) -> tuple[str, ...]:
    # Reserve retired legacy skill names and all repo-authored static skills.
    names = {"herdr"}
    skills_root = repository_root / "dot_agents" / "skills"
    if os.path.lexists(skills_root):
        st = os.lstat(skills_root)
        _reject_reparse(skills_root, st, "repository skills directory")
        if not stat.S_ISDIR(st.st_mode):
            raise _error(f"repository skills path is not a directory: {skills_root}")
        try:
            with os.scandir(skills_root) as entries:
                for entry in entries:
                    entry_stat = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(entry_stat.st_mode) and not _is_reparse(entry_stat):
                        names.add(entry.name)
        except OSError as exc:
            raise _error(f"cannot discover repository skill names: {exc}") from exc
    return tuple(sorted(names))


def _print_report(report: Report, *, dry_run: bool) -> None:
    if report.actions:
        heading = "Publication preview:" if dry_run else "Publication actions:"
        print(heading)
        prefix = "would " if dry_run else ""
        for action in report.actions:
            print(f"  - {prefix}{action}")
    else:
        print("Skill publication is already up to date; no actions are required.")
    if report.skipped:
        print(f"Skipped absent optional binaries: {', '.join(report.skipped)}")


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise PublicationError(f"invalid command line: {message}")


def main(argv: Sequence[str] | None = None) -> int:
    repository_root = Path(__file__).resolve().parent
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="validate and preview without writes"
    )
    parser.add_argument("--home", type=Path, default=Path.home(), help="publication home")
    parser.add_argument(
        "--user-home",
        type=Path,
        default=None,
        help="user profile home for Scoop/home-anchored binaries (defaults to --home)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=repository_root / ".chezmoidata" / "agent-skills.toml",
        help="TOML file containing [agent_skills]",
    )
    try:
        arguments = parser.parse_args(argv)
        reserved = _repository_reserved_names(repository_root)
        report = publish(
            arguments.home,
            arguments.config,
            dry_run=arguments.dry_run,
            reserved_names=reserved,
            user_home=arguments.user_home,
        )
    except (PublicationError, OSError, TypeError, ValueError) as exc:
        print(f"Skill publication failed: {exc}", file=sys.stderr)
        return 1

    _print_report(report, dry_run=arguments.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
