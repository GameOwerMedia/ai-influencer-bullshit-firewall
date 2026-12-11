# Method notes

These notes expand the [How it works](../README.md#how-it-works) section. Function names refer to
`skills/ai-influencer-bullshit-firewall/scripts/aibf.py`.

## Division of labour

The engine is deterministic and model-free. Everything it produces is a file a person can open:
text, JPEG frames, JSON. The model works only on those files and on what it looks up (GitHub,
the web). This keeps the expensive and fallible step (judgement) separate from the cheap and
repeatable one (collection), and makes every verdict traceable to a file on disk.

## Link handling (`split_urls`, `normalize`, `item_id`)

- People paste links without separators, often glued to the previous link's query string. A space
  is inserted before every `http://` or `https://` that is not already preceded by whitespace, then
  URLs are matched and deduplicated in order. Trailing `.`, `,` and `;` are stripped.
- The canonical form is `https://<host><path>/` plus the kept parameters in sorted order. The host
  loses `www.` and `m.`, except TikTok, whose yt-dlp extractor only matches `www.tiktok.com`. X media
  suffixes (`/status/<id>/video/1`, `/photo/2`) are removed so the post and its media share a key.
- Kept parameters: `v`, `t`, `list`, `img_index`, `story_fbid`, `id`, `fbid`. `img_index` is turned
  into a `focus_slide` hint and removed from the key, so the same carousel opened at different
  slides is one item.
- The item id is `<platform>-<post id>` when a post id can be read from the path (`/p/`, `/reel/`,
  `/shorts/`, `/status/`, `/video/`, `/share/r/`...) or from YouTube's `v=`, else a 10-character
  SHA-1 prefix of the canonical URL.

The canonical URL is also the ledger key, so `ledger check` finds a verdict however the link was
pasted. A test checks that normalised URLs still match a yt-dlp extractor (when yt-dlp is installed).

## Evidence collection (`fetch_one`)

| Kind | What is collected |
|---|---|
| video | metadata, public comments, 3x3 contact sheets of up to 18 evenly spaced frames, OCR frames at up to 1 fps (capped at 150 per video), transcript |
| carousel / image | metadata, public comments, every slide (largest thumbnail), OCR of every slide, contact sheets; video slides get their own OCR frames and transcript, the focus slide first, at most 10 |

- Comments are sorted with the author's own replies first, then by likes, and capped at 60.
- OCR keeps results with a confidence of at least 0.6 and drops a frame whose text is more than 85%
  similar (difflib ratio) to the previous kept frame, so a title held on screen for five seconds is
  kept once. Frames without new text are deleted; kept frames are renamed `atMMmSSs_tNNNN.jpg`.
- Transcription uses faster-whisper with voice-activity filtering, CUDA float16 when available,
  else CPU int8. A transcript already on disk is reused on `--refresh`.
- Missing tools do not stop a run: `media_notes` writes what was skipped into the item's `notes`.
- yt-dlp always runs as `yt-dlp --ignore-config --no-cookies --no-cookies-from-browser --no-exec
  --no-batch-file --no-warnings <options> -- <url>` (`ytdlp_cmd`), so no user or system yt-dlp
  config (cookies, `--exec`, netrc) applies and the URL can never be parsed as an option. Video
  downloads are capped with `--max-filesize 500M`.
- Slide and thumbnail URLs come from page metadata and are untrusted. `download` accepts only
  http(s), follows only http(s) redirects, stops at 20 MB and 60 seconds, and never leaves a
  partial file behind.

## Signals (`signals`)

Regular expressions over the concatenated caption, comments, OCR and transcript:

- **bait**: `comment|type` followed by an upper-case code word (the keyword is case-insensitive, the
  code word is not, so "comment below" does not match), "link in bio", "in your DMs", "I'll send/DM",
  "send you the", "full/free guide", "follow @x for". Extra patterns come from `config.json`.
- **github**: `github.com/<owner>/<repo>` with `.git` removed.
- **owner_repo_candidates**: bare `owner/repo` strings that are not GitHub links already, not
  domain paths and not numeric owners (dates, fractions). Up to 20; they are candidates, not facts.
- **installs**: the package after `npx`, `npm i|install`, `pip install`, `uvx`, `brew install`,
  `cargo install`, skipping flags.
- **urls**, **handles**, **hashtags** (lower-cased, deduplicated).

## Inventory (`cmd_inventory`, `cmd_have`)

`inventory` reads `<CLAUDE_CONFIG_DIR or ~/.claude>/skills/*/SKILL.md`, the plugin cache
(`plugins/cache/<marketplace>/<plugin>/<version>/skills/*/SKILL.md`), `installed_plugins.json`,
`agents/*.md`, and the MCP server names in `.claude.json`, `settings.json` and the current
directory's `.mcp.json`. For each first-level folder of each project root it records the first
README line and indexes up to 300 matching files (README, manifests, `SKILL.md`, `CLAUDE.md`,
`AGENTS.md`, `docs/*.md`, `tools/*`, `scripts/*`, plus `index_globs`) to a depth of 3, at most
20,000 characters per file and about 400,000 per project. `have` then searches skills, plugins and
agents directly and the project index case-insensitively.

## Quarantine and audit (`cmd_quarantine`, `audit_tree`)

Clone: `git -c core.symlinks=false clone -c core.symlinks=false --depth 1 --no-tags
--recurse-submodules=no`, with `GIT_LFS_SKIP_SMUDGE=1` and `GIT_TERMINAL_PROMPT=0`.

Walk: `os.walk` without following symlinked directories; `.git` is skipped; symlinked files and
directories are listed under `symlinks_not_followed` and never read. Per file:

1. binaries (by extension) are listed;
2. files over 2 MB are listed under `large_files_not_scanned` and not read (an evasion route:
   treat them as unaudited);
3. only known text extensions are read;
4. vendored code (`vendor/`, `third_party/`, `node_modules/`, `*.min.*`) is listed, not scanned;
5. a read error (on Windows, often an antivirus quarantining the file) is listed under
   `blocked_by_os_or_antivirus`;
6. every pattern is matched case-insensitively; gaps inside patterns are bounded (at most a few
   hundred characters, never across a line), so a file of repeated openers such as `urlopen(`
   cannot make the scan quadratic; `.md`, `.txt` and `.html` hits go to the `docs`
   bucket, all others to `code`; each bucket keeps the first 25 hits with file, line and 40
   characters of context on either side. `secrets_in_repo` hits carry no context: the match is
   cut to its first 4 characters plus `...[redacted]`, so a found secret is never copied into the
   report or the model's context.

The report adds install hooks from every `package.json`, the licence file, `SKILL.md` files, hook
and plugin manifests, the head commit, and the GitHub facts. It never runs anything and says so
(`"executed": false`).

## Ledger (`cmd_ledger`, `reputation`)

`ledger.jsonl` is append-only, one JSON object per line. `ledger add` normalises each `url` and
adds today's date if missing. `reputation` counts verdicts per account; `fetch` prints that count
next to each item and attaches the latest prior verdict for the same canonical URL. Damaged lines
are skipped, not fatal.

## Blocklist (`blocked`, `bans`)

An optional JSON blocklist (`AIBF_BLOCKLIST` file and/or `blocklist` in `config.json`, merged) holds owners, repository names, `owner/name` patterns and domains. `blocked(text)` takes a URL, a host/path, a `git@` remote or a bare `owner/repo`, strips `git+` and quotes, maps code hosts (github, raw and codeload, the API, GitLab, Bitbucket, container registries) to a slug and matches it. It is called before every network call: `fetch_one`, `repo`, `search` results, `quarantine`, `gh_api` and `ledger check`. A mention in a caption is not an access, so `signals` keeps the text and lists blocked names under `banned`. An unreadable file prints one warning and the config blocklist still applies; with nothing configured nothing is blocked.

## Source independence (`aibf_verify.py`)

`check` takes a claim and sources (URLs or `text_file` entries). It fetches public pages as text (loopback and private hosts refused, 3 MB cap, every URL through the blocklist gate) and does two mechanical things. First, it clusters sources into origins: same canonical URL, same publisher, wire or syndication markers with the same opening, near-duplicate or contained text, or one source that only re-reports another. Second, per source it checks that every number in the claim appears (units normalised, so 14T equals 14 trillion) and that the best two-sentence window covers the claim's content words, flagging contradiction cues in that window. Output is the number of supporting independent origins and a READ queue for anything not clearly supported; a person or the model reads each quoted window before a verdict. `selftest` runs offline.

## One-link pipeline (`aibf_trace.py`)

`check` (also the bare `aibf <url>`) chains: page text, clip, frames and OCR, clues, match, static audit, BULLSHIT LEVEL.

**Fetch backends.** Order: an external command named in `AIBF_PAGE_TEXT_CMD` (called as `<command> <url>`, prints the page text), Lightpanda (CDP when `LIGHTPANDA_CDP` is set, else its
`fetch --dump markdown`), Scrapling plain `Fetcher` with `stealthy_headers=False`, plain HTTP. Only public CLI calls;
no backend code is copied in. Walls are detected from HTTP 401/402/403/407/429/451 and from short pages with captcha,
login, paywall or unavailable wording, and reported as `BLOCKED_BY_SITE`. Nothing retries with cookies or a different identity.

**Stealth (opt-in).** `--stealth` or `AIBF_STEALTH=1` puts Scrapling's `StealthyFetcher` (with `solve_cloudflare=True`) in front of the order above. It is never part of `auto` without the flag, passes no cookies, proxy or profile, and a login or paywall page it returns is still classified as a wall. A blocked result without the flag carries a hint that the flag exists.

**Screenshots.** When the yt-dlp download fails, is blocked or finds no video, or with `--screenshots`, `capture_shots` runs a Playwright page action through Scrapling's `DynamicFetcher` (or `StealthyFetcher` with the flag), else the external screenshot command named in `AIBF_PAGE_SHOT_CMD` (one full-page image, called as `<command> <url> <output.png>`): a full-page screenshot, then, with Scrapling, the first video element, muted and autoplaying, every interval seconds (default 2) up to its duration or 60 s (cap 60 images). A page that classifies as a wall is not captured. The images use the same average-hash dedupe, OCR and clue extraction as frames.

**Frames.** Scene changes (`select='gt(scene,0.30)'`) plus a fixed interval (2 s), capped at 40 frames; near-duplicates
removed by a 64-bit average hash (Hamming distance 4 or less).

**Clues.** Regular expressions for GitHub and Hugging Face links, URLs, npm/pip/other install commands, CLI commands,
owner/repo, README-like phrases and model names, each with a score; repeated clues gain a point per extra source.
@handles are kept as `handle_search_term` only.

**Ranking.** A direct GitHub link in the post scores highest; then an exact name match, then a name that contains the
clue, then a plain search hit. Web results are capped lower than GitHub and Hugging Face results.

**Deep audit.** Extends the base audit. Categories: ransomware, trojan/dropper, spyware/RAT, password-protected archive,
obfuscation, install hooks, crypto miner, credential stealer, telemetry/phone-home, paid lock, decoy executables,
binaries without source, typosquatting (one edit away from a name in `aibf_rules/popular.txt`), plus YARA and ClamAV when installed.
The base audit's patterns are folded into the same table (exfiltration, environment harvesting, persistence, remote code,
disabled safety, agent config edits, keyloggers, miners, secrets, which are redacted). Pipe-to-shell is host-aware: a
well-known installer host is a small signal, an unknown host a larger one, a raw IP the largest. Telemetry counts less
when an opt-out exists. Broad token scopes and hard-coded endpoints (raw public IPs flagged) are listed. Matches in
documentation are kept apart from matches in code.
Trust signals: very young repository, stars far above forks, archived, no recognised licence, binaries without source.
Risk 0-100: CAUTION at 30; `code_risk` is the same sum without the trust signals. Files are read, never run.
A pattern hit is a signal to read, not proof of malware. Hits under test, fixture, example and docs paths are kept under
`<category>_in_tests` (weight 3). The audit verdict is BLOCK, and the level is floored, only for a malware finding
(`malware_reasons`): a YARA or ClamAV match, two different malware-class patterns in code that runs, credential reading
and a send in the same file (the same rule in every path), or obfuscated code in an install hook or beside download-and-run code. One category
alone is never a finding. Without a finding the category sum is capped at 35 and the action is READ FIRST.

