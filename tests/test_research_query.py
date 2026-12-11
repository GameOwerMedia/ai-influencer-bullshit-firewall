"""research query: the slot is taken, and the text noted, in the one locked step that checks the budget, before the search runs."""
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


def test_a_failed_search_gives_the_slot_back_and_the_text_can_be_asked_again(tmp_path):
    st = make(tmp_path, queries=1)

    def broken(text):
        raise cr.FetchError("the search instance is down")
    with pytest.raises(cr.ResearchError, match="search failed"):
        cr.Engine(st, search=broken).run_query("ferry timetable")
    assert st.meta()["counters"]["queries"] == 0 and st.meta().get("pending_queries") == {} and st.queries() == []
    assert cr.Engine(st).run_query("ferry timetable", results=HIT)["duplicate"] is False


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
