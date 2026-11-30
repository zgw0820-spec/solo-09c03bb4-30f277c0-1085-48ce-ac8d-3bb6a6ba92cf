"""Evidence preservation: lock specific content versions until a case deadline.

Business rules (see README for the full contract):

* A case number registers exactly one ``(bucket, key, version set, deadline)``
  tuple. Conflicting reuse of the case number is rejected *before* any lock
  call is made.
* The first application for a case must carry a UTC deadline in the future.
* Every listed content version gets a COMPLIANCE retention reaching at least
  the deadline; a version already locked further out keeps its later date
  ("已有更晚的保留期限继续沿用"). Two case numbers may preserve the same
  version — registrations are independent.
* A version only counts as confirmed after a read-back proves its retain-until
  covers the deadline. A lost put response ("改锁应答丢失") is never trusted
  either way: the state is re-read per version before deciding.
* The receipt is issued only when *every* listed version is confirmed. It is
  persisted with the registration, so it can be re-fetched and identical
  re-submissions (remediation / 补办) return the same receipt, even after
  service restarts.
* Locks already in effect are never rolled back when other versions fail.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple

from botocore.exceptions import BotoCoreError, ClientError

from .cleanup import KeyNotFoundError, list_versions
from .store import PreservationStore

# Status values returned in the response.
STATUS_PRESERVED = "preserved"      # every listed version confirmed locked; receipt issued
STATUS_INCOMPLETE = "incomplete"    # some versions unconfirmed; locks already set stay

# Failed-version reason vocabulary.
REASON_VERSION_NOT_FOUND = "version_not_found"
REASON_DELETE_MARKER = "delete_marker_not_preservable"
REASON_LOCK_UPDATE_FAILED = "lock_update_failed"
REASON_RETENTION_INSUFFICIENT = "retention_insufficient"
REASON_VERIFICATION_UNAVAILABLE = "verification_unavailable"
REASON_DEADLINE_PASSED = "deadline_passed"

# Confirmed-version action vocabulary.
ACTION_KEPT = "kept_existing_retention"   # existing retain-until already covers the deadline
ACTION_SET = "retention_set"              # no retention before; COMPLIANCE lock applied
ACTION_EXTENDED = "retention_extended"    # earlier retain-until extended to the deadline

MODE_COMPLIANCE = "COMPLIANCE"

_NOT_FOUND_CODES = {"NoSuchKey", "NoSuchVersion", "NotFound", "404"}
_NO_RETENTION_CODES = {"NoSuchObjectLockConfiguration", "NoSuchRetentionConfiguration"}
_SERVER_ERROR_CODES = {"InternalError", "ServiceUnavailable", "SlowDown",
                       "500", "502", "503", "504"}

# botocore's ClientError does NOT inherit from BotoCoreError; catch both.
_S3_CALL_ERRORS = (ClientError, BotoCoreError)


class PreservationError(Exception):
    """Expected preservation failures mapped to HTTP responses."""

    http_status = 400
    code = "preservation_failed"

    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class CaseConflictError(PreservationError):
    http_status = 409
    code = "case_conflict"


class CaseNotFoundError(PreservationError):
    http_status = 404
    code = "case_not_found"


class DeadlineNotFutureError(PreservationError):
    http_status = 400
    code = "deadline_not_future"


class S3ClientLike(Protocol):
    """The small boto3 surface the preserver depends on (kept narrow for testing)."""

    def list_object_versions(self, **kwargs: Any) -> Dict[str, Any]: ...
    def put_object_retention(self, **kwargs: Any) -> Dict[str, Any]: ...
    def get_object_retention(self, **kwargs: Any) -> Dict[str, Any]: ...
    def head_object(self, **kwargs: Any) -> Dict[str, Any]: ...


@dataclass
class PreservationApplication:
    """One preservation request, normalized (deadline is tz-aware UTC)."""

    case_number: str
    bucket: str
    key: str
    version_ids: List[str]
    deadline: _dt.datetime


@dataclass
class PreservationResult:
    case_number: str
    bucket: str
    key: str
    version_ids: List[str]
    deadline: str
    registered_at: str
    status: str = STATUS_INCOMPLETE
    message: str = ""
    confirmed_versions: List[Dict[str, Any]] = field(default_factory=list)
    failed_versions: List[Dict[str, Any]] = field(default_factory=list)
    receipt: Optional[Dict[str, Any]] = None


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(value: Any) -> str:
    if isinstance(value, _dt.datetime):
        return value.astimezone(_dt.timezone.utc).isoformat()
    return str(value)


def _parse_dt(text: str) -> _dt.datetime:
    parsed = _dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def _aware(value: Any) -> Optional[_dt.datetime]:
    if value is None:
        return None
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=_dt.timezone.utc)
        return value.astimezone(_dt.timezone.utc)
    return _parse_dt(str(value))


def _err_code(exc: ClientError) -> str:
    return exc.response.get("Error", {}).get("Code", "")


def _err_desc(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        code = err.get("Code", "Error")
        message = err.get("Message", "")
        return f"{code}: {message}" if message else code
    return f"{type(exc).__name__}: {exc}"


def _read_retention(
    s3: S3ClientLike, bucket: str, key: str, version_id: str
) -> Tuple[Optional[str], Optional[_dt.datetime]]:
    """Return ``(mode, retain_until)`` for one version; ``(None, None)`` if unlocked.

    Primary channel is ``get_object_retention``. Some S3-compatible backends
    cannot serve that call (observed 5xx); in that case we fall back to the
    lock metadata returned by ``head_object`` for the same version. Any other
    failure propagates so the caller can mark the version unverifiable.
    """
    try:
        resp = s3.get_object_retention(Bucket=bucket, Key=key, VersionId=version_id)
    except ClientError as exc:
        code = _err_code(exc)
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        if code in _NO_RETENTION_CODES:
            return None, None
        if code in _NOT_FOUND_CODES:
            raise
        if code in _SERVER_ERROR_CODES or (isinstance(status, int) and status >= 500):
            pass  # fall through to the HEAD probe below
        else:
            raise
    except BotoCoreError:
        # Transport-level failure (connection reset, timeout, ...): the response
        # may simply be lost. Try the HEAD probe before giving up.
        pass
    else:
        retention = resp.get("Retention", resp)
        mode = retention.get("Mode") or retention.get("RetentionMode")
        until = _aware(retention.get("RetainUntilDate"))
        return (mode, until) if until else (None, None)

    head = s3.head_object(Bucket=bucket, Key=key, VersionId=version_id)
    mode = head.get("ObjectLockMode")
    until = _aware(head.get("ObjectLockRetainUntilDate"))
    return (mode, until) if until else (None, None)


def _fail(version_id: str, reason: str, detail: str,
          current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    row: Dict[str, Any] = {"version_id": version_id, "reason": reason, "detail": detail}
    if current is not None:
        row["current_retention"] = current
    return row


def _confirmed(version_id: str, action: str, mode: Optional[str],
               until: _dt.datetime, note: Optional[str] = None) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "version_id": version_id,
        "action": action,
        "mode": mode,
        "retain_until": _iso(until),
        "verified": True,
    }
    if note:
        row["note"] = note
    return row


def _process_version(
    s3: S3ClientLike,
    app: PreservationApplication,
    version_id: str,
    content_ids: set,
    marker_ids: set,
    deadline_passed: bool,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Lock one version and verify it. Returns (confirmed_row, failed_row)."""
    bucket, key = app.bucket, app.key

    if version_id in marker_ids:
        return None, _fail(
            version_id, REASON_DELETE_MARKER,
            "version id belongs to a delete marker; only content versions can be preserved",
        )
    if version_id not in content_ids:
        return None, _fail(
            version_id, REASON_VERSION_NOT_FOUND,
            "no content version with this id exists for the registered key",
        )

    # Current state (best effort — a read failure here does not stop us from
    # trying to set the lock; the post-write read-back is what decides).
    try:
        mode, until = _read_retention(s3, bucket, key, version_id)
    except ClientError as exc:
        if _err_code(exc) in _NOT_FOUND_CODES:
            return None, _fail(
                version_id, REASON_VERSION_NOT_FOUND,
                "version disappeared between listing and lock attempt",
            )
        mode, until = None, None  # unreadable; verification below decides
    except BotoCoreError:
        mode, until = None, None

    if until is not None and until >= app.deadline:
        return _confirmed(
            version_id, ACTION_KEPT, mode, until,
            note="existing retention already covers the deadline; left untouched",
        ), None

    action = ACTION_EXTENDED if until is not None else ACTION_SET

    put_error: Optional[BaseException] = None
    if deadline_passed:
        put_error = None  # never write a retain-until that is already in the past
    else:
        try:
            s3.put_object_retention(
                Bucket=bucket,
                Key=key,
                VersionId=version_id,
                Retention={"Mode": MODE_COMPLIANCE, "RetainUntilDate": app.deadline},
            )
        except _S3_CALL_ERRORS as exc:
            # The response may be lost while the lock was still applied —
            # the read-back below is the source of truth, not this error.
            put_error = exc

    # Verification: re-read the version's retention, whatever the put outcome.
    try:
        final_mode, final_until = _read_retention(s3, bucket, key, version_id)
    except _S3_CALL_ERRORS as exc:
        return None, _fail(
            version_id, REASON_VERIFICATION_UNAVAILABLE,
            f"cannot read retention after update attempt: {_err_desc(exc)}",
        )

    current = ({"mode": final_mode, "retain_until": _iso(final_until)}
               if final_until is not None else None)

    if final_until is not None and final_until >= app.deadline:
        note = None
        if put_error is not None:
            note = ("lock update response was lost "
                    f"({_err_desc(put_error)}); confirmed by re-reading retention")
        return _confirmed(version_id, action, final_mode, final_until, note=note), None

    if deadline_passed:
        return None, _fail(
            version_id, REASON_DEADLINE_PASSED,
            "the registered deadline has passed and the version is not locked until it; "
            "locks are no longer modified",
            current=current,
        )
    if put_error is not None:
        return None, _fail(
            version_id, REASON_LOCK_UPDATE_FAILED,
            f"retention update rejected: {_err_desc(put_error)}",
            current=current,
        )
    return None, _fail(
        version_id, REASON_RETENTION_INSUFFICIENT,
        "retention update appeared to succeed but the read-back retain-until "
        "is still before the deadline",
        current=current,
    )


