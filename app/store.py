"""Persistent registration store for preservation cases.

Registrations and issued receipts must survive service restarts, so they are
kept in a single JSON file (atomic replace on every write). A process-wide
lock serializes access; the store is intentionally simple because the
deployment model is a single API replica (see README limitations).
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import get_settings


class StoreError(Exception):
    """Raised when the on-disk store cannot be read or written."""


class PreservationStore:
    """Case-number keyed record store backed by one JSON file."""

    def __init__(self, path: str):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._cases: Dict[str, Dict[str, Any]] = {}
        if self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                # Fail closed: starting empty could silently accept a
                # conflicting re-registration of an existing case number.
                raise StoreError(
                    f"cannot load preservation store '{self._path}': {exc}"
                ) from exc
            cases = raw.get("cases")
            if not isinstance(cases, dict):
                raise StoreError(
                    f"preservation store '{self._path}' has an unexpected shape"
                )
            self._cases = cases

    # ------------------------------------------------------------------ reads
    def get(self, case_number: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            record = self._cases.get(case_number)
            return copy.deepcopy(record) if record is not None else None

    def all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(r) for r in self._cases.values()]

    # ----------------------------------------------------------------- writes
    def register_if_absent(
        self, record: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        """Atomically store a new registration.

        Returns ``(record, created)``: the stored record (the existing one when
        the case number was already registered) and whether this call created
        it. Atomicity matters because conflicting requests must be rejected
        before any lock is modified.
        """
        with self._lock:
            existing = self._cases.get(record["case_number"])
            if existing is not None:
                return copy.deepcopy(existing), False
            self._cases[record["case_number"]] = copy.deepcopy(record)
            self._flush_locked()
            return copy.deepcopy(record), True

    def upsert(self, record: Dict[str, Any]) -> None:
        with self._lock:
            self._cases[record["case_number"]] = copy.deepcopy(record)
            self._flush_locked()

    # ----------------------------------------------------------------- intern
    def _flush_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self._path.parent), prefix=".preservations-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {"cases": self._cases}, fh,
                    ensure_ascii=False, indent=2, sort_keys=True,
                )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise StoreError(
                f"cannot write preservation store '{self._path}': {exc}"
            ) from exc


@lru_cache
def get_store() -> PreservationStore:
    return PreservationStore(get_settings().store_path)
