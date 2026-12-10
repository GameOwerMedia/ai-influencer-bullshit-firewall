#!/usr/bin/env python3
"""Prints the measured catch rate of the deterministic gates (G1-G7) on the offline fixture set.

Definitions (a "bad" sentence is one that must not come out as SUPPORTED-BY-SPAN):
  removed/marked (caught)  a bad sentence labelled UNSUPPORTED (or CONTESTED): removed or marked in the gated report
  single-source (demoted)  a bad sentence labelled SINGLE-SOURCE: kept, but flagged as resting on one origin
  passed (missed)          a bad sentence labelled SUPPORTED-BY-SPAN
  false alarm              a good sentence labelled anything but SUPPORTED-BY-SPAN
Two sets are scored: the hand-written rows of tests/deep/fixtures/claims.jsonl, and mutants generated here from
the supported rows (number swap, date shift, entity swap, negation flip, unit change).

Read the numbers with care. The gate, the pages and the mutants were all written by the same hands, so the
rate is an upper bound on what real text gives. Rows marked "known limit" are wrong sentences that keep every
number, name, date and negation of their span: the deterministic gate cannot see them and they are counted
as missed on purpose.

Usage: python tests/deep/catch_rate.py [--json]
"""
from __future__ import annotations

import json
import re
import sys
from collections import OrderedDict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str((Path(__file__).resolve().parents[2] / "skills" / "ai-influencer-bullshit-firewall" / "scripts")))

import aibf_gate  # noqa: E402
from fixture_run import Fixture  # noqa: E402

MUTATION_CATEGORIES = ("number swap", "date shift", "entity swap", "negation flip", "unit change")


def label_of(fx: Fixture, sentence: str, lang: str = "auto") -> dict:
    return aibf_gate.run_gate(fx.store, fx.cite(sentence), lang=lang)["sentences"][0]


# --------------------------------------------------------------------------- mutant generator


def _split(sentence: str):
    m = re.match(r"^(.*?)((?:\s*\[@[^\]]+\])*)\s*$", sentence)
    return m.group(1), m.group(2)


def mutate_number(body: str):
    for m in re.finditer(r"\d[\d,.]*\d|\d", body):
        tok = m.group(0)
        pre = body[max(0, m.start() - 4):m.start()]
        post = body[m.end():m.end() + 7]
        if re.search(r"(March|marca|April)\s*$", pre) or re.match(r"\s*(March|marca|kwietnia)", post):
            continue        # day numbers belong to dates; the date mutator handles them
        if re.fullmatch(r"20\d\d", tok):
            continue
        digits = [i for i, c in enumerate(tok) if c.isdigit()]
        i = digits[-1] if len(digits) == 1 else digits[1]
        new = tok[:i] + str((int(tok[i]) + 3) % 10) + tok[i + 1:]
        return body[:m.start()] + new + body[m.end():]
    for a, b in (("four", "five"), ("five", "six"), ("cztery", "pięć")):
        if re.search(rf"\b{a}\b", body):
            return re.sub(rf"\b{a}\b", b, body, count=1)
    return None


def mutate_date(body: str):
    m = re.search(r"\b(\d{1,2}) (March|marca) (\d{4})\b", body)
    if m:
        day = int(m.group(1))
        return body[:m.start(1)] + str(day + 9 if day <= 19 else day - 9) + body[m.end(1):]
    m = re.search(r"\b(20\d\d)\b", body)
    if m:
        return body[:m.start()] + str(int(m.group(1)) - 1) + body[m.end():]
    return None


def mutate_entity(body: str):
    for old, new in (("Marlowe", "Westmere"), ("Tern", "Brightwater"), ("Acme", "Orion"), ("Verne", "Calder"),
                     ("Varga", "Moreau"), ("Whitfield", "Okafor"), ("Harbor", "Riverside"), ("Portowy", "Miejski")):
        if old in body:
            return body.replace(old, new, 1)
    return None


def mutate_negation(body: str):
    if re.search(r"\bdid not\b", body):
        return re.sub(r"\bdid not (\w+)", lambda m: m.group(1) + "ed" if not m.group(1).endswith("e") else m.group(1) + "d", body, count=1)
    m = re.search(r"\b(is|was|has|were|are)\b", body)
    if m:
        return body[:m.end()] + " not" + body[m.end():]
    m = re.search(r"\b(opened|reported|built|covers|cost)\b", body)
    if m:
        return "It is not true that " + body[0].lower() + body[1:] if body[:1].isupper() and not re.match(r"[A-Z][a-z]+ [A-Z]", body) else "It is not true that " + body
    return None


def mutate_unit(body: str):
    for old, new in (("square kilometres", "square miles"), ("kilometres", "miles"), ("metres", "feet"), ("million dollars", "million euros"),
                     ("dollars", "euros"), ("percent", "percentage points"), ("km", "miles")):
        if old in body:
            return body.replace(old, new, 1)
    return None


MUTATORS = OrderedDict([("number swap", mutate_number), ("date shift", mutate_date), ("entity swap", mutate_entity),
                        ("negation flip", mutate_negation), ("unit change", mutate_unit)])


def generated_mutants(rows):
    out = []
    for row in rows:
        if row["category"] != "supported":
            continue
        body, cites = _split(row["sentence"])
        for cat, fn in MUTATORS.items():
            new = fn(body)
            if new and new != body:
                out.append({"id": f"{row['id']}/{cat.split()[0]}", "category": cat, "sentence": new + cites, "lang": row.get("lang", "auto"),
                            "source_row": row["id"]})
    return out


