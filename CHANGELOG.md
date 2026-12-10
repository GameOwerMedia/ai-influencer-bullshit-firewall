# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-10

No tag or release has been made yet; 0.1.0 below was never tagged either.

### Added

- `aibf research`: a deep-research engine. A run folder stores each fetched page with its hash and date, finds copies and syndicated reprints, flags text that tries to instruct an AI, checks every quoted passage verbatim against the stored page, reports gaps and applies budgets and stop conditions. Search is agent-supplied by default; a self-hosted SearXNG instance (`AIBF_SEARXNG_URL`) is optional; no search-results page is scraped.
- `aibf gate`: an answer gate for a finished note against a research run. Gates G1 to G7 are deterministic; unsupported sentences are marked, or removed with `--strict`; the header counts every label. `--cross-exam` sends the sentences that passed to the two judges of the existing cross-examination for G8 and G9; without judges the header says "entailment not checked". `aibf check --note FILE --note-run RUN` passes a written verdict note through the gate before it is shown.
- `aibf read`: public readers (web page, feed, GitHub, Wikipedia, Wikidata, Internet Archive, Mastodon and ActivityPub, Bluesky, Hacker News, DOI, YouTube through your own yt-dlp). The Internet Archive reader and the opt-in third-party reader proxy are not verified live.
- `aibf handle`: the one-name account check on named sites, with its guardrails in code (one name, explicit acknowledgement and purpose, at most eight sites, no batch, no schedule, stop at the first block). Seventeen sites are checkable; fourteen are listed as unavailable without a login.
- MCP: the research steps, `gate_check` and `read_public` next to `check_post`. The account check, the third-party reader flag, the YouTube reader and any path or tool argument are not exposed.
- `tests/deep` (155) and `tests/reach` (705) run in the suite and in CI; `tests/test_wiring.py` covers the wiring; `python tests/deep/catch_rate.py` prints the measured catch rate of the deterministic gates.
- NOTICE credits sherlock-project/sherlock (MIT) and Panniantong/Agent-Reach (MIT) as ideas only: no code or data file was copied.

### Changed

- The answer gate shows what it did not check. A sentence with no citation, number, date, name or tag keeps the label NON-FACTUAL but its result says `checked: false` and `not checked: no citation, number, date, name or tag`; the header and the JSON summary count such sentences (`Not checked (no citation or tag): N`, `unchecked_untagged`) and, above zero, point to `--strict-untagged`. That switch (`aibf gate check`, `gate_check` over MCP as `strict_untagged`, `aibf check --note-strict-untagged`) has a help text and requires a citation or a tag on every sentence. The skill's workflow uses it and says to tag opinion and summary sentences.
- `research plan --plan`, `research results --results` and `research evidence --items` say in their help that the argument is a path to a JSON file.
- The README states what `--strict`, the `[opinion]` tag and the slash-date reading do, that without the two judges the gate compares anchors and not meaning, and the right order of the third-party reader flag (`read --allow-third-party jina web URL --via jina`). The catch-rate table has 19 more rows (30 pages, 92 sentences), added after an outside review found the shapes.
- Out-of-process and browser fetchers (yt-dlp, Scrapling and Playwright, the Lightpanda CLI) run through a per-call loopback guard proxy that applies the same address and port checks to every hop; the installer refuses symlinks and junctions and swaps the skill folder in with a rollback.
- One address policy for every fetcher: `aibf_safety` decides what may be fetched, and the contract fetcher used by the new modules delegates to it. Only ports 80 and 443 are fetched, private host names and IP literals are refused without a DNS lookup.
- `@bullshit.ai` is no longer claimed as a trademark in NOTICE and TRADEMARKS.md; it is a fictional account shown in the media.

### Fixed

