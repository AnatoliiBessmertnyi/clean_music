# AGENTS.md — clean_music (Fonotakt)

## Project overview

Music library maintenance tool with a Python CLI and a Windows PySide6 GUI.
Cleans filenames, synchronizes and updates audio tags, detects exact duplicates,
and exports loudness-normalized MP3 copies for USB playback.

- **Stack:** Python >= 3.13, Mutagen, PySide6-Essentials (Windows), Rich, pytest, pytest-cov, Ruff, mypy, `uv`
- **Primary environment:** Windows (PowerShell 5.1)
- **Optional release check environment:** WSL (`scripts/check.sh`)
- **Current tasks:** `gh issue list`

## Language & communication

- Communicate with the owner in **Russian**: concise, direct, honest about errors and check limits.
- Write commit messages, GitHub Issue titles/bodies, and PR descriptions in **Russian**.
- Keep `AGENTS.md` in **English**.

## How to run & check

Use `uv run` (or `& $uv` if installed via bootstrap at `%LOCALAPPDATA%\clean_music\uv-bootstrap\bin\uv.exe`).
Set `$env:UV_PROJECT_ENVIRONMENT = "$env:LOCALAPPDATA\clean_music\.venv"` as documented in [README.md](README.md).

```powershell
# Run CLI (preview / interactive)
uv run python main.py --dry-run
uv run python main.py

# Run Windows GUI
uv run python cleanup_gui.py

# Feature checks: ruff check, ruff format --check, mypy, filesize, pytest -q
uv run python checks/run.py

# Release gate checks: same + pytest -rs with --cov-fail-under=80
uv run python checks/run.py --release

# Targeted tests while developing
uv run pytest tests/test_example.py -q

# Windows portable build
uv run python scripts/build_windows.py
```

## Data safety (non-negotiable)

- **Never** run processing on the owner's real music collection, not even with `--dry-run`.
- Use only synthetic data, test fixtures, temp directories, or a fresh copy of `baseline` from `C:\Dev\clean_music-local-fixtures` (see [docs/local-gui-acceptance.md](docs/local-gui-acceptance.md)).
- Never delete or overwrite user data without explicit owner permission.
- Never publish secrets, tokens, keys, or personal file paths/logs.

## Environment & agent rules

### Terminal commands (Windows PowerShell 5.1)

| Don't | Do | Reason |
|-------|----|--------|
| `cmd1 && cmd2` | `cmd1; cmd2` | `&&` is unsupported in PowerShell 5.1 |
| `... \| tail -20` | `... \| Select-Object -Last 20` | `tail` does not exist in PowerShell |
| `python -c "...кириллица..."` | Write a temp `.py` file, run, delete | Shell encoding can mangle Cyrillic args |
| `"gh issue create ..."` (outer quotes) | `gh issue create ...` (no outer quotes) | Outer quotes break `gh` argument parsing |
| Raw `pytest` dump on first pass | `pytest -q` (or `-v` only when debugging) | Keep output concise and readable |

### General rules

- Read relevant code, tests, and requirements before editing; report contradictions to the owner before dependent changes.
- Preserve pre-existing uncommitted user changes; never stage or commit them without permission.
- Get explicit approval before: architecture changes, major refactors, public CLI/API changes, behavior affecting user data, new dependencies, persistent CI/security config changes, or scope expansion.
- Never modify `main` directly, push to `main`, or merge without explicit owner instruction.
- Never run destructive Git commands (`reset --hard`, `clean`, `--force`, history rewrites, or deleting unrelated branches).
- Use `gh` CLI for GitHub (`gh issue`, `gh pr`, `gh repo`). Use `gh api` only when no native command exists.
- **Pre-commit Ruff:** run `ruff check --fix` and `ruff format` on the changed files **before** committing so you do not need follow-up fix commits. Do not run global `ruff check --fix .` or `ruff format .` over unrelated dirty files. Keep `unsafe-fixes = false` and `unfixable = ["T20"]` in [pyproject.toml](pyproject.toml).

## Git workflow

### Branch model

| Branch | Purpose |
|--------|---------|
| `main` | Stable releases only. Updated strictly via PR from `dev` after Qwen review. |
| `dev` | Integration branch. Features and fixes merge here via `--no-ff`. |
| `feature/issue-N-short-desc` / `fix/issue-N-short-desc` | Task branch created from `dev`. |

```text
feature/* ──no-ff──┐
fix/*     ──no-ff──┤──► dev ──PR (Qwen review)──► main
feature/* ──no-ff──┘      (owner approves merge)
```

- Clean up messy intermediate commits with `git reset --soft HEAD~N` + `git commit` (do **not** use `git rebase -i` in PowerShell).
- Use `--force-with-lease` instead of `--force` whenever force-pushing.

### Commit format & granularity

```text
<emoji> <type>: <конкретное описание на русском>
```

| Emoji | Type | When |
|-------|------|------|
| ✨ | `feat` | New functionality |
| 🐛 | `fix` | Bug fix |
| ♻️ | `refactor` | Refactoring without behavior change |
| 📝 | `docs` | Documentation |
| 🧪 | `test` | Tests |
| 🔧 | `chore` | Dependencies, config, maintenance |
| 👷 | `ci` | Check scripts, local CI |

