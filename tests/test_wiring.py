"""The four commands (research, gate, handle, read) as the skill runs them, offline: the gate on the real report format
of `aibf check`, a refused fetch through the shared guard, the G8/G9 hook on the existing cross-examination judges."""
import json
import subprocess
import sys

import pytest

from conftest import SCRIPT

SCRIPTS = SCRIPT.parent

PAGE = ("The Harbor Bridge in Marlowe Bay opened on 12 March 2024 after four years of building. "
        "The city council said the ferry service would continue to run during the summer months. ")
URL = "https://news.example.com/bridge"
SUPPORTED = "The Harbor Bridge in Marlowe Bay opened on 12 March 2024. [S1:e1]"
UNSUPPORTED = "The bridge carried 9,000 vehicles a day in 2025."


def aibf(args, env, cwd=None, expect=0):
    r = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, encoding="utf-8",
                       env=env, cwd=cwd, timeout=180)
    assert r.returncode == expect, f"exit {r.returncode}\nstdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    return r


@pytest.fixture
def run_dir(clean_env, tmp_path):
    """A research run with one stored source and one accepted evidence item, built only through the CLI."""
    run = tmp_path / "run"
    aibf(["research", "init", "--run", str(run), "--question", "When did the Harbor Bridge open?"], clean_env)
    (tmp_path / "page.txt").write_text(PAGE * 3, encoding="utf-8")
    aibf(["research", "add-text", "--run", str(run), "--url", URL, "--text-file", str(tmp_path / "page.txt")], clean_env)
    (tmp_path / "items.json").write_text(json.dumps([{"source": "S1", "claim": "opening date",
                                                      "span": "The Harbor Bridge in Marlowe Bay opened on 12 March 2024"}]), encoding="utf-8")
    out = json.loads(aibf(["research", "evidence", "--run", str(run), "--items", str(tmp_path / "items.json")], clean_env).stdout)
    assert out["accepted"], out
    return run


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------- research

def test_research_status_and_json_output(clean_env, run_dir):
    st = json.loads(aibf(["research", "status", "--run", str(run_dir)], clean_env).stdout)
    assert st["sources"] == 1 and st["evidence"] == 1


def test_research_rejects_a_quote_that_is_not_in_the_source(clean_env, run_dir, tmp_path):
    items = write(tmp_path, "bad.json", json.dumps([{"source": "S1", "claim": "x", "span": "the bridge opened on 1 May 1999"}]))
    r = aibf(["research", "evidence", "--run", str(run_dir), "--items", str(items)], clean_env, expect=1)
    assert json.loads(r.stdout)["rejected"]


def test_a_fetch_of_a_private_address_is_refused_by_the_shared_guard(clean_env, run_dir):
    """The default fetcher is aibf_netfetch over aibf_safety: no connection is opened, the refusal is recorded."""
    for url in ("http://127.0.0.1/admin", "http://169.254.169.254/latest/meta-data/", "http://example.com:6379/", "http://localhost/"):
        r = aibf(["research", "fetch", "--run", str(run_dir), "--url", url], clean_env, expect=1)
        assert "refused" in json.loads(r.stdout)["fetched"][0], url


def test_read_refuses_a_private_address_with_its_own_status(clean_env):
    r = aibf(["read", "web", "http://169.254.169.254/latest/meta-data/"], clean_env, expect=1)
    out = json.loads(r.stdout)
    assert out["ok"] is False and out["status"] != "OK"
    assert "REFUSED_BY_GUARD" in r.stdout


# ---------------------------------------------------------------- handle

def test_handle_needs_the_acknowledgement_and_a_purpose(clean_env):
    r = aibf(["handle", "check", "--name", "acme_fictional", "--site", "github"], clean_env, expect=2)
    assert "--purpose" in r.stderr or "required" in r.stderr
    r = aibf(["handle", "check", "--name", "acme_fictional", "--site", "github", "--purpose", "check whether the account in the post exists"],
             clean_env, expect=2)
    assert "refused" in r.stderr


def test_handle_sites_lists_the_pinned_rules_offline(clean_env):
    out = json.loads(aibf(["handle", "sites"], clean_env).stdout)
    states = [s["availability"] for s in out["sites"]]
    assert states.count("checkable") == 17 and len(states) == 31


# ---------------------------------------------------------------- gate