**BULLSHIT LEVEL.** 0-999, min(999, A + B + C + D + E + F), every number in `scripts/aibf_score.py`: A bait phrasing (100,
+25 per further phrase, up to 150); B no repository or model found (300) or source only inferred from search (50);
C code signals (5 x code risk, up to 500); D provenance (young repository or owner account, stars far above forks, fork,
no push for a year, archived, no licence, single contributor, binaries without source; up to 150; GitHub answers are
paginated by the Link header, cached for a day, and skipped with `AIBF_NO_GH=1`); E reputation of the posting account
(each bad verdict weighs 1, OVERSOLD 0.5, fading linearly to 0 over 180 days; 50 points per unit, up to 149); F claim checks
(up to 150, and 0 unless the post brags about a benchmark or the code is a thin wrapper behind a claim of its own AI: each
distinct benchmark brag that only the author states is UNCHECKED and adds 25, at most 50; a brag the sister tool SHBF settled
adds round(100 x its level / 999); a thin wrapper whose marketing claims its own AI adds 80 and a wrapper with a real product
around it 50, a wrapper without such a claim nothing; `aibf_wrapper.py` with the family pack `aibf_rules/wrapper-signals.json`,
`aibf_hooks.py` with `aibf_rules/benchmarks.json`). Floors: a malware finding
in code lifts the level to at least 900, a blocklisted source or account sets it to 999. Verdicts: BULLSHIT from 650,
OVERSOLD from 350, LIKELY REAL when the repository behind a direct link or a confident match was confirmed to exist
(a GitHub or Hugging Face answer, a search hit, or a fetched and extracted archive), otherwise UNVERIFIABLE (offline, a 404,
a rate limit, a refused quarantine: the report says which; no points are added for the missing source); UNREACHABLE when the
site blocked and no text was given, with no level at all.

