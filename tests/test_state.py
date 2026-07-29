from pathlib import Path

from state import CheckpointStore


def test_checkpoint_is_atomic_and_persists(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = CheckpointStore(path, history_size=3)
    store.mark_published([4, 5])
    store.mark_published([6, 7])
    recovered = CheckpointStore(path, history_size=3)
    assert recovered.last_message_id == 7
    assert recovered.contains(5) is False
    assert recovered.contains(6) is True
    assert recovered.contains(7) is True


def test_destinations_are_checkpointed_independently(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path / "state.json")
    ids = [10, 11]
    assert store.pending_destinations(ids, ("page", "group")) == ("page", "group")
    store.mark_destination_published(ids, "group")
    assert store.pending_destinations(ids, ("page", "group")) == ("page",)
    store.mark_destination_published(ids, "page")
    store.mark_complete(ids)
    recovered = CheckpointStore(tmp_path / "state.json")
    assert recovered.contains(10)
    assert recovered.pending_destinations(ids, ("page", "group")) == ()