- `handle check --name github --name gitlab` checked only the last name; a repeated `--name` or `--purpose` is now refused (BAD_NAME for a repeated name, PURPOSE_REFUSED for a repeated purpose, exit 2) before any request.
- robots.txt that cannot be read now has its own status, `ROBOTS_UNCHECKED` (`UPSTREAM_BROKEN` stays for other failed requests); it is read up to 512000 bytes and a rule cut in the middle of a line is dropped.
- `check_post` over MCP read an existing local file path in `url` or `text` as a screenshot or clip; it now refuses it, so no MCP tool takes a path.
- The README and SKILL.md say that the cited quote must contain the name the sentence uses.
- `read web` and `read feed` fetched the page even when robots.txt answered with a 5xx or timed out. They now follow RFC 9309: a 4xx answer (also 401 and 403) means no rules and the page is fetched; a 5xx, a timeout or no answer means the page is not fetched and the result says "could not read robots.txt, assumed disallowed" (`ROBOTS_UNCHECKED`), not that the site disallows it.
- The answer-gate header said the judges had checked the answer even when they had answered only some sentences. It now says "partially checked by the supplied judges (G8/G9): N of M sentences checked, K not checked", and "entailment not checked" when none was answered. A malformed verdicts file (unknown key, a value that is not an object, a one-judge `g9`, an unknown verdict word, a sentence id that does not exist) is refused with exit code 2.
- The contract fetcher sends a default User-Agent when the caller passes none, and a refusal raised while reading a response (the https-to-http downgrade) keeps its type and message.
- A single static pattern hit no longer decides that a repository is malware. The audit floored the level at 900 and stamped MALWARE on one category, anywhere in the repository, so a well-known downloader that documents reading browser cookies came out BULLSHIT and REJECT. Hits under test, fixture, example and docs paths are listed with file and line and weigh little. MALWARE now needs a combination (a signature-engine match, two malware-class patterns in code that runs, credential reading and an outbound send in one file, or obfuscated code in an install hook). Without one, the audit risk is capped at 35, the audit verdict is CAUTION at most and the action is READ FIRST (QUARANTINE). A file under a test, docs or example path counts as code that runs when a build hook, an entry point, a workflow or an import reaches it, and credential reading together with a send is theft in every path; the path walk keeps dot directories (`.github/x`) and does not resolve a path that leaves the repository.
- `research fetch` did not read robots.txt. It now asks `/robots.txt` once per host and command with the same policy as the readers (4xx means no rules, 5xx or no answer means nothing is fetched and the result is `ROBOTS_UNCHECKED`, a `Disallow` gives `DISALLOWED_BY_ROBOTS`), uses no fetch budget for the read and logs it. `--ignore-robots` skips it on the command line; the MCP tool has no such argument.
- `research fetch --query QID --kind primary` dropped the kind, so `research gaps` did not count the pages as primary; the kind is now passed through.
- `research fetch` sent no User-Agent, so some sites answered 403 where the readers worked; every engine fetch now sends the module's User-Agent.
- A format character inside a name (an invisible operator, a bidi control) split the name and hid its second half from the gate; every Unicode format character is now dropped before comparison.
- When a refreshed quarantine could not write its metadata, a failed chmod skipped the move that puts the previous copy back and the message was wrong; and an old copy that could not be fully deleted made every later run download again. Both are fixed.
- `quarantine --refresh` deleted the existing copy before the new one was downloaded, so a failed refresh left nothing. The new copy is built in a staging folder and swapped in only when complete; a failed refresh keeps the old copy and its metadata.
- The contract fetcher raised an unhandled error for a URL with non-ASCII characters in its path or query; they are now percent-encoded before the request.
- `research fetch` checked robots.txt only for the address it was given. A redirect to another path or host is now checked against the rules of the address it led to, a refused page is discarded, and a page that was fetched through a redirect is credited to the host that served it.
- robots.txt answers were kept per host name only, so an `http` answer (for example 404, no rules) was reused for `https` of the same host. They are kept per scheme and host.
- A long list of addresses could make unlimited requests: private addresses never reached the budget check and every new host with a `Disallow` cost one request that no counter saw. A command takes at most as many addresses as the run has fetches left, and the robots.txt reads are counted on a counter of their own that stops at the fetch budget.
- Two processes working on one run folder could undo each other: a process that read `run.json` before a robots.txt request wrote it back afterwards and rolled back the ids, the counters and a recorded stop; two creations of one folder could both succeed and the later one reset the run; a slow cluster write could drop a source that a second process had added. `run.json` is now changed only through one locked read-change-write step, `run.json` is created exclusively, and the cluster write holds the run lock from the list of sources to the write.
- A query that was recorded without its result list (a crash between the two writes) could never be repaired: the same query was answered as a duplicate and failed. The result list is written before the record, and a record without a list is filled in by the next identical query.
- Instruction-like text hidden with zero-width characters, soft hyphens or fullwidth letters was neither flagged nor withheld, yet the quote check accepted it as a citation. The scan now also reads the text the way the quote check does and maps a hit back to the stored text.
- A quote that differs only in a superscript, subscript or circled number (`1²` and `12`) was accepted as verbatim, and the two pages counted as identical text. Such characters are kept as they are.
- A quote could start or end in the middle of a word at an apostrophe or hyphen (`t panic` inside `don't panic`, `well-` inside `well-known`); it must now begin and end on a word boundary.
- Two pages that declare the same `rel=canonical` address were not joined into one cluster, and a second page of a publisher plus a copy of the first on another site counted as two independent sources in the gap report. Independence is now counted over clusters and publishers together.
- `research plan`, `results`, `evidence` and `add-text` read a pipe or a device to its end and loaded a huge file whole. They read a regular file only, at most the size cap plus one byte, and a path with a NUL is bad input (exit 2) instead of an internal error.
- `check_post` over MCP returned early for an input longer than 1024 characters before looking whether it names a file, so a long local path was read as a screenshot or clip. The refusal of a local path now holds for any length and when the lookup fails.

