# Shared rules

AIBF belongs to a family of sister tools that each check one kind of claim and speak one result format, `bf.verdict/1`. This page records which rule files AIBF shares with the others, in which version, with which hash, and who owns what. A test (`tests/test_shared_rules_doc.py`) fails when the table below no longer matches the files.

## Rule packs

| File | Version | sha256 of the shared source | sha256 of the copy in this repository | Owner |
|---|---|---|---|---|
| `skills/ai-influencer-bullshit-firewall/scripts/aibf_rules/wrapper-signals.json` | 1 | `552aed943a8714b41273ea36c0e8c34f2b2aa6bc0469a82c46c2f23368687411` | `552aed943a8714b41273ea36c0e8c34f2b2aa6bc0469a82c46c2f23368687411` | SHBF and AIBF |
| `skills/ai-influencer-bullshit-firewall/scripts/aibf_rules/benchmarks.json` | 1 | not shared; AIBF's own | `9aa3f6d404eae622c428271bbc7e3272047cc4bf5e76567e1e9c8f386a92bc63` | AIBF |

- `wrapper-signals.json` is a **byte-for-byte copy** of the family file `wrapper-signals.v1.json`: the same bytes, so the same hash. Its `owner` field still carries an older name from before the family was renamed; that field is inside the hashed bytes and is therefore not edited. The assignment is: the pack belongs to SHBF and AIBF. It holds the signals of a wrapper around a provider API, the counter-signals, the lexicon of "our own AI" claims, the classification rule and five golden vectors. AIBF reads it in `aibf_wrapper.py`; the five golden vectors run as tests (`tests/test_wrapper.py`), and a second test compares the copy with the shared source when that source is present on the machine, else with the hash written here.
- `benchmarks.json` is only AIBF's list of benchmark names and brag phrasings, used by `aibf_hooks.extract_benchmark_claims` to find a brag in text. It decides nothing about whether a brag is true.
- A change to a shared pack is a new version of the pack made at its source, then copied here together with a new row in this table. The copy is never edited in place.

## The family block of `report.json`

`report.json` has a key `family`, built by `aibf_family.family_block` and written for the sister tools to read; the markdown report does not change.

| Field | Meaning |
|---|---|
| `schema` | `bf.verdict/1` |
| `firewall` | `aibf` |
| `version` | the AIBF version |
| `subject` | the post link without its query and fragment, or the sha256 of pasted text |
| `level`, `max` | the BULLSHIT LEVEL and 999; `level` is `null` when the post could not be read (UNREACHABLE) |
| `label` | REAL, OVERSOLD, BULLSHIT, UNVERIFIABLE or UNREACHABLE |
| `status` | OK, PARTIAL (the source could not be confirmed or the audit did not complete), SKIPPED (offline), BLOCKED_BY_SITE or UNREACHABLE |
| `parts` | the parts A to F (`bait`, `source`, `code`, `provenance`, `reputation`, `claims`) with `points`, `max` and `evidence`, plus a `floor` part when a malware finding or a blocklist hit lifted the level, so that the points add up to the level |
| `findings`, `signals`, `limits` | findings (brags, wrapper, judged claims), the signals behind them and the limits, which always include that the level is a meme scale and not a verdict |
| `action` | REJECT, QUARANTINE, REWRITE FOR US or ABSORB |

The block carries no secret and no local path. A string shaped like a key and a path of this machine are replaced before it is written.

## The sister tool SHBF

AIBF can hand a benchmark brag to the sister tool SHBF. The call is dormant: it is made only when `AIBF_SHBF` or the key `shbf` in `<home>/integrations.json` names the program, never with `--offline`, and never starts a process or touches the network otherwise. AIBF passes only the subcommands `claim` and `doctor`, with a minimal environment and its own state folder, and uses only the number of a valid `bf.verdict/1` answer of firewall `shbf`. The module is never imported. Details: README, "Claim checks (part F), the family block and the sister tool SHBF".
