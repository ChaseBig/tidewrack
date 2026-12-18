"""Fixtures shared by the datagen tests."""

from __future__ import annotations

from typing import Any

import pytest

from app.store import seeded_store


@pytest.fixture(scope="session")
def seeded_samples() -> list[Any]:
    """Each of this repo's five seeded members' requisitions, as the store holds them."""
    store = seeded_store()
    payloads = []
    for member_id in store.ids():
        record = store.get(member_id)
        assert record is not None, f"the store lists {member_id} but does not hold it"
        payloads.append(record.payload)
    return payloads
