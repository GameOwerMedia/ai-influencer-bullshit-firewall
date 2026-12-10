"""The account-name check keeps a little process state (the 60-second rule); every test starts and ends clean.
Imported by the test modules (a conftest.py here would shadow the repository's own tests/conftest.py)."""
import pytest


@pytest.fixture(autouse=True)
def _reset_handles_process_state():
    import aibf_handles
    aibf_handles._reset_process_state_for_tests()
    yield
    aibf_handles._reset_process_state_for_tests()
