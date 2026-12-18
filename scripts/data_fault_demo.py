"""make data-demo: plant each data fault (dataplatform/fault_demo.py) and end with the line make demo ends with.

dataplatform/fault_demo.py exits 0 only when the clean build passes and every fault turned exactly the
checks tests/dataplatform/test_data_faults.CATCHES lists red, so its exit code is the verdict. On any
other exit it has already printed what went wrong, and no closing line is added.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataplatform import fault_demo  # noqa: E402
from dataplatform.faults import DATA_FAULTS  # noqa: E402
from quality.fault_table import verdict  # noqa: E402


def main() -> int:
    code = fault_demo.main([])
    if code == 0:
        print(f"\n{verdict(len(DATA_FAULTS), ok=True)}")
    return code


if __name__ == "__main__":
    sys.exit(main())
