"""Small, atomic JSON checkpoint store; deliberately avoids a database."""
from __future__ import annotations

import json
from pathlib import Path


class CheckpointStore:
    def __init__(self, path: Path, history_size: int = 1000) -> None:
        self.path = path
        self.history_size = history_size
        self.last_message_id = 0
        self._processed: list[int] = []
        self._deliveries: dict[str, list[str]] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            self.last_message_id = int(document.get("last_message_id", 0))
            self._processed = [int(value) for value in document.get("processed_message_ids", [])]
            raw_deliveries = document.get("deliveries", {})
            self._deliveries = {str(key): [str(item) for item in value] for key, value in raw_deliveries.items()}
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read checkpoint {self.path}: {exc}") from exc

    def contains(self, message_id: int) -> bool:
        return message_id in self._processed

    def pending_destinations(self, message_ids: list[int], destinations: tuple[str, ...]) -> tuple[str, ...]:
        """Return destinations not yet confirmed for every member of a post/album."""
        return tuple(destination for destination in destinations if not all(
            destination in self._deliveries.get(str(message_id), []) for message_id in message_ids
        ))

    def mark_destination_published(self, message_ids: list[int], destination: str) -> None:
        for message_id in message_ids:
            key = str(message_id)
            known = self._deliveries.setdefault(key, [])
            if destination not in known:
                known.append(destination)
        self._write()

    def mark_published(self, message_ids: list[int]) -> None:
        self._processed.extend(message_ids)
        self._processed = list(dict.fromkeys(self._processed))[-self.history_size:]
        self.last_message_id = max(self.last_message_id, *message_ids)
        self._write()

    def mark_complete(self, message_ids: list[int]) -> None:
        """Record completion only after all configured destinations succeeded."""
        self._processed.extend(message_ids)
        self._processed = list(dict.fromkeys(self._processed))[-self.history_size:]
        self.last_message_id = max(self.last_message_id, *message_ids)
        self._write()

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps({
            "last_message_id": self.last_message_id,
            "processed_message_ids": self._processed,
            "deliveries": self._deliveries,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)
