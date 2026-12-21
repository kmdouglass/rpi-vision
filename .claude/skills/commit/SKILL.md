---
name: commit
description: Use before every git commit in rpi-vision. Checks the branch, runs ruff and the tests, and writes a Conventional Commits message. Trigger whenever you are about to commit, or the user asks to commit, push or open a pull request.
---

# Committing in rpi-vision

Every commit must pass formatting, lints and tests. Run the checks before `git commit`, never after.

## 1. Check the branch

Never commit to `main`. If you are on `main`, create a branch first, named `<type>/<short-description>` (for example
`feat/exposure-series`). If the branch already has a pull request, check that it is still open
(`gh pr view --json state`). If it has been merged, start a new branch from `origin/main` instead.

## 2. Run the checks

Run these from the repository root, in the development environment described in the README (the Nix shell, or a
virtual environment with `pip install -e '.[gui,web,test]'`). Stop at the first failure.

```sh
ruff format .
ruff check .
python -m pytest
```

- `ruff format` rewrites files in place. Review what it changed and include those changes in the commit.
- Fix lint warnings rather than silencing them. Use `# noqa` only with a comment that explains why.
- Run the tests with PyQt and Pillow installed, so the GUI and web tests run instead of being skipped. Report any
  skipped tests.
- If a check fails, fix the cause and rerun all the checks. Do not commit with failing checks, and do not use
  `--no-verify`.
- The checks still have to pass for a documentation-only change. The only exception is a branch with no
  `pyproject.toml` at its root, where there is nothing to check.

## 3. Write the commit message

Follow [Conventional Commits v1.0.0](https://www.conventionalcommits.org/en/v1.0.0/):

```
<type>[optional scope]: <description>

[optional body]

[optional footer(s)]
```

- **Types:** `feat` (new functionality), `fix` (bug fix), `docs`, `test`, `refactor`, `perf`, `build`, `ci` and
  `chore`.
- **Scope** (optional) is the part of the app, for example `feat(gui): add a crosshair` or
  `fix(picamera): handle packed raw formats`.
- **Description:** imperative mood, lowercase, no trailing period, about 72 characters or fewer.
- **Body:** explain *why*, and the optical or design reasoning when the diff doesn't make it obvious. Wrap at 72
  characters.
- **Spelling:** American English, as everywhere in the project (see `AGENTS.md`).
- **Breaking changes:** add `!` after the type or scope, and a `BREAKING CHANGE:` footer.
- Pull requests are squash-merged, so the pull request title becomes the commit on `main` and must follow the same
  format.

## 4. Commit

Stage only the files that belong to the change, then commit. In the final reply, report the results of the checks,
for example that the tests passed and how many there were.
