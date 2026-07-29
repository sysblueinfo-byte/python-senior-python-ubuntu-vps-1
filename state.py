"""Small, atomic JSON checkpoint store; deliberately avoids a database."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


class CheckpointStore:
    def __init__(self, path: Path, history_size: int = 1000) -> None:
        if history_size < 1:
            raise ValueError("history_size must be at least 1")
        self.path = path
        self.history_size = history_size
        self.last_message_id = 0
        self._processed: list[int] = []
        self._deliveries: dict[str, list[str]] = {}
        self._attempts: dict[str, dict[str, dict[str, Any]]] = {}
        self.initialized = False
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            self.last_message_id = int(document.get("last_message_id", 0))
            processed = document.get("processed_message_ids", [])
            if not isinstance(processed, list):
                raise ValueError("processed_message_ids must be a list")
            self._processed = [int(value) for value in processed]
            raw_deliveries = document.get("deliveries", {})
            if not isinstance(raw_deliveries, dict) or any(not isinstance(value, list) for value in raw_deliveries.values()):
                raise ValueError("deliveries must be an object of lists")
            self._deliveries = {str(key): [str(item) for item in value] for key, value in raw_deliveries.items()}
            raw_attempts = document.get("attempts", {})
            if not isinstance(raw_attempts, dict):
                raise ValueError("attempts must be an object")
            attempts: dict[str, dict[str, dict[str, Any]]] = {}
            for key, destinations in raw_attempts.items():
                if not isinstance(destinations, dict):
                    raise ValueError("attempt message entries must be objects")
                attempts[str(key)] = {}
                for destination, evidence in destinations.items():
                    if not isinstance(evidence, dict):
                        raise ValueError("attempt destination entries must be objects")
                    attempts[str(key)][str(destination)] = {
                        "started_at": float(evidence.get("started_at", 0.0)),
                        "baseline": [
                            str(value) for value in evidence.get("baseline", [])
                            if isinstance(value, str)
                        ],
                    }
            self._attempts = attempts
            self.initialized = bool(document.get(
                "initialized",
                self.last_message_id or self._processed or self._deliveries or self._attempts,
            ))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read checkpoint {self.path}: {exc}") from exc

    def contains(self, message_id: int) -> bool:
        return message_id in self._processed

    def is_complete(self, message_id: int, destinations: tuple[str, ...]) -> bool:
        # IDs below the durable high-water mark are complete unless they have a
        # pending-delivery record. This preserves partial retries while keeping
        # duplicate protection after bounded history eviction.
        delivered = self._deliveries.get(str(message_id))
        if delivered is not None:
            return all(destination in delivered for destination in destinations)
        return message_id <= self.last_message_id or message_id in self._processed

    def mark_pending(self, message_ids: list[int]) -> None:
        """Durably record work before its first external publish attempt."""
        changed = False
        for message_id in message_ids:
            key = str(message_id)
            if key not in self._deliveries:
                self._deliveries[key] = []
                changed = True
        if message_ids and not self.initialized:
            self.initialized = True
            changed = True
        if changed:
            self._write()

    def pending_message_ids(self, destinations: tuple[str, ...]) -> tuple[int, ...]:
        """Return incomplete message IDs in deterministic Telegram order."""
        return tuple(sorted(
            int(key) for key in self._deliveries
            if not all(destination in self._deliveries[key] for destination in destinations)
        ))

    def mark_baseline(self, message_id: int) -> None:
        """Initialize a new installation without replaying the channel's full history."""
        self.last_message_id = max(self.last_message_id, int(message_id))
        self.initialized = True
        self._write()

    def mark_destination_attempted(
        self,
        message_ids: list[int],
        destination: str,
        baseline: set[str] | list[str] | tuple[str, ...],
    ) -> None:
        """Persist the external-side-effect boundary before Facebook is clicked."""
        evidence = {
            "started_at": time.time(),
            "baseline": sorted({str(value) for value in baseline}),
        }
        for message_id in message_ids:
            self._attempts.setdefault(str(message_id), {})[destination] = evidence
        self._write()

    def destination_attempt(
        self,
        message_ids: list[int],
        destination: str,
    ) -> dict[str, Any] | None:
        """Return attempt evidence only when every album member has it."""
        attempts = [
            self._attempts.get(str(message_id), {}).get(destination)
            for message_id in message_ids
        ]
        if not attempts or any(attempt is None for attempt in attempts):
            return None
        return {
            "started_at": min(float(attempt["started_at"]) for attempt in attempts if attempt),
            "baseline": sorted({
                value
                for attempt in attempts if attempt
                for value in attempt.get("baseline", [])
            }),
        }

    def clear_destination_attempt(self, message_ids: list[int], destination: str) -> None:
        changed = False
        for message_id in message_ids:
            attempts = self._attempts.get(str(message_id))
            if attempts and destination in attempts:
                del attempts[destination]
                changed = True
                if not attempts:
                    self._attempts.pop(str(message_id), None)
        if changed:
            self._write()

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
            attempts = self._attempts.get(key)
            if attempts:
                attempts.pop(destination, None)
                if not attempts:
                    self._attempts.pop(key, None)
        self._write()

    def mark_published(self, message_ids: list[int]) -> None:
        """Compatibility name for recording a completed delivery."""
        self.mark_complete(message_ids)

    def mark_complete(self, message_ids: list[int]) -> None:
        """Record completion only after all configured destinations succeeded."""
        if not message_ids:
            return
        previous_processed = set(self._processed)
        self._processed.extend(int(message_id) for message_id in message_ids)
        # ``last_message_id`` is itself a checkpoint entry.  Keep at most the
        # configured number of *additional* recent IDs so retention is bounded
        # consistently after a restart.
        self._processed = list(dict.fromkeys(self._processed))[-max(1, self.history_size - 1):]
        self.last_message_id = max(self.last_message_id, *message_ids)
        self.initialized = True
        evicted = (previous_processed | {int(message_id) for message_id in message_ids}) - set(self._processed)
        for message_id in evicted:
            self._deliveries.pop(str(message_id), None)
            self._attempts.pop(str(message_id), None)
        self._write()

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({
            "last_message_id": self.last_message_id,
            "initialized": self.initialized,
            "processed_message_ids": self._processed,
            "deliveries": self._deliveries,
            "attempts": self._attempts,
        }, ensure_ascii=False, indent=2)
        temporary_path: Path | None = None
        try:
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, prefix=f".{self.path.name}.",
                                    suffix=".tmp", delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(payload)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, self.path)
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink(missing_ok=True)
