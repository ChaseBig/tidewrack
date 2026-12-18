"""members_by_label: the agent eval and the browser tests find each seeded member by label through it."""

from __future__ import annotations

from app.store import members_by_label, seeded_store

# The five labels seeded_store's docstring lists, written out by hand.
LABELS = {"reviewed", "blocked", "awaiting", "drawn_after_midnight", "drawn_before_midnight"}


def test_every_seeded_member_is_named_by_its_label() -> None:
    store = seeded_store()
    members = members_by_label(store)
    assert set(members) == LABELS
    assert sorted(members.values()) == sorted(store.ids())
    for label, member_id in members.items():
        record = store.get(member_id)
        assert record is not None and record.label == label