## [0.1.0] - 2026-12-10

First version. No tag or release has been made yet.

### Added

- Explainer video (45 s, landscape 1280x720 and vertical 1080x1920, 60 fps, with sound) in `assets/video/`, with an animated preview and links in the README ("Watch the video"). The vertical cut uses natively laid-out 9:16 versions of the how-it-works diagram and the meme grid (`assets/vertical/`), not the 16:9 graphics shrunk into the frame.
- Deep audit: the base audit patterns are folded into one category table; host-aware pipe-to-shell; more obfuscation patterns; hard-coded endpoints with raw public IPs flagged; telemetry with or without an opt-out; broad token scopes; typosquatting against `rules/popular.txt`; `code_risk` without trust signals.
- Provenance: GitHub Link-header pagination, a one-day answer cache (`AIBF_GH_CACHE_TTL`), `AIBF_NO_GH=1` to turn GitHub off, owner account, contributor count and fork parent as named signals.
- Reputation: verdicts fade over 180 days; a repeat offender gets a cheap pass unless `--full`; `--account`; `accounts scores|forgive|ban`; an `accounts` key in blocklists and a local ban list.
- Dedup: `capabilities.json`, coverage HAVE / PARTIAL / NEW in every report, `have --auto`, and `dup_of_have` as a cross-examination hard fact.
- Devin (CLI) is listed as a supported agent: skill folder in `.devin/skills/` or `~/.config/devin/skills/`, `AGENTS.md`, and an MCP config example for `.devin/mcp_config.json` (checked against the Devin documentation).
- README graphics redone in the style of the project video and animated (CSS keyframes, static under `prefers-reduced-motion`, embedded OFL font subsets, static PNG fallbacks): hero, demo, Figure 1 and the how-it-works diagram, whose labels now match the code (the deep audit reads a source archive, not a git clone). The seven separate memes are replaced by one 3x3 grid of nine memes, each answered by a verdict stamp.
- README: a signed note after the meme gallery states that the skill is free and open source (Apache 2.0) and needs no coding, states the mission and invites contributions. The README body is rewritten in a precise, technical register: problem statement, explicit assumptions and an in-scope and out-of-scope threat model, guarantees per pipeline stage, and an evaluation section that states what the 306 collected tests cover and what is not measured. Statements that the code does not support were corrected (the engine is several stdlib-only scripts, not one file; sources are downloaded as archives, not cloned; CI runs on Ubuntu only). SECURITY.md wording is aligned.
- Cross-examination (optional, `--cross-exam`): after the deterministic pipeline two judges from different model families (Anthropic, OpenAI, Google Gemini, xAI or an OpenAI-compatible local server such as Ollama or LM Studio) judge the same evidence blind, then see each other's answer once and may revise. Per-claim agreement and disagreement are reported and never averaged; the deterministic audit and a missing repository cannot be overruled by a judge. Same-family pairs are refused (exit code 2) using a model-to-family map that fails closed. Keys come from the environment only. No keys means the stage is skipped with a notice. Untrusted evidence goes in a randomly delimited block with injection scanning and flags. Host agents can act as one judge (`aibf check --cross-exam host`, `aibf cross-exam`); the MCP tool gets `cross_exam`. Offline tests with mocked providers.
- Agent-agnostic: `SKILL.md` follows the open Agent Skills format (frontmatter `name` and `description` only), new `AGENTS.md`, a stdio MCP server `aibf mcp` with one tool `check_post` (optional extra, installed from a clone: `pip install ".[mcp]"`), and a README section "Install for your agent". Descriptions say "skill for any AI agent" instead of "Claude Code skill".
- Quarantine hardening: repositories are downloaded as a source archive (GitHub: codeload tarball; Hugging Face: Hub API listing plus resolve URLs), never with `git clone`. Safe extraction rejects absolute paths and `..`, skips and records symlinks, hardlinks and special files, caps download size, total size, file count and per-file size, stops zip bombs by compression ratio, and sets the tree read-only. The analysis phase is network-free (`offline_analysis()` guard). Optional `--sandbox docker` runs the analysis in a container with `--network none --read-only --cap-drop ALL --security-opt no-new-privileges` and falls back to normal mode with a warning. README section "How quarantine works"; offline tests with synthetic malicious archives.
- New headline: the bait "Comment AI and I will DM you the link." is answered by the stamp "F*** YOU. HERE'S THE ACTUAL REPO." on the hero banner and in the README tagline. New meme meme-dm-link (uncensored answer plus the actual repo card). The purple badge now reads "comment AI to get the link | over my dead GPU". The report ends with the same stamp when the post is link-bait.
- Visual polish: meme hero banner, six drawn memes, one-link demo with flag stamps, how-it-works diagram, README with quick start, comparison and FAQ, issue and pull request templates.
- Report header line "Flags" (LINK-BAIT, NO REPO, REAL REPO FOUND, audit verdict).
- One-link pipeline: `aibf <url>` (same as `aibf check <url>`) fetches the post, the public clip, keyframes and OCR,
  extracts clues, matches GitHub, Hugging Face and optional web search, audits the best match statically and prints a
  BULLSHIT LEVEL report. Accepts pasted text, a screenshot or a saved video as fallbacks.
