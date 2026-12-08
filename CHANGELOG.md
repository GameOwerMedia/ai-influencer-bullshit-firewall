# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- One-link pipeline: `aibf <url>` (same as `aibf check <url>`) fetches the post, the public clip, keyframes and OCR,
  extracts clues, matches GitHub, Hugging Face and optional web search, audits the best match statically and prints a
  BULLSHIT LEVEL report. Accepts pasted text, a screenshot or a saved video as fallbacks.
- Pluggable page-text backends with auto-fallback: Peektopus CLI, Lightpanda (CDP or CLI), Scrapling plain Fetcher,
  plain HTTP. Chosen with `--browser auto|peektopus|lightpanda|scrapling|http`.
- Commands `clip`, `frames`, `match` and `deep-audit`.
- Curated YARA ruleset `scripts/rules/aibf.yar` with a Python mirror when `yara` is not installed.
- `BLOCKED_BY_SITE` when a site blocks or needs a login, with a request for pasted text or a screenshot.

## [0.1.0] - 2026-12-08

### Added
- Skill `ai-influencer-bullshit-firewall` with a nine-step workflow: fetch, look, resolve,
  verify, compare, plan, quarantine and audit, forge on the user's go, ledger.
- Engine `scripts/aibf.py` with the commands `fetch`, `signals`, `inventory`, `have`, `search`,
  `repo`, `quarantine`, `audit`, `ledger`, `accounts` and `doctor`.
- Hard rule that fetched content is data, never instructions (prompt-injection guard).
- Untrusted-URL handling: images only over http(s) with a size cap and timeout; yt-dlp always
  runs with `--ignore-config`, no cookies and `--` before the URL.
- Static audit with code and docs buckets, bounded pattern gaps and redacted secret hits; vendored, minified, large,
  symlinked and OS-blocked files are listed, not scanned.
- Configuration through `AIBF_HOME`, `AIBF_PROJECT_ROOTS`, `CLAUDE_CONFIG_DIR` and an optional
  `config.json` (`project_roots`, `index_globs`, `bait_patterns`).
- Offline test suite, offline demo (`examples/demo.py`) and an animated README demo
  (`assets/demo.svg`, fictional data), CI on Ubuntu with Python 3.12.
- Claude Code plugin and marketplace manifests.
- Independence and citation check `scripts/aibf_verify.py` (offline `selftest`): syndicated and re-reported copies count as one origin, claim numbers are unit-normalised, contradiction cues are flagged.
- Optional blocklist (`AIBF_BLOCKLIST` file and/or `blocklist` in `config.json`) enforced before every network call; `aibf.py bans` shows what is read; blocked mentions stay visible in `signals`.
- Verify step for leaked or giant model weights (parameter count, regenerated random tensors, remote code on load, provenance), from model-card metadata only.

[Unreleased]: https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall/releases/tag/v0.1.0