def test_gate_marks_by_default_and_removes_with_strict(clean_env, run_dir, tmp_path):
    rep = write(tmp_path, "r.md", SUPPORTED + "\n\n" + UNSUPPORTED + "\n")
    marked = json.loads(aibf(["gate", "check", "--run", str(run_dir), "--report", str(rep)], clean_env).stdout)
    assert marked["header"]["labels"]["UNSUPPORTED"] == 1 and marked["header"]["marked"] == 1
    assert "[UNSUPPORTED G2" in marked["gated_report"] and UNSUPPORTED in marked["gated_report"]
    assert "entailment not checked" in marked["gated_report"].lower()
    strict = json.loads(aibf(["gate", "check", "--run", str(run_dir), "--report", str(rep), "--strict"], clean_env).stdout)
    assert strict["header"]["removed"] == 1 and UNSUPPORTED not in strict["gated_report"]
    assert SUPPORTED.split(" [")[0] in strict["gated_report"]


def test_gate_exit_code_for_fail_on_unsupported_and_bad_input(clean_env, run_dir, tmp_path):
    rep = write(tmp_path, "r.md", UNSUPPORTED + "\n")
    aibf(["gate", "check", "--run", str(run_dir), "--report", str(rep), "--fail-on-unsupported"], clean_env, expect=1)
    aibf(["gate", "check", "--run", str(run_dir), "--report", str(tmp_path / "missing.md")], clean_env, expect=2)


def test_check_report_passes_the_gate_before_it_is_shown(clean_env, run_dir, tmp_path):
    """The gate on the real report format: `aibf check --note` puts the gated note, with its header, into report.md."""
    note = write(tmp_path, "note.md", SUPPORTED + "\n\n" + UNSUPPORTED + "\n")
    out = tmp_path / "check"
    r = aibf(["check", "--offline", "--no-audit", "--caption", "Acme Motion makes videos from one prompt.", "--note", str(note),
              "--note-run", str(run_dir), "--out", str(out)], clean_env)
    assert "## Verdict note (answer gate)" in r.stdout and "Answer gate: 2 sentences checked" in r.stdout
    assert "[UNSUPPORTED G2" in r.stdout and "Entailment not checked" in r.stdout
    saved = (out / "report.md").read_text(encoding="utf-8")
    assert saved == r.stdout.rstrip("\n") + "\n" or "[UNSUPPORTED G2" in saved
    rj = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert rj["answer_gate"]["header"]["labels"]["UNSUPPORTED"] == 1 and rj["answer_gate"]["mode"] == "mark"
    r = aibf(["check", "--offline", "--no-audit", "--caption", "Acme Motion makes videos from one prompt.", "--note", str(note),
              "--note-run", str(run_dir), "--note-strict", "--out", str(tmp_path / "check2")], clean_env)
    assert UNSUPPORTED not in r.stdout and "removed" in r.stdout


def test_the_note_check_shows_the_unchecked_count_and_passes_the_strict_switch(clean_env, run_dir, tmp_path):
    note = write(tmp_path, "note.md", SUPPORTED + "\n\nThe company went bankrupt.\n")
    base = ["check", "--offline", "--no-audit", "--caption", "Acme Motion makes videos from one prompt.", "--note", str(note),
            "--note-run", str(run_dir)]
    r = aibf(base + ["--out", str(tmp_path / "c1")], clean_env)
    assert "Not checked (no citation or tag): 1." in r.stdout and "--strict-untagged" in r.stdout
    rj = json.loads((tmp_path / "c1" / "report.json").read_text(encoding="utf-8"))
    assert rj["answer_gate"]["header"]["unchecked_untagged"] == 1
    r = aibf(base + ["--note-strict-untagged", "--out", str(tmp_path / "c2")], clean_env)
    assert "Not checked (no citation or tag): 0." in r.stdout and "[UNSUPPORTED G2" in r.stdout


def test_a_note_without_a_run_is_refused(clean_env, tmp_path):
    note = write(tmp_path, "note.md", UNSUPPORTED + "\n")
    r = aibf(["check", "--offline", "--no-audit", "--caption", "x y z", "--note", str(note)], clean_env, expect=1)
    assert "--note-run" in r.stderr


# ---------------------------------------------------------------- G8/G9 on the existing cross-examination


