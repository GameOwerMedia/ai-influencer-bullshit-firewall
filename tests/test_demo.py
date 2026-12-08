import subprocess
import sys

from conftest import EXAMPLES


def test_demo_output_is_reproducible(clean_env):
    r = subprocess.run([sys.executable, str(EXAMPLES / "demo.py"), "--check"], capture_output=True, text=True,
                       encoding="utf-8", env=clean_env, timeout=180)
    assert r.returncode == 0, f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