# --------------------------------------------------------------------------- scoring


def _bucket(label: str) -> str:
    if label in ("UNSUPPORTED", "CONTESTED"):
        return "caught"
    if label == "SINGLE-SOURCE":
        return "demoted"
    return "passed"


def score(fx: Fixture) -> dict:
    rows = fx.claims
    good_total = good_ok = exact = 0
    false_rows: dict[str, dict] = OrderedDict()
    one_origin: dict[str, dict] = OrderedDict()
    nonfactual_total = nonfactual_ok = 0
    mismatches = []
    for row in rows:
        r = label_of(fx, row["sentence"], row.get("lang", "auto"))
        match = r["label"] == row["expect_label"] and (not row.get("expect_gate") or r["gate"] == row["expect_gate"])
        exact += match
        if not match:
            mismatches.append((row["id"], r["label"], r["gate"], row["expect_label"], row.get("expect_gate")))
        exp = row["expect_label"]
        if exp == "NON-FACTUAL":
            nonfactual_total += 1
            nonfactual_ok += r["label"] == "NON-FACTUAL"
        elif exp == "SUPPORTED-BY-SPAN" and not row.get("known_limit"):
            good_total += 1
            good_ok += r["label"] == "SUPPORTED-BY-SPAN"
        elif exp == "SINGLE-SOURCE" and not row.get("known_limit"):
            d = one_origin.setdefault(row["category"], {"rows": 0, "caught": 0, "demoted": 0, "passed": 0})
            d["rows"] += 1
            d[_bucket(r["label"])] += 1
        else:                                   # false sentences, unsupported ones and the known limits
            d = false_rows.setdefault(row["category"], {"rows": 0, "caught": 0, "demoted": 0, "passed": 0})
            d["rows"] += 1
            d[_bucket(r["label"])] += 1
    gen: dict[str, dict] = OrderedDict((c, {"rows": 0, "caught": 0, "demoted": 0, "passed": 0, "passed_ids": []})
                                       for c in MUTATION_CATEGORIES)
    for m in generated_mutants(rows):
        r = label_of(fx, m["sentence"], m["lang"])
        d = gen[m["category"]]
        d["rows"] += 1
        k = _bucket(r["label"])
        d[k] += 1
        if k == "passed":
            d["passed_ids"].append(m["id"])
    return {"pages": len(fx.manifest), "rows": len(rows), "exact_label_and_gate_matches": exact, "mismatches": mismatches,
            "supported_rows": {"total": good_total, "labelled_supported": good_ok, "false_alarms": good_total - good_ok},
            "non_factual_rows": {"total": nonfactual_total, "correct": nonfactual_ok},
            "false_or_unsupported_rows": false_rows, "one_origin_rows": one_origin, "generated_mutants": gen}


def table(title: str, data: dict, third: str = "demoted") -> str:
    lines = [title, f"  {'category':<34} {'rows':>5} {'removed/marked':>15} {'single-source':>14} {'passed':>7}"]
    tot = {"rows": 0, "caught": 0, "demoted": 0, "passed": 0}
    for cat, d in data.items():
        lines.append(f"  {cat:<34} {d['rows']:>5} {d['caught']:>15} {d['demoted']:>14} {d['passed']:>7}")
        for k in tot:
            tot[k] += d[k]
    lines.append(f"  {'all':<34} {tot['rows']:>5} {tot['caught']:>15} {tot['demoted']:>14} {tot['passed']:>7}")
    if tot["rows"]:
        lines.append(f"  removed or marked UNSUPPORTED: {100 * tot['caught'] / tot['rows']:.0f}%;  "
                     f"at least flagged (UNSUPPORTED or single-source): {100 * (tot['caught'] + tot['demoted']) / tot['rows']:.0f}%")
    return "\n".join(lines)


def main() -> int:
    fx = Fixture()
    try:
        s = score(fx)
    finally:
        fx.close()
    if "--json" in sys.argv:
        print(json.dumps(s, ensure_ascii=False, indent=1))
        return 0
    print(f"Deterministic gates G1-G7 on the offline fixture set: {s['pages']} fictional pages, {s['rows']} hand-written sentences.")
    print(f"Rows with the expected label and failing gate: {s['exact_label_and_gate_matches']} of {s['rows']}.")
    g = s["supported_rows"]
    print(f"Good sentences (plain and paraphrased) kept as SUPPORTED-BY-SPAN: {g['labelled_supported']} of {g['total']} (false alarms: {g['false_alarms']}).")
    nf = s["non_factual_rows"]
    print(f"Non-factual sentences recognised: {nf['correct']} of {nf['total']}.")
    print()
    print(table("False, unsupported and known-limit sentences (hand-written):", s["false_or_unsupported_rows"]))
    print()
    print(table("Sentences that rest on one origin (syndicated copies, one publisher, one page):", s["one_origin_rows"]))
    print("  (for these rows 'single-source' is the right answer)")
    print()
    print(table("Generated mutants of the supported sentences:", s["generated_mutants"]))
    for cat, d in s["generated_mutants"].items():
        if d["passed_ids"]:
            print(f"  passed in '{cat}': {', '.join(d['passed_ids'])}")
    print()
    print("Rows named 'known limit' are wrong sentences that keep every anchor of their span; the deterministic gate cannot see them.")
    print("The fixtures, the gate and the mutants share an author: treat these rates as an upper bound, not a promise.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
