"""research query: the slot is taken, and the text noted, in the one locked step that checks the budget, before the search runs."""
import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import aibf_research as cr  # noqa: E402
import aibf_store as cs  # noqa: E402

HIT = [{"url": "https://x.example/a", "title": "t", "snippet": "s"}]


def make(tmp_path, **budgets):
    return cs.RunStore.create(tmp_path / "run", "A question?", budgets=budgets or None)


def other_process(st):
    """Another process on the same run folder: its own store object and engine."""
    return cr.Engine(cs.RunStore.open(st.root))


def test_the_last_query_slot_is_taken_before_the_search_runs(tmp_path):
    st = make(tmp_path, queries=1)
    seen = {}

    def search(text):
        seen["counter"] = st.meta()["counters"]["queries"]
        with pytest.raises(cr.BudgetExceeded):
            other_process(st).run_query("a different question", results=HIT)           # no slot left for a second search
        return HIT
    out = cr.Engine(st, search=search).run_query("ferry timetable")
    assert seen["counter"] == 1 and out["duplicate"] is False
    assert st.meta()["counters"]["queries"] == 1 and len(st.queries()) == 1


def test_the_same_text_asked_twice_at_once_runs_one_search_and_records_one_query(tmp_path):
    st = make(tmp_path)
    calls = []

    def search(text):
        calls.append(text)
        with pytest.raises(cr.ResearchError, match="another process"):
            other_process(st).run_query("  Ferry   TIMETABLE ", results=HIT)
        return HIT
    first = cr.Engine(st, search=search).run_query("ferry timetable")
    assert calls == ["ferry timetable"] and len(st.queries()) == 1 and st.meta()["counters"]["queries"] == 1
    again = other_process(st).run_query("FERRY timetable")
    assert again["duplicate"] is True and again["query"] == first["query"] and st.meta()["counters"]["queries"] == 1
    assert st.meta().get("pending_queries") == {}


def test_a_failed_search_keeps_its_slot_and_a_retry_never_frees_it(tmp_path):
    st = make(tmp_path, queries=3)

    def broken(text):
        raise cr.FetchError("the search instance is down")
    for n in range(3):
        with pytest.raises(cr.ResearchError, match="search failed"):
            cr.Engine(st, search=broken).run_query("ferry timetable")
        assert st.meta()["counters"]["queries"] == n + 1 and st.meta().get("pending_queries") == {} and st.queries() == []
    with pytest.raises(cr.BudgetExceeded):                    # the fourth attempt finds the budget spent, however it ends
        cr.Engine(st, search=broken).run_query("ferry timetable")


def test_a_mark_that_another_process_set_after_ours_expired_is_not_removed_by_us(tmp_path):
    st = make(tmp_path)
    norm = cr.normalize_query("ferry timetable")

    def search(text):
        # our claim "expired" and another process took the text over while this search was still running
        st.update_meta(lambda m: m["pending_queries"].__setitem__(norm, {"at": cr.Engine(st).clock(), "owner": "someone-else"}))
        return HIT
    cr.Engine(st, search=search).run_query("ferry timetable")
    assert st.meta()["pending_queries"][norm]["owner"] == "someone-else"
    st2 = make(tmp_path / "again")

    def broken(text):
        st2.update_meta(lambda m: m["pending_queries"].__setitem__(norm, {"at": cr.Engine(st2).clock(), "owner": "someone-else"}))
        raise cr.FetchError("down")
    with pytest.raises(cr.ResearchError):
        cr.Engine(st2, search=broken).run_query("ferry timetable")
    assert st2.meta()["pending_queries"][norm]["owner"] == "someone-else"


@pytest.mark.skipif(not hasattr(__import__("os"), "mkfifo"), reason="no named pipes on this system")
def test_a_results_file_that_was_replaced_by_a_pipe_cannot_hold_the_run_lock(tmp_path):
    import os
    st = make(tmp_path)
    eng = cr.Engine(st)
    first = eng.run_query("ferry timetable", results=HIT)
    path = st.root / "results" / f"{first['query']}.json"
    path.unlink()
    os.mkfifo(path)
    again = cr.Engine(st).run_query("ferry timetable", results=HIT)          # does not block; the record is written again
    assert again["duplicate"] is False


def test_the_store_reads_regular_files_only(tmp_path):
    st = make(tmp_path)
    (st.root / "notes.json").write_text("{}", encoding="utf-8")
    assert st.read_json("notes.json") == {}
    (st.root / "folder.json").mkdir()
    with pytest.raises(cs.StoreError):
        st.read_json("folder.json")
    with pytest.raises(cs.StoreError, match="missing"):
        st.read_json("nothing.json")


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to open a folder, so the open itself is the refusal there")
def test_a_folder_that_opens_is_refused_by_the_store_and_not_by_the_system(tmp_path):
    st = make(tmp_path)
    (st.root / "folder.json").mkdir()
    with pytest.raises(cs.StoreError, match="not a regular file"):
        st.read_json("folder.json")


def test_a_claim_left_by_a_process_that_died_does_not_block_the_text_for_ever(tmp_path):
    st = make(tmp_path)
    old = cr.Engine(st).clock() - cr.QUERY_CLAIM_SECONDS - 1
    st.update_meta(lambda m: m.__setitem__("pending_queries", {cr.normalize_query("ferry timetable"): old}))
    assert cr.Engine(st).run_query("ferry timetable", results=HIT)["duplicate"] is False


def test_a_duplicate_is_answered_without_a_slot_even_when_the_budget_is_spent(tmp_path):
    st = make(tmp_path, queries=1)
    eng = cr.Engine(st)
    eng.run_query("ferry timetable", results=HIT)
    assert eng.run_query("Ferry timetable", results=[])["duplicate"] is True
    with pytest.raises(cr.BudgetExceeded):
        eng.run_query("something else", results=HIT)
