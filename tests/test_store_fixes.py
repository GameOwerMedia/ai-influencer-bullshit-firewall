"""Regression tests for G3 (aibf_store.fold strips Cf) and G7 (atomic_write retry window on Windows)."""
import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"


def _load(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_g3_fold_and_normalize_query_strip_cf_characters():
    S = _load("aibf_store")
    R = _load("aibf_research")
    assert S.fold("Mo\u2062reau") == S.fold("Moreau") == "moreau"
    assert S.fold("A\u200bB\u2060C\u202aD") == "abcd"
    assert R.normalize_query("Mo\u2062reau") == "moreau"


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_g7_atomic_write_succeeds_while_windows_reader_holds_target_until_the_writer_has_retried(tmp_path, monkeypatch):
    """The reader keeps the target open until the writer has been refused twice, so the test proves the retry
    itself and does not depend on how long a fixed hold lasts on a loaded machine."""
    S = _load("aibf_store")
    target = tmp_path / "data.json"
    target.write_bytes(b"before")
    opened = threading.Event()
    retried = threading.Event()
    refusals = []
    err = []
    real_replace = os.replace

    def counting_replace(src, dst):
        try:
            real_replace(src, dst)
        except PermissionError:
            refusals.append(1)
            if len(refusals) >= 2:
                retried.set()
            raise

    monkeypatch.setattr(S.os, "replace", counting_replace)

    def reader():
        try:
            with open(target, "rb") as fh:
                opened.set()
                if not retried.wait(timeout=60.0):
                    err.append(AssertionError("the writer never retried"))
                _ = fh.read()
        except BaseException as e:
            err.append(e)
            opened.set()

    th = threading.Thread(target=reader)
    th.start()
    try:
        assert opened.wait(timeout=60.0)
        S.atomic_write(target, b"after")
    finally:
        retried.set()
        th.join(timeout=60.0)
    assert not err
    assert len(refusals) >= 2
    assert target.read_bytes() == b"after"


def test_g7_atomic_write_raises_permission_error_at_once_on_non_windows(tmp_path, monkeypatch):
    S = _load("aibf_store")
    target = tmp_path / "data.json"
    calls = []

    def fail_replace(src, dst):
        calls.append((src, dst))
        raise PermissionError("denied")

    monkeypatch.setattr(S.os, "name", "posix")
    monkeypatch.setattr(S.os, "replace", fail_replace)
    with pytest.raises(PermissionError):
        S.atomic_write(target, b"payload")
    assert len(calls) == 1
