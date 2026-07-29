from pathlib import Path

import pytest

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


def test_evicted_completed_delivery_records_are_removed(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path / "state.json", history_size=2)
    store.mark_destination_published([1], "page")
    store.mark_complete([1])
    store.mark_complete([2])
    assert "1" not in store._deliveries


def test_pending_message_is_not_hidden_by_a_later_checkpoint(tmp_path: Path) -> None:
    store = CheckpointStore(tmp_path / "state.json")
    store.mark_pending([10])
    store.mark_complete([11])
    destinations = ("https://facebook.example/page",)
    assert not store.is_complete(10, destinations)
    assert store.is_complete(9, destinations)


def test_completed_delivery_is_skipped_after_restart(tmp_path: Path) -> None:
    destinations = ("https://facebook.example/page", "https://facebook.example/group")
    store = CheckpointStore(tmp_path / "state.json")
    store.mark_pending([20])
    for destination in destinations:
        store.mark_destination_published([20], destination)
    store.mark_complete([20])
    recovered = CheckpointStore(tmp_path / "state.json")
    assert recovered.is_complete(20, destinations)


def test_checkpoint_rejects_invalid_history_and_document(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="history_size"):
        CheckpointStore(tmp_path / "state.json", history_size=0)
    path = tmp_path / "broken.json"
    path.write_text('{"processed_message_ids": "not-a-list"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Cannot read checkpoint"):
        CheckpointStore(path)


def test_pending_ids_and_external_attempt_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    destination = "https://facebook.example/page"
    store = CheckpointStore(path)
    store.mark_pending([100, 101])
    store.mark_destination_attempted(
        [100, 101],
        destination,
        {"https://facebook.example/posts/before"},
    )

    recovered = CheckpointStore(path)

    assert recovered.pending_message_ids((destination,)) == (100, 101)
    attempt = recovered.destination_attempt([100, 101], destination)
    assert attempt is not None
    assert attempt["baseline"] == ["https://facebook.example/posts/before"]
    recovered.mark_destination_published([100, 101], destination)
    assert recovered.destination_attempt([100, 101], destination) is None


def test_premarked_older_message_is_not_hidden_by_later_completion(tmp_path: Path) -> None:
    destination = ("https://facebook.example/page",)
    store = CheckpointStore(tmp_path / "state.json")
    store.mark_pending([100])
    store.mark_complete([101])

    assert not store.is_complete(100, destination)


def test_new_installation_baseline_is_persisted(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = CheckpointStore(path)
    assert not store.initialized

    store.mark_baseline(500)

    recovered = CheckpointStore(path)
    assert recovered.initialized
    assert recovered.last_message_id == 500