**Action.** Separate from the verdict, from a decision table (first match wins): blocklist, malware, already have it
(`capabilities.json` coverage HAVE), or BULLSHIT band -> REJECT; an unreadable post, a source that could not be confirmed or
audited, or no audit at all -> QUARANTINE (stamps UNREACHABLE, UNVERIFIED, NOT AUDITED); OVERSOLD band or no source ->
QUARANTINE; audit risk flags without a malware finding -> READ FIRST (QUARANTINE); unclear licence on an audited repository
or a source only inferred -> REWRITE FOR US; coverage
PARTIAL or a clean, new, confirmed source -> ABSORB. Nothing is ABSORBed that no audit has looked at.
An account with a decayed reputation score of 3 or more gets a cheap pass (page text and clues only) unless `--full`.

## Figures

The README figures (`assets/hero.svg`, `assets/demo.svg`, `assets/architecture.svg`,
`assets/how-it-works.svg` and `assets/memes/memes-grid.svg`) are generated by code in the
visual style of the project video. They are animated with CSS keyframes, stop under
`prefers-reduced-motion`, and embed WOFF subsets of Archivo, Space Grotesk and JetBrains Mono
(SIL Open Font License 1.1, texts in `assets/fonts/`). Each has a static PNG of its final frame
next to it; `assets/hero.png` is also the social preview image. The example data in them is
fictional. `assets/icon.svg` is hand-written SVG; `.claude-plugin/icon.png` is a 512x512 render of
`assets/icon.svg` taken with a headless Chromium screenshot, with all PNG metadata chunks removed.
