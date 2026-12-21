# AGENTS.md

Instructions for AI coding agents working in this repository.

## Project

rpi-vision is a raw camera capture app for lab optical measurements on a Raspberry Pi 5 with the High Quality
Camera (IMX477) and a 7" touch display. See [README.md](README.md) for what it does and how to run it.

This repository is **public**. Never commit tokens, keys, personal data or machine-specific paths. Local settings,
such as the git identity and `gh` login that an agent works under, go in `.claude/settings.local.json`, which git
ignores.

## Documentation

The documentation lives in this repository: [README.md](README.md) for users, this file for agents, and `docs/` for
design notes. Do not link to private repositories or wikis, since readers of this repository cannot open them. When
your work changes something the documentation describes, update it in the same pull request.

## Development environment

Develop and test in the Nix shell defined in [`shell.nix`](shell.nix) (`nix-shell`, or direnv through
[`.envrc`](.envrc)), which provides PyQt6 and Pillow so that the GUI and web tests run too. Everything runs on the
simulated camera (`--simulate`). The Picamera2 backend can only be checked on the Raspberry Pi, which runs Raspberry
Pi OS's own Python packages, not the Nix shell. See [README.md](README.md) for both.

## Spelling

Use American English spelling everywhere: code, identifiers, comments, documentation, commit messages, pull requests
and review replies. For example, write "center", "color", "behavior" and "normalize", not "centre", "colour",
"behaviour" or "normalise". Quotations, paper titles and proper nouns keep their original spelling.

## Design

Prefer immutable data structures that are validated when they are created, such as frozen dataclasses that check
their fields in `__post_init__`, so that an invalid value cannot exist.

## Workflow

- Never commit directly to `main`. Work on a branch named `<type>/<short-description>` and open a pull request.
- Commit messages and pull request titles follow
  [Conventional Commits v1.0.0](https://www.conventionalcommits.org/en/v1.0.0/).
- Before every commit, run the checks and commit only if they all pass. The full procedure is in
  [`.claude/skills/commit/SKILL.md`](.claude/skills/commit/SKILL.md).
- Pull requests are squash-merged and their branches deleted. Before pushing to an existing branch, check whether its
  pull request is already merged (`gh pr view --json state`).
- Before asking a human to review a pull request, have it reviewed independently by an agent:
  - **Independent means a fresh context.** The reviewer sees only the diff, the repository and its review
    instructions, not the author's reasoning, so self-review in the authoring session does not count. In Claude Code,
    use the `/code-review` skill, at an effort level that matches the pull request's size and risk.
  - **Triage the findings before involving the human.** Fix the confirmed findings and rerun the checks, then post one
    pull request comment listing what was fixed and which findings were rejected, and why.
  - **The human review is the final gate.** After it, only re-check the specific changes made in response, so that
    the code a human approved is the code that merges.