- Pluggable page-text backends with auto-fallback: an external command you name (`AIBF_PAGE_TEXT_CMD`), Lightpanda (CDP or CLI), Scrapling plain Fetcher,
  plain HTTP. Chosen with `--browser auto|command|lightpanda|scrapling|http`.
- Commands `clip`, `frames`, `match` and `deep-audit`.
- Curated YARA ruleset `scripts/aibf_rules/aibf.yar` with a Python mirror when `yara` is not installed.
- Screenshot fallback: when the yt-dlp download fails, is blocked or finds no video (or with `--screenshots`), the post is opened in a headless browser; a full-page screenshot and the video element every N seconds go through the same dedupe, OCR and clue path as frames. Standalone: `aibf shots <url>`.
- Opt-in stealth mode (`--stealth` or `AIBF_STEALTH=1`, off by default): Scrapling's StealthyFetcher with its Cloudflare/Turnstile handling is tried first; applies to page text and screenshots. Never used by `auto` without the flag. No logins, paywalls, cookies, sessions or CAPTCHA-solving services.
- `BLOCKED_BY_SITE` when a site blocks or needs a login, with a request for pasted text or a screenshot.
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

### Changed

- README: the Watch the video section points to the current explainer (Apache 2.0 end card; the vertical cut keeps text clear of the Reels, TikTok and Shorts interface zones and free of overlaps); install instructions no longer imply a PyPI release (`pip install .` from a clone); the only contact channels are GitHub private vulnerability reporting, Issues and Discussions, and no e-mail address is published.
- **License changed from MIT to Apache License 2.0.** The author is the sole copyright holder. `LICENSE` now carries the unmodified Apache-2.0 text, `NOTICE` names the author, and `TRADEMARKS.md` states that the name, the logo and the @bullshit.ai branding are marks of the author (Apache-2.0 section 6 grants no trademark rights). README, CITATION.cff, the plugin manifests, pyproject.toml, CONTRIBUTING.md (contributions under Apache-2.0, inbound = outbound) and the explainer video follow. Earlier releases of this unreleased cycle were published under MIT; that history is unchanged.
- README graphics: the hazard-stripe tape (hero, how-it-works) now scrolls at constant speed with a seamless loop (one pattern period per cycle, linear timing); the fictional demo influencer handle is now `@bullshit.ai`.
- BULLSHIT LEVEL now runs from 0 to 999, with every number in one module (`scripts/aibf_score.py`): bait up to 150, no repository 300 or source only inferred 50, code signals up to 500 (5 x code risk), provenance up to 150, reputation up to 149; OVERSOLD from 350, BULLSHIT from 650; malware in code floors the level at 900, a blocklisted source or account at 999. Report header, cross-examination clamp (judge spread 150, injection drop 300), prompts, docs and graphics follow. Historical note: an earlier unreleased step of this cycle used a 0 to 9999 scale with bands at 3500 and 6500; levels stored in ledgers from that step are not converted.
- **Action** next to the truth verdict: REJECT, QUARANTINE, REWRITE FOR US or ABSORB from a decision table, in `report.json` (`action`, `action_detail`), `report.md`, the MCP result and the ledger (`ledger add` validates it, `check --record` writes it). The meme grid shows an action chip under every stamp.

