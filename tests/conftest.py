"""Every run of this suite writes failure evidence (see quality/evidence.py).

Loaded here and not with ``-p`` so coverage is already running when the module imports.
"""

from quality.evidence import pytest_configure  # noqa: F401  (pytest calls the conftest's hook)