One commit = one logical change. Keep unrelated changes in separate commits:

| What changes | Separate commit? |
|--------------|------------------|
| Config / dependencies (`pyproject.toml`, `uv.lock`) | Yes |
| Production code (`*.py`) | Yes |
| Tests (`tests/*.py`) | Yes |
| Documentation (`README.md`, `AGENTS.md`, `docs/*.md`) | Yes |

Combining code and tests is acceptable only for tiny single-file fixes that cannot be split meaningfully.

## Working on a task (`feature → dev`, no PR)

> **STOP before merge:** never run `git merge` into `dev` on your own.
> Wait for an explicit owner command («влей», «мержи», «merge»).
> Until then, stop after pushing the branch and presenting the checklist.

1. Ensure a GitHub Issue exists (create one if missing):
   ```powershell
   gh issue create --title 'тип: описание' --body 'контекст и критерии готовности'
   ```
   Link dependencies with native GitHub links when known:
   ```powershell
   gh issue edit A --add-blocked-by B
   gh issue edit A --add-blocking B
   ```
   For large multi-task initiatives, you may group issues under an Issue with label `epic` and GitHub Sub-issues, still branching tasks from `dev`.
2. Branch from current `dev`:
   ```powershell
   git checkout dev
   git checkout -b feature/issue-N-short-desc
   ```
3. Implement in atomic commits. **Before each commit**, format and lint changed Python files:
   ```powershell
   uv run ruff check --fix path/to/file.py
   uv run ruff format path/to/file.py
   ```
   Verify `git diff --cached --name-only` and `git diff --cached --check`.
4. Run the full Windows feature check suite **before** pushing:
   ```powershell
   uv run python checks/run.py
   ```
5. Push the branch:
   ```powershell
   git push -u origin feature/issue-N-short-desc
   ```
6. **Verification split:**
   - **Agent checks programmatically:** CLI runs on synthetic data, unit/integration tests, report/log verification, Qt offscreen GUI tests (see [docs/local-gui-acceptance.md](docs/local-gui-acceptance.md)).
   - **Owner checks manually (when relevant):** visual PySide6 GUI layout, UX flows, portable Windows EXE behavior.
7. **STOP** and present: Issue link, branch name, commits, check results, any skipped tests or warnings, and whether manual verification is needed. Wait for «влей» / «мержи».
8. Only after explicit owner confirmation:
   ```powershell
   git checkout dev
   git merge --no-ff feature/issue-N-short-desc -m "<emoji> <type>: <описание> (#N)"
   git push origin dev :feature/issue-N-short-desc
   git branch -d feature/issue-N-short-desc
   gh issue close N --comment "Выполнено: <краткое описание>."
   ```

### Handling a dependency discovered mid-task

1. Switch to `dev` and implement the dependency on its own branch (`feature/issue-M-dep`).
2. After owner approval, merge it into `dev` and delete its branch.
3. Return to the paused branch and run `git rebase dev`, resolving conflicts if any, then continue.

## Release (`dev → main`, PR + Qwen review)

> Initiated **only by the owner**. Never merge into `main` independently.

1. **Mandatory release gate (Windows):**
   ```powershell
   uv run python checks/run.py --release
   ```
   Requires Ruff lint/format, mypy, `checks/filesize.py` (no errors), and full `pytest` with coverage >= 80% (`--cov-fail-under=80`). Every skipped test must be explicitly justified.
2. **Optional WSL check (release only):** run `bash scripts/check.sh` in WSL when requested by the owner or when POSIX/cross-platform code changed.
3. Update [README.md](README.md) and [docs/architecture.md](docs/architecture.md) if behavior, structure, or limitations changed.
4. Open a GitHub PR from `dev` to `main` in Russian with summary, exact HEAD SHA, check results, coverage percentage, skip reasons, and known limits:
   ```powershell
   gh pr create --base main --head dev --title 'release: краткое описание' --body '...'
   ```
5. **Independent Qwen review:** pass the PR / cumulative diff `main..dev` at the exact verified HEAD SHA to Qwen (read-only). Report review findings to the owner.
6. Owner performs manual acceptance (GUI/EXE on synthetic fixtures if needed) and merges the PR on GitHub using **Create a merge commit** (do not squash, so `dev` rebases cleanly onto `origin/main` in step 7).
7. After the owner confirms merge, align `dev` with `origin/main`:
   ```powershell
   git fetch origin
   git checkout dev
   git rebase origin/main
   git push origin dev --force-with-lease
   ```

## Reference

- [README.md](README.md) — user guide, installation, limitations
- [docs/architecture.md](docs/architecture.md) — implemented architecture and open questions
- [docs/roadmap.md](docs/roadmap.md) — priorities and stage dependencies
- [docs/local-gui-acceptance.md](docs/local-gui-acceptance.md) — synthetic fixtures and Qt/PyInstaller diagnostics
- [pyproject.toml](pyproject.toml) — dependencies, Ruff, mypy, and coverage configuration
