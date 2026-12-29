"""Render actual LLM templates using isolated sources, never personal secrets/state."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
CHEZMOI = shutil.which("chezmoi")
POWERSHELL = shutil.which("pwsh")


def write_age_fixture(path, generated):
    """Save a disposable chezmoi age-keygen identity and return its public recipient."""
    # Unlike standalone age-keygen, chezmoi 2.75 has no -y flag.
    prefix = "# public key: "
    for line in generated.splitlines():
        if line.startswith(prefix):
            path.write_text(generated, encoding="utf-8")
            return line.removeprefix(prefix)
    raise AssertionError("chezmoi age-keygen omitted the fixture recipient")


def prepare_source(source):
    """Copy only public rendering dependencies; the age store is deliberately absent."""
    shutil.copytree(REPO_ROOT / ".chezmoidata", source / ".chezmoidata", dirs_exist_ok=True)
    for name in ("credentials", "llm", "moshi"):
        path = Path(".chezmoitemplates") / name
        shutil.copytree(REPO_ROOT / path, source / path, dirs_exist_ok=True)
    shutil.copyfile(REPO_ROOT / "render_llm_config.py", source / "render_llm_config.py")


def render_template(
    path,
    *,
    home="C:/Users/fixture",
    dest_dir=None,
    source_dir=None,
    text=None,
    extra_data=None,
    local_app_data=None,
):
    import json

    if not CHEZMOI:
        raise RuntimeError("chezmoi is required for template rendering")
    with tempfile.TemporaryDirectory(prefix="llm render ") as temporary:
        root = Path(temporary)
        source = Path(source_dir) if source_dir is not None else root / "source"
        source.mkdir(parents=True, exist_ok=True)
        prepare_source(source)
        config = root / "config.json"
        config.write_text("{}", encoding="utf-8")
        extra = dict(extra_data or {})
        extra_chezmoi = extra.pop("chezmoi", {})
        resolved_dest = dest_dir if dest_dir is not None else home
        chezmoi_data = {
            "homeDir": str(home),
            "destDir": str(resolved_dest),
            "sourceDir": str(source),
            "os": "windows",
            **extra_chezmoi,
        }
        data = {
            "chezmoi": chezmoi_data,
            "llm_python": sys.executable,
            "llm_pwsh": POWERSHELL or "C:/Program Files/PowerShell/7/pwsh.exe",
            "colorscheme": "catppuccin-mocha",
            **extra,
        }
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("CHEZMOI_")}
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "XDG_CACHE_HOME": str(root / "xdg-cache"),
                "XDG_DATA_HOME": str(root / "xdg-data"),
                "XDG_STATE_HOME": str(root / "xdg-state"),
                "APPDATA": str(root / "appdata"),
                "LOCALAPPDATA": str(local_app_data or root / "localappdata"),
            }
        )
        result = subprocess.run(
            [CHEZMOI, "execute-template", "--source", str(source),
             "--config", str(config), "--config-format", "json",
             "--destination", str(resolved_dest),
             "--persistent-state", str(root / "state.boltdb"), "--cache", str(root / "cache"),
             "--override-data", json.dumps(data), "--no-tty", "--no-pager", "--refresh-externals=never"],
            input=text if text is not None else (REPO_ROOT / path).read_text("utf-8"),
            capture_output=True, text=True, encoding="utf-8", timeout=30,
            cwd=root,
            env=env,
        )
        if result.returncode:
            raise AssertionError(f"Template rendering failed: {result.stderr}")
        return result.stdout
