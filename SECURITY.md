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
- the engine fetching a non-http(s) URL (for example `file://`) or an unbounded response;
- a reader or `research fetch` that fetches a page its host's robots.txt disallows, or fetches a page when robots.txt could not be read because of a 5xx answer or a timeout (RFC 9309: a 4xx answer means no rules, anything else unreadable means disallowed; the result is `ROBOTS_UNCHECKED`, never "the site disallows"). The only way around robots.txt is `research fetch --ignore-robots` on the command line; any way to reach it over MCP, or a reader that ignores robots.txt, is in scope;
- a fetch that reaches a private, loopback or link-local address or a port other than 80 and 443: AIBF's own fetches, and yt-dlp, Scrapling/Playwright and the Lightpanda CLI (which run through a per-call loopback guard proxy that checks every hop), must not. Two opt-in backends are documented exceptions (`LIGHTPANDA_CDP` and the external commands `AIBF_PAGE_TEXT_CMD` and `AIBF_PAGE_SHOT_CMD`, see the threat table in the README);
- a refreshed quarantine that loses the previous copy or its metadata when a step fails, or that leaves a state the next run reads as complete when it is not;
- the installer writing through a symlink or junction, outside the home or project folder it was given, or without a backup of a file it changes.

A missed pattern in the static audit is a limitation, not a vulnerability; please open a normal
issue with an inert example. So is a false alarm: a pattern hit is a signal to read, not proof of malware, and the audit says
MALWARE only for a combination of patterns.

## Reporting

Please report privately through
[GitHub security advisories](https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall/security/advisories/new).
Do not include working malware; describe the pattern or attach an inert reproduction.
You can expect a first response within 7 days.

## Contact

Contact is through GitHub only: use private vulnerability reporting (the link above) for security issues and [Issues](https://github.com/GameOwerMedia/ai-influencer-bullshit-firewall/issues) for everything else. Please do not post secrets or exploit code publicly.

## Supported versions

Only the latest release receives fixes.