### Fixed and hardened

- **Fetching is guarded against internal addresses.** Every fetch of an untrusted URL (page text, comments, images, archives, API calls) resolves the host once, requires every address to be globally routable (private, loopback, link-local, 100.64.0.0/10, IPv4-mapped, NAT64 and 6to4 forms are refused), connects to the address that was checked (no second lookup, so DNS rebinding has no window) and checks every redirect hop again; proxy variables are ignored. Tools that resolve hosts themselves (yt-dlp, browsers, external commands) get the same check on the URL first; that check has a small residual window, stated in the README.
- **No code from the current directory.** Tools are found on PATH only (never the current directory or a relative PATH entry), child processes run in a neutral directory, and yt-dlp runs with `python -P`, so a hostile folder cannot plant `yt_dlp.py` or `ffmpeg.exe`.
- A repository counts as found only after its existence is confirmed (a GitHub or Hugging Face answer, or a fetched and extracted archive). Offline, a 404, a rate limit or a refused quarantine give UNVERIFIABLE with the reason, the flag `UNVERIFIED: <reason>` and the action QUARANTINE, never `REAL REPO FOUND`, LIKELY REAL or ABSORB. A post that could not be read is UNREACHABLE and has no level. New action stamps UNREACHABLE, UNVERIFIED and NOT AUDITED.
- `pip install .` ships the rule files (YARA rules, typosquatting list) as the package `aibf_rules`, and `aibf_safety` as a module; `aibf doctor` reports whether the rule files were found.
- `audit <dir>` no longer follows NTFS junctions or other reparse points.
- The page-text and screenshot backend that named one specific command-line tool is now a generic external command: `AIBF_PAGE_TEXT_CMD` (called as `<command> <url>`, prints the page text) and `AIBF_PAGE_SHOT_CMD` (called as `<command> <url> <output.png>`), with `--browser command`. The package-runner fallback (`npx`) is removed, and so are the per-second viewport captures of that backend; the demo graphic is redrawn.
- Quarantine: a tar with a file and then an entry below it is a quarantine error, not a crash; the decompressed size of gzip, bzip2 and xz archives is bounded before the member list is read.
- The MCP tool `check_post` takes `url`, `text` and `browser` only; stealth fetching (`AIBF_STEALTH=1`) and the cross-examination (`AIBF_MCP_CROSS_EXAM=1`) are switches of whoever starts the server.
- Per-agent files that the README names now exist: `.cursor/rules/aibf.mdc`, `GEMINI.md`, `.github/copilot-instructions.md`, `.mcp.json`, and an installer (`install.sh`, `install.ps1`, `aibf_install.py`) with tests. The install table says "tested" or "documented".
- CI runs on Linux (Python 3.11 and 3.13) and Windows (3.13), including the MCP tests and an install from the clone; actions are pinned to commits.
- Fixtures and the sample post use clearly fictional names. README and NOTICE state that the people in the video and images are AI-generated and the accounts shown are fictional; NOTICE lists the embedded OFL fonts.
