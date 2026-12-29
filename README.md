# Windows dotfiles

WinGet provisions the software; [chezmoi](https://www.chezmoi.io/) deploys my
PowerShell, terminal, editor, and coding-agent configuration to the Windows user profile.

## Setup

1. **Provision the tools.** Download and review [configuration.dsc.yaml](configuration.dsc.yaml).
   In a non-elevated PowerShell, run WinGet 1.9+ from the folder containing the file:

   ```powershell
   winget configure -f .\configuration.dsc.yaml
   ```

   The manifest installs chezmoi and uses Scoop's default `~/scoop` location.
   Accept WinGet's elevation prompt for OpenSSH Server.
   SSH starts at boot; its firewall rule allows TCP 22 only from the local subnet
   on networks marked **Private** or **Public**. To let SSH sessions use Scoop’s
   `current` and `persist` junctions, the manifest removes OpenSSH’s
   [RedirectionGuard](https://www.microsoft.com/en-us/msrc/blog/2025/06/redirectionguard-mitigating-unsafe-junction-traversal-in-windows)
   opt-in for `sshd.exe` only. This lets the privileged SSH service follow
   user-created junctions. Apply from a local console: changing the policy
   restarts a running `sshd`.

2. **Initialize the dotfiles.** Open a fresh PowerShell 7 session so the new tools
   are on `PATH`. Clone the source without applying it:

   ```powershell
   chezmoi init ningw42/dotfiles-windows
   ```

   The [setup prompts](.chezmoi.toml.tmpl) ask for a colorscheme, password manager,
   Git name and email, and SSH **public** signing key.

3. **Prepare for the first apply.** Restore the age identity that decrypts this
   repo's `secrets.yaml.age` to `~/.config/chezmoi/key.txt`. Shared skills require
   directory symlinks; enable Windows Developer Mode if your user can't create them.

   To pair this PC with Moshi, add the token from the app’s **Settings → Hooks**
   as the optional `moshi_pairing_token` string in `secrets.yaml.age`. From the
   source directory, use `chezmoi edit-encrypted secrets.yaml.age`; commit only the
   encrypted file. Without the field, apply skips pairing and retries on a later apply.
   After pairing, Moshi keeps its own DPAPI-protected credentials on this PC.

   If you're switching from Scoop's HerdR desktop defaults, quit the app and copy
   any layouts or mods you want to keep from `~/scoop/persist/herdr-app/data/` to
   `~/.config/herdr-app/`. Skip `herdr-app.sock`; chezmoi doesn't move the old data.

4. **Preview, then deploy.** Review the diff privately: existing files may contain
   old credentials. If the changes look right, apply them and restart your terminal
   and any running apps that need the new environment.

   ```powershell
   chezmoi diff
   chezmoi apply
   ```

   A full apply also compares the [SSH server config](.chezmoitemplates/openssh/sshd_config.tmpl)
   with `%ProgramData%/ssh/sshd_config`. If they differ, review the printed diff
   and approve the elevation prompt. Only the SSH installer is elevated; it
   validates the config before replacing it and restarts `sshd` only if running.
   For `ningw`, the [user-level authorized keys](dot_ssh/private_authorized_keys)
   authorize administrator SSH logins; other administrators keep the Windows default.

## Coding agents

Install Claude Code or Codex separately if you use them. Claude Code and Copilot CLI
use their own sign-ins. Supply any required OpenCode or MCP environment variables yourself.

During `chezmoi apply`, the Codex and pi provider keys are decrypted and stored
using Windows DPAPI for the current user. After verifying that Codex and pi can
retrieve their keys, remove any obsolete credential exports; setup leaves them untouched.

[Moshi for Windows](https://getmoshi.app/docs/install-moshi-hook) is an unsigned
preview. DSC installs [personal/moshi-hook](https://github.com/ningw42/scoop-bucket/blob/master/bucket/moshi-hook.json).
Run the first apply from a non-elevated desktop session. Chezmoi disables
self-updates in [Moshi's settings](dot_config/moshi/config.toml) before it
[starts Moshi and registers it at sign-in](.chezmoiscripts/run_after_moshi-service.ps1.tmpl).
It also configures [integrations](.chezmoiscripts/run_onchange_before_moshi-integrations.ps1.tmpl)
for Claude Code, Codex, GitHub Copilot CLI, OpenCode, and pi, including inline
visuals for Claude Code and Codex.

Scoop skips running apps. To upgrade, run `moshi-hook service uninstall` to
stop the daemon, then `scoop update moshi-hook` and `chezmoi apply` to refresh
hooks and restore startup.

For source-editing rules, external pin updates, and tests, see [AGENTS.md](AGENTS.md).