def _conflicts(record: Dict[str, Any], app: PreservationApplication) -> Dict[str, Any]:
    """Field-level differences between a stored registration and a new request."""
    mismatches: Dict[str, Any] = {}
    if record["bucket"] != app.bucket:
        mismatches["bucket"] = {"registered": record["bucket"], "requested": app.bucket}
    if record["key"] != app.key:
        mismatches["key"] = {"registered": record["key"], "requested": app.key}
    if set(record["version_ids"]) != set(app.version_ids):
        mismatches["version_ids"] = {
            "registered": sorted(record["version_ids"]),
            "requested": sorted(app.version_ids),
        }
    if _parse_dt(record["deadline"]) != app.deadline:
        mismatches["deadline"] = {
            "registered": record["deadline"],
            "requested": _iso(app.deadline),
        }
    return mismatches


def _build_receipt(
    record: Dict[str, Any],
    confirmed: List[Dict[str, Any]],
    now: _dt.datetime,
) -> Dict[str, Any]:
    canonical = "|".join(
        [record["case_number"], record["bucket"], record["key"],
         record["deadline"], *sorted(record["version_ids"])]
    )
    return {
        "receipt_id": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "case_number": record["case_number"],
        "bucket": record["bucket"],
        "key": record["key"],
        "version_ids": list(record["version_ids"]),
        "deadline": record["deadline"],
        "issued_at": _iso(now),
        "versions": [
            {
                "version_id": row["version_id"],
                "mode": row["mode"],
                "retain_until": row["retain_until"],
            }
            for row in confirmed
        ],
    }


