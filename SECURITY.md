# Security policy

## Scope

This repository contains a skill for AI agents (instructions for the model) and Python scripts
that download public social media content and GitHub repositories (as source archives, without git) for a static, text-only
audit. It never executes what it downloads.

Relevant reports include:

- any way the engine could execute code from a fetched post or a quarantined repository;
- a quarantined repository that can make the audit read or report files outside the quarantine
  (for example through symlinks or path tricks);
- secrets or MCP configuration values ending up in the state directory or the output;
- the skill instructions allowing the model to log in, post, comment or message on a platform;
- prompt injection: fetched content (captions, comments, OCR text, transcripts, quarantined
  READMEs and code) is untrusted data, and the skill tells the model never to follow
  instructions found in it. A reproducible way to make the model act on such text (run a
  command, install something, change a verdict) is in scope;
- the engine fetching a non-http(s) URL (for example `file://`) or an unbounded response.

A missed pattern in the static audit is a limitation, not a vulnerability; please open a normal
issue with an inert example.

## Reporting

Please report privately through
[GitHub security advisories](https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall/security/advisories/new).
Do not include working malware; describe the pattern or attach an inert reproduction.
You can expect a first response within 7 days.

## Contact

Contact is through GitHub only: use private vulnerability reporting (the link above) for security issues and [Issues](https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall/issues) for everything else. Please do not post secrets or exploit code publicly.

## Supported versions

Only the latest release receives fixes.