class FakeJudge:
    def __init__(self, slot, family, verdicts):
        self.slot, self.family, self.model, self.provider = slot, family, "fake-" + family, "local"
        self.verdicts, self.asked = list(verdicts), []

    def ask(self, system, user):
        self.asked.append((system, user))
        return json.dumps({"verdict": self.verdicts.pop(0), "reason": "fake"})


@pytest.fixture
def cmds(monkeypatch):
    import importlib.util
    for name in ("aibf_store", "aibf_gate", "aibf_crossexam", "aibf_cmds"):
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
            mod = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, mod)
            spec.loader.exec_module(mod)
    return sys.modules["aibf_cmds"]


def test_g9_uses_the_two_cross_examination_judges(cmds, run_dir):
    a, b = FakeJudge("A", "alpha", ["SUPPORTED"]), FakeJudge("B", "beta", ["NOT"])
    out = cmds.gate_text(str(run_dir), SUPPORTED, cross_exam=True, judges=(a, b))
    s = out["sentences"][0]
    assert s["label"] == "CONTESTED" and "G9 SUPPORTED/NOT" in s["entailment"]
    assert "checked by the supplied judges" in out["header"]["entailment"]
    # the quotation travels inside the delimited data block, never in the instructions
    system, user = a.asked[0]
    assert "BEGIN_UNTRUSTED_" in user and "Marlowe Bay opened on 12 March 2024" in user and "Marlowe Bay" not in system


def test_both_judges_saying_not_demotes_the_sentence(cmds, run_dir):
    out = cmds.gate_text(str(run_dir), SUPPORTED, cross_exam=True, strict=True,
                         judges=(FakeJudge("A", "alpha", ["NOT"]), FakeJudge("B", "beta", ["NOT"])))
    assert out["sentences"][0]["label"] == "UNSUPPORTED" and out["header"]["removed"] == 1


def test_same_family_judges_are_refused(cmds, run_dir):
    X = sys.modules["aibf_crossexam"]
    with pytest.raises(X.SameFamilyError):
        cmds.gate_text(str(run_dir), SUPPORTED, cross_exam=True,
                       judges=(FakeJudge("A", "alpha", ["SUPPORTED"]), FakeJudge("B", "alpha", ["SUPPORTED"])))


def test_without_judges_the_header_says_entailment_not_checked(cmds, run_dir):
    out = cmds.gate_text(str(run_dir), SUPPORTED, cross_exam=True, env={})
    assert out["header"]["entailment"] == "entailment not checked" and out["entailment_note"]


def test_an_unusable_judge_answer_is_an_error_not_a_pass(cmds, run_dir):
    class Mumbler(FakeJudge):
        def ask(self, system, user):
            return "I think it is fine."
    X = sys.modules["aibf_crossexam"]
    with pytest.raises(X.CrossExamError):
        cmds.gate_text(str(run_dir), SUPPORTED, cross_exam=True, judges=(Mumbler("A", "alpha", []), FakeJudge("B", "beta", ["SUPPORTED"])))


# ---------------------------------------------------------------- the README example and CI run both core sets

def test_the_readme_example_is_reproducible_and_prints_what_the_readme_shows(clean_env, tmp_path):
    from conftest import ROOT
    ex = ROOT / "examples" / "research"
    run = tmp_path / "run"
    aibf(["research", "init", "--run", str(run), "--question", "When did the Harbor Bridge open, and how long is it?"], clean_env)
    aibf(["research", "plan", "--run", str(run), "--plan", str(ex / "plan.json")], clean_env)
    aibf(["research", "add-text", "--run", str(run), "--url", "https://news.example.com/harbor-bridge",
          "--text-file", str(ex / "bridge-page.txt")], clean_env)
    aibf(["research", "evidence", "--run", str(run), "--items", str(ex / "evidence.json")], clean_env)
    aibf(["research", "gaps", "--run", str(run)], clean_env)
    out = json.loads(aibf(["gate", "check", "--run", str(run), "--report", str(ex / "note.md")], clean_env).stdout)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    shown = out["gated_report"].strip()
    assert shown in readme.replace("\r\n", "\n"), "the gated report printed in the README no longer matches the engine"


def test_ci_runs_both_core_test_sets():
    from conftest import ROOT
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "unittest discover -s tests/deep" in ci and "pytest -ra tests/reach" in ci and "tests/deep/catch_rate.py" in ci