def preserve_versions(
    s3: S3ClientLike,
    store: PreservationStore,
    app: PreservationApplication,
    *,
    now: Optional[_dt.datetime] = None,
) -> PreservationResult:
    """Run the full preservation contract. Raises ``PreservationError`` on bad input."""
    now = now or _utcnow()

    # 1. Register / conflict-check BEFORE any lock is modified.
    #    An already-registered case keeps its original parameters; a
    #    conflicting reuse is rejected without touching a single lock.
    entries = None
    record = store.get(app.case_number)
    if record is not None:
        mismatches = _conflicts(record, app)
        if mismatches:
            raise CaseConflictError(
                f"case '{app.case_number}' is already registered with different "
                "parameters; no lock was modified",
                details={
                    "mismatches": mismatches,
                    "registered": {
                        "bucket": record["bucket"],
                        "key": record["key"],
                        "version_ids": record["version_ids"],
                        "deadline": record["deadline"],
                        "registered_at": record["registered_at"],
                    },
                },
            )
    else:
        # First application: the deadline must be in the future, and the
        # bucket/key must really exist — a rejected attempt must not burn
        # the case number.
        if app.deadline <= now:
            raise DeadlineNotFutureError(
                f"deadline {_iso(app.deadline)} is not in the future; "
                "the first application for a case must preserve until a future UTC time",
                details={"deadline": _iso(app.deadline), "now": _iso(now)},
            )
        entries = list_versions(s3, app.bucket, app.key)  # raises bucket not found
        if not entries:
            raise KeyNotFoundError(
                f"key '{app.key}' has no versions in bucket '{app.bucket}'"
            )
        registration = {
            "case_number": app.case_number,
            "bucket": app.bucket,
            "key": app.key,
            "version_ids": list(app.version_ids),
            "deadline": _iso(app.deadline),
            "registered_at": _iso(now),
            "receipt": None,
        }
        record, created = store.register_if_absent(registration)
        if not created:
            # Lost a registration race; the stored registration wins and this
            # request must match it exactly, still before any lock call.
            mismatches = _conflicts(record, app)
            if mismatches:
                raise CaseConflictError(
                    f"case '{app.case_number}' is already registered with different "
                    "parameters; no lock was modified",
                    details={"mismatches": mismatches},
                )

    result = PreservationResult(
        case_number=app.case_number,
        bucket=app.bucket,
        key=app.key,
        version_ids=list(app.version_ids),
        deadline=record["deadline"],
        registered_at=record["registered_at"],
    )

    # 2. Snapshot the key once to classify the requested version IDs.
    if entries is None:
        entries = list_versions(s3, app.bucket, app.key)  # raises bucket not found
    if not entries:
        raise KeyNotFoundError(
            f"key '{app.key}' has no versions in bucket '{app.bucket}'"
        )
    content_ids = {e.version_id for e in entries if not e.is_delete_marker}
    marker_ids = {e.version_id for e in entries if e.is_delete_marker}

    deadline_passed = _parse_dt(record["deadline"]) <= now

    # 3. Lock + verify each requested version independently.
    for version_id in app.version_ids:
        confirmed, failed = _process_version(
            s3, app, version_id, content_ids, marker_ids, deadline_passed
        )
        if confirmed is not None:
            result.confirmed_versions.append(confirmed)
        else:
            result.failed_versions.append(failed)

    # 4. The receipt is issued only when every listed version is confirmed.
    if not result.failed_versions:
        receipt = record.get("receipt")
        if receipt is None:
            receipt = _build_receipt(record, result.confirmed_versions, now)
            record["receipt"] = receipt
            store.upsert(record)
        result.receipt = receipt
        result.status = STATUS_PRESERVED
        result.message = (
            f"all {len(result.confirmed_versions)} version(s) confirmed locked "
            f"until at least {record['deadline']}; receipt issued"
        )
    else:
        # Locks already applied stay in effect; an earlier receipt (if any)
        # remains valid and is echoed so it can still be re-fetched here.
        result.receipt = record.get("receipt")
        result.status = STATUS_INCOMPLETE
        result.message = (
            f"{len(result.confirmed_versions)} of {len(app.version_ids)} version(s) "
            "confirmed; locks already in effect were kept, failed versions list "
            "their reasons; re-submit the identical application to remediate"
        )
    return result
