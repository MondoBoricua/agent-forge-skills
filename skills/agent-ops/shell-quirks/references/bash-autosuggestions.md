# Fish-style suggestions in interactive Bash

Use `ble.sh` when the user wants gray inline history suggestions while keeping Bash.
This is a per-user terminal customization. It does not require changing the login shell,
root access, a GPU, or a specific distribution. Do not deploy fleet-wide from
one successful host test: inspect and validate each target account separately.

## Audit and scope

- Read the host's configuration; check its real shell, `bash --version`, `~/.bashrc`,
  login startup files, existing `ble.sh`/`~/.blerc`, prompt, `bash-completion`, and `fzf` wiring.
- Preserve existing startup flow and any early noninteractive return. A login shell
  may source `~/.bashrc` already: avoid adding another source that duplicates output.
- Never overwrite existing `~/.bashrc`, `~/.blerc`, or an installed `ble.sh` tree blindly. Back up
  each changed existing file with metadata, then compare the backup before editing.
- Keep downloads, candidate rcfiles, and test histories in a disposable task directory.
  Rehearsing a shell can still write caches; inspect its startup for other side effects.
- Before SSH, follow the parent skill's alias, `RemoteCommand`, and shell quoting rules.
  Do not distribute histories, credentials, or machine-specific settings.

## Get and verify ble.sh

Upstream: `https://github.com/akinomyoga/ble.sh`. Read its current README, releases,
recent activity, and issues relevant to the host's prompt/`fzf` versions first. Prefer an
up-to-date packaged build when available; otherwise verify a pinned release asset before
extracting or running it. A `nightly` asset name alone is mutable, not a reproducible pin.

Fetch release metadata using `gh api repos/akinomyoga/ble.sh/releases/tags/nightly` (or the
relevant release tag). Compare the downloaded archive's `sha256sum` with that asset's
published `digest`. If no digest is published, resolve verification before running the
archive's code.

After inspecting and extracting the verified archive, its upstream installation command is:

```bash
bash /path/to/extracted/ble.sh --install "$HOME/.local/share"
```

The extracted path is a placeholder. First rehearse the same payload with a disposable
installation prefix and candidate rcfile. For the actual user install, the entry point
is `~/.local/share/blesh/ble.sh`. Preserve or explicitly migrate any prior installation.

## Merge into the existing Bash startup

Place this before prompt/`fzf` initialization, after any early interactive-session guard:

```bash
# Fish-style inline suggestions for interactive Bash terminals.
if [[ $- == *i* && -t 0 && -t 1 && ${TERM:-dumb} != dumb && -r ~/.local/share/blesh/ble.sh ]]; then
    source -- ~/.local/share/blesh/ble.sh --attach=none
fi
```

Keep all existing shell initialization. At the end of that interactive startup, attach:

```bash
[[ ! ${BLE_VERSION-} ]] || ble-attach
```

If a distribution provides a shared Bash RC file, source `ble.sh` before it (after your
interactive guard) and attach after your personal setup; never edit vendor files under
`/usr/share/`. Do not source `ble.sh` from inside a function or with standard streams
redirected; use a genuine interactive TTY for runtime tests.

Merge these settings into the existing `~/.blerc` (create it only when absent):

```bash
bleopt complete_auto_complete=1
ble-face -s auto_complete fg=242
if command -v fzf >/dev/null 2>&1; then
    ble-import -d integration/fzf-key-bindings
fi
```

The upstream bundle includes the `fzf` integration. If the host also uses `fzf` completion,
follow upstream's completion integration instructions and retain `bash-completion` load
order. Do not replace a working prompt or completion system just to add suggestions.

## Verify in a fresh shell

1. Run `bash -n` separately on every changed rcfile and script. Run `shellcheck` if present;
   report it unavailable rather than claiming it passed.
2. Start a real interactive Bash against the candidate configuration, with a separate
   `HISTFILE`. Add a harmless history entry: `history -s 'echo BASH_SUGGEST_CHECK'`.
3. Type `echo BASH_SUG` without Enter. Verify that the remainder appears in gray.
   Press Right at end of line, then Enter; expect `BASH_SUGGEST_CHECK`.
4. If `fzf` is configured, press `Ctrl+R`, confirm history opens, and cancel it. Check the
   existing prompt/aliases and `TAB` completion in the real terminal.
5. Compare noninteractive output against the pre-change baseline. For example:
   `bash -c 'source ~/.bashrc; printf "%s\n" "${BLE_VERSION-unloaded}"'` should report
   `unloaded` and no plugin/greeting chatter. Also check noninteractive SSH where relevant.
6. Open a normal new terminal. Existing shells need a fresh startup; restarting services
   or rebooting the host is not required for this per-user change.

Verify on each target host and Bash version; do not assume a single host test establishes
compatibility across other servers, prompts, or versions.

## Revert

Remove only the added source/attach blocks and `ble.sh` settings, or restore verified
backups if no later changes would be lost. Start a new shell and rerun the noninteractive
baseline. Remove addon files only after confirming no remaining startup references.
Keep the installed shell, SSH settings, and unrelated aliases intact.

Place any optional interactive startup output (such as a login greeting) before the final
`ble-attach`, keeping interactive/noninteractive guards separate from the line editor's TTY guard.
