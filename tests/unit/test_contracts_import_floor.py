"""``abt.contracts`` is the dependency floor: importing it must load no other ``abt.*`` module.

``tests/perf/test_import_time.py`` asserts the same, but the perf marker is deselected by default,
so this copy gates every PR.
"""

from __future__ import annotations

import json
import subprocess
import sys


def test_import_contracts_loads_no_other_abt_module() -> None:
    script = (
        "import json, sys; "
        "before = set(sys.modules); "
        "import abt.contracts; "
        "new = set(sys.modules) - before; "
        "print(json.dumps(sorted(m for m in new if m.startswith('abt.') and not m.startswith('abt.contracts'))))"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []
