"""Unit tests for the evidence-preservation contract (no MinIO required)."""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import main as web
from app.cleanup import (
    BucketNotFoundError,
    KeyNotFoundError,
    cleanup_key,
)
from app.preservation import (
    CaseConflictError,
    DeadlineNotFutureError,
    PreservationApplication,
    preserve_versions,
)
from app.s3 import get_s3_client
from app.store import PreservationStore, StoreError, get_store

from .fake_s3 import FakeS3

BUCKET = "videos"
KEY = "evidence-recording.mp4"
CASE = "CASE-2026-0001"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _deadline(hours: int = 24) -> dt.datetime:
    return _now() + dt.timedelta(hours=hours)


def _app(case: str = CASE, bucket: str = BUCKET, key: str = KEY,
         version_ids=None, dl=None) -> PreservationApplication:
    return PreservationApplication(
        case_number=case,
        bucket=bucket,
        key=key,
        version_ids=list(version_ids or []),
        deadline=dl if dl is not None else _deadline(),
    )


@pytest.fixture()
def s3():
    fake = FakeS3()
    fake.create_bucket(BUCKET)
    return fake


@pytest.fixture()
def store(tmp_path):
    return PreservationStore(str(tmp_path / "preservations.json"))


@pytest.fixture()
def seeded(s3):
    v1 = s3.put(BUCKET, KEY, b"take-1")
    v2 = s3.put(BUCKET, KEY, b"take-2")
    return v1, v2


def _lock_of(s3, bucket, key, vid):
    item = s3._find(bucket, key, vid)
    return item.get("lock") if item else None


# ------------------------------------------------------- registration rules
def test_first_application_deadline_must_be_future(s3, store, seeded):
    v1, _ = seeded
    with pytest.raises(DeadlineNotFutureError):
        preserve_versions(s3, store, _app(version_ids=[v1], dl=_now() - dt.timedelta(hours=1)))
    # The case number must not be burned by the rejected attempt.
    assert store.get(CASE) is None
    assert s3.put_retention_calls == []


def test_new_case_locks_every_version_and_issues_receipt(s3, store, seeded):
    v1, v2 = seeded
    dl = _deadline(48)
    result = preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))

    assert result.status == "preserved"
    assert result.failed_versions == []
    assert len(result.confirmed_versions) == 2
    assert all(r["action"] == "retention_set" for r in result.confirmed_versions)
    assert all(r["mode"] == "COMPLIANCE" for r in result.confirmed_versions)

    for vid in (v1, v2):
        lock = _lock_of(s3, BUCKET, KEY, vid)
        assert lock is not None and lock["mode"] == "COMPLIANCE"
        assert lock["until"] == dl

    # Two put calls with the exact retention payload.
    assert {c["VersionId"] for c in s3.put_retention_calls} == {v1, v2}
    assert all(c["Mode"] == "COMPLIANCE" and c["RetainUntilDate"] == dl
               for c in s3.put_retention_calls)

    receipt = result.receipt
    assert receipt is not None
    assert receipt["case_number"] == CASE
    assert receipt["deadline"] == dl.isoformat()
    assert {v["version_id"] for v in receipt["versions"]} == {v1, v2}
    # Persisted for re-fetch.
    assert store.get(CASE)["receipt"]["receipt_id"] == receipt["receipt_id"]


def test_conflicting_reuse_rejected_before_any_lock_call(s3, store, seeded):
    v1, v2 = seeded
    dl = _deadline(24)
    preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))
    calls_before = len(s3.put_retention_calls)

    conflicts = [
        _app(version_ids=[v1, v2], dl=_deadline(72)),               # other deadline
        _app(version_ids=[v1], dl=dl),                              # other version set
        _app(version_ids=[v1, v2], dl=dl, key="other.mp4"),         # other key
        _app(version_ids=[v1, v2], dl=dl, bucket="other"),          # other bucket
    ]
    expected_fields = ["deadline", "version_ids", "key", "bucket"]
    for attempt, field in zip(conflicts, expected_fields):
        with pytest.raises(CaseConflictError) as excinfo:
            preserve_versions(s3, store, attempt)
        mismatches = excinfo.value.details["mismatches"]
        assert field in mismatches, f"must name the conflicting {field}"
        assert list(mismatches) == [field], f"only {field} should mismatch"
    # Not a single additional lock call happened.
    assert len(s3.put_retention_calls) == calls_before


def test_identical_resubmission_is_idempotent_and_returns_same_receipt(s3, store, seeded):
    v1, v2 = seeded
    dl = _deadline()
    first = preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))
    calls_after_first = len(s3.put_retention_calls)

    # Same parameters, also in a different order: the version *set* is identical.
    second = preserve_versions(s3, store, _app(version_ids=[v2, v1], dl=dl))

    assert second.status == "preserved"
    assert second.receipt["receipt_id"] == first.receipt["receipt_id"]
    assert second.receipt["issued_at"] == first.receipt["issued_at"]
    # Locks already cover the deadline: nothing is rewritten.
    assert len(s3.put_retention_calls) == calls_after_first
    assert all(r["action"] == "kept_existing_retention" for r in second.confirmed_versions)


def test_equivalent_deadline_in_other_offset_is_not_a_conflict(s3, store, seeded):
    v1, _ = seeded
    dl = dt.datetime(2027, 6, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    preserve_versions(s3, store, _app(version_ids=[v1], dl=dl))
    same_instant = dl.astimezone(dt.timezone(dt.timedelta(hours=8)))  # 08:00 +08:00
    result = preserve_versions(s3, store, _app(version_ids=[v1], dl=same_instant))
    assert result.status == "preserved"


# ------------------------------------------------------- retention semantics
def test_existing_later_retention_is_kept(s3, store, seeded):
    v1, _ = seeded
    later = _deadline(72)
    s3.put(BUCKET, "other", b"x")  # noise
    item = s3._find(BUCKET, KEY, v1)
    item["lock"] = {"mode": "COMPLIANCE", "until": later}

    result = preserve_versions(s3, store, _app(version_ids=[v1], dl=_deadline(24)))

    assert result.status == "preserved"
    row = result.confirmed_versions[0]
    assert row["action"] == "kept_existing_retention"
    assert row["retain_until"] == later.isoformat()
    assert _lock_of(s3, BUCKET, KEY, v1)["until"] == later  # not shortened
    assert s3.put_retention_calls == []  # never rewritten


def test_earlier_retention_is_extended_to_deadline(s3, store, seeded):
    v1, _ = seeded
    earlier = _deadline(1)
    item = s3._find(BUCKET, KEY, v1)
    item["lock"] = {"mode": "COMPLIANCE", "until": earlier}
    dl = _deadline(24)

    result = preserve_versions(s3, store, _app(version_ids=[v1], dl=dl))

    assert result.status == "preserved"
    assert result.confirmed_versions[0]["action"] == "retention_extended"
    assert _lock_of(s3, BUCKET, KEY, v1)["until"] == dl


def test_two_cases_can_preserve_the_same_version(s3, store, seeded):
    v1, _ = seeded
    late = _deadline(72)
    early = _deadline(24)
    first = preserve_versions(s3, store, _app(case="CASE-A", version_ids=[v1], dl=late))
    second = preserve_versions(s3, store, _app(case="CASE-B", version_ids=[v1], dl=early))

    assert first.status == second.status == "preserved"
    assert first.receipt["receipt_id"] != second.receipt["receipt_id"]
    # The later retention already on the version is kept, not shortened.
    assert _lock_of(s3, BUCKET, KEY, v1)["until"] == late
    assert second.confirmed_versions[0]["action"] == "kept_existing_retention"
    assert store.get("CASE-A")["receipt"] is not None
    assert store.get("CASE-B")["receipt"] is not None


# ------------------------------------------------------- failure handling
def test_lost_put_response_is_verified_by_readback(s3, store, seeded):
    v1, _ = seeded
    # The lock is applied but the client sees an error (response lost).
    s3.put_retention_error = ("InternalError", "connection reset while responding")
    s3.put_retention_error_applies = True

    result = preserve_versions(s3, store, _app(version_ids=[v1]))

    assert result.status == "preserved"
    row = result.confirmed_versions[0]
    assert "lost" in row["note"]
    assert _lock_of(s3, BUCKET, KEY, v1) is not None
    assert result.receipt is not None


def test_failed_put_is_reported_and_remediation_resubmission_works(s3, store, seeded):
    v1, v2 = seeded
    dl = _deadline()
    s3.put_retention_error = ("InternalError", "backend exploded")
    s3.put_retention_error_applies = False  # a genuine failure: nothing applied

    first = preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))

    assert first.status == "incomplete"
    assert first.receipt is None
    assert first.confirmed_versions == []
    assert {r["reason"] for r in first.failed_versions} == {"lock_update_failed"}
    assert _lock_of(s3, BUCKET, KEY, v1) is None

    # 补办: identical re-submission after the backend recovers.
    s3.put_retention_error = None
    second = preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))
    assert second.status == "preserved"
    assert second.receipt is not None
    assert store.get(CASE)["receipt"]["receipt_id"] == second.receipt["receipt_id"]


def test_partial_failure_lists_confirmed_and_failed_and_keeps_locks(s3, store, seeded):
    v1, v2 = seeded
    real_put = s3.put_object_retention

    def fail_for_v2(**kwargs):
        if kwargs["VersionId"] == v2:
            from tests.fake_s3 import _ce
            raise _ce("AccessDenied", "denied by backend policy", status=403)
        return real_put(**kwargs)

    s3.put_object_retention = fail_for_v2  # type: ignore[assignment]

    result = preserve_versions(s3, store, _app(version_ids=[v1, v2, "ghost-version"]))

    assert result.status == "incomplete"
    assert result.receipt is None
    assert [r["version_id"] for r in result.confirmed_versions] == [v1]
    by_id = {r["version_id"]: r for r in result.failed_versions}
    assert by_id[v2]["reason"] == "lock_update_failed"
    assert "AccessDenied" in by_id[v2]["detail"]
    assert by_id["ghost-version"]["reason"] == "version_not_found"
    # The lock that did take effect stays in effect.
    assert _lock_of(s3, BUCKET, KEY, v1) is not None
    assert _lock_of(s3, BUCKET, KEY, v2) is None
    # Registration exists (without receipt) so remediation can be retried.
    assert store.get(CASE)["receipt"] is None


def test_unverifiable_version_is_reported(s3, store, seeded):
    v1, _ = seeded
    s3.get_retention_error = ("InternalError", "cannot serve retention")
    s3.head_object_error = ("InternalError", "cannot serve head either")

    result = preserve_versions(s3, store, _app(version_ids=[v1]))

    assert result.status == "incomplete"
    assert result.failed_versions[0]["reason"] == "verification_unavailable"
    # The put did go through; the lock stays even though unverifiable.
    assert _lock_of(s3, BUCKET, KEY, v1) is not None


def test_delete_marker_id_is_not_preservable(s3, store, seeded):
    v1, _ = seeded
    marker = s3.add_delete_marker(BUCKET, KEY)

    result = preserve_versions(s3, store, _app(version_ids=[v1, marker]))

    assert result.status == "incomplete"
    by_id = {r["version_id"]: r for r in result.failed_versions}
    assert by_id[marker]["reason"] == "delete_marker_not_preservable"
    assert [r["version_id"] for r in result.confirmed_versions] == [v1]


def test_unknown_bucket_and_key_raise(s3, store, seeded):
    v1, _ = seeded
    with pytest.raises(BucketNotFoundError):
        preserve_versions(s3, store, _app(bucket="ghost", version_ids=[v1]))
    with pytest.raises(KeyNotFoundError):
        preserve_versions(s3, store, _app(key="ghost.mp4", version_ids=[v1]))


# ------------------------------------------------------- deadline lifecycle
def test_resubmission_after_deadline_still_confirms_without_new_locks(s3, store, seeded):
    v1, _ = seeded
    t0 = _now()
    dl = t0 + dt.timedelta(hours=1)
    first = preserve_versions(s3, store, _app(version_ids=[v1], dl=dl), now=t0)
    calls = len(s3.put_retention_calls)

    later = t0 + dt.timedelta(hours=2)  # past the deadline
    second = preserve_versions(s3, store, _app(version_ids=[v1], dl=dl), now=later)

    assert second.status == "preserved"
    assert second.receipt["receipt_id"] == first.receipt["receipt_id"]
    assert len(s3.put_retention_calls) == calls  # no lock writes after the deadline


def test_after_deadline_missing_lock_reports_deadline_passed(s3, store, seeded):
    v1, _ = seeded
    t0 = _now()
    dl = t0 + dt.timedelta(hours=1)
    s3.put_retention_error = ("InternalError", "boom")
    s3.put_retention_error_applies = False
    first = preserve_versions(s3, store, _app(version_ids=[v1], dl=dl), now=t0)
    assert first.status == "incomplete"

    s3.put_retention_error = None
    later = t0 + dt.timedelta(hours=2)
    second = preserve_versions(s3, store, _app(version_ids=[v1], dl=dl), now=later)

    assert second.status == "incomplete"
    assert second.failed_versions[0]["reason"] == "deadline_passed"
    assert s3.put_retention_calls and all(
        c["RetainUntilDate"] == dl for c in s3.put_retention_calls
    )
    assert _lock_of(s3, BUCKET, KEY, v1) is None  # nothing written after the deadline


# ------------------------------------------------------- persistence
def test_receipt_and_registration_survive_restart(s3, store, seeded, tmp_path):
    v1, v2 = seeded
    dl = _deadline()
    first = preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))

    # Simulate a service restart: a new store instance on the same file.
    restarted = PreservationStore(str(tmp_path / "preservations.json"))
    record = restarted.get(CASE)
    assert record is not None
    assert record["receipt"]["receipt_id"] == first.receipt["receipt_id"]

    again = preserve_versions(s3, restarted, _app(version_ids=[v1, v2], dl=dl))
    assert again.status == "preserved"
    assert again.receipt["receipt_id"] == first.receipt["receipt_id"]


def test_store_rejects_corrupt_file(tmp_path):
    path = tmp_path / "preservations.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(StoreError):
        PreservationStore(str(path))


def test_register_if_absent_is_atomic(store):
    rec = {"case_number": "C", "bucket": "b", "key": "k", "version_ids": ["v"],
           "deadline": "2027-01-01T00:00:00+00:00", "registered_at": "2026-01-01T00:00:00+00:00",
           "receipt": None}
    stored, created = store.register_if_absent(rec)
    assert created is True and stored["case_number"] == "C"
    other = dict(rec, bucket="different")
    stored2, created2 = store.register_if_absent(other)
    assert created2 is False and stored2["bucket"] == "b"


# ------------------------------------------------------- cleanup interplay
def test_cleanup_after_takedown_keeps_preserved_versions_and_marker(s3, store, seeded):
    v1, v2 = seeded
    v3 = s3.put(BUCKET, KEY, b"take-3-not-preserved")
    dl = _deadline(24)
    result = preserve_versions(s3, store, _app(version_ids=[v1, v2], dl=dl))
    assert result.status == "preserved"

    marker = s3.add_delete_marker(BUCKET, KEY)  # takedown
    cleanup = cleanup_key(s3, BUCKET, KEY)

    assert cleanup.status == "retained"
    remaining = set(s3.ids(BUCKET, KEY))
    # Preserved versions and the delete marker stay; the unprotected old
    # version is reclaimed.
    assert remaining == {v1, v2, marker}
    assert v3 not in remaining
    reasons = {r["version_id"]: r["reason"] for r in cleanup.retained_versions}
    assert reasons[v1] == reasons[v2] == "object_locked"
    assert reasons[marker] == "delete_marker_retained"
    assert [v["version_id"] for v in cleanup.deleted_versions] == [v3]


# ------------------------------------------------------- HTTP layer
@pytest.fixture()
def client(s3, store):
    web.app.dependency_overrides[get_s3_client] = lambda: s3
    web.app.dependency_overrides[get_store] = lambda: store
    yield TestClient(web.app)
    web.app.dependency_overrides.clear()


def _payload(case=CASE, bucket=BUCKET, key=KEY, version_ids=("v1",), dl=None):
    return {
        "case_number": case,
        "bucket": bucket,
        "key": key,
        "version_ids": list(version_ids),
        "deadline": (dl or _deadline(24)).isoformat(),
    }


def test_api_preserve_get_and_conflict(client, s3):
    v1 = s3.put(BUCKET, KEY, b"take-1")
    v2 = s3.put(BUCKET, KEY, b"take-2")

    resp = client.post("/preservations", json=_payload(version_ids=(v1, v2)))
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "preserved"
    assert body["receipt"]["case_number"] == CASE
    assert len(body["confirmed_versions"]) == 2

    # Receipt re-fetch.
    resp = client.get(f"/preservations/{CASE}")
    assert resp.status_code == 200
    record = resp.json()
    assert record["receipt"]["receipt_id"] == body["receipt"]["receipt_id"]
    assert record["bucket"] == BUCKET and record["key"] == KEY

    # Unknown case.
    resp = client.get("/preservations/NOPE")
    assert resp.status_code == 404
    assert resp.json()["error"] == "case_not_found"

    # Conflicting reuse: rejected before touching locks.
    calls = len(s3.put_retention_calls)
    resp = client.post("/preservations", json=_payload(version_ids=(v1,)))
    assert resp.status_code == 409
    assert resp.json()["error"] == "case_conflict"
    assert "version_ids" in resp.json()["details"]["mismatches"]
    assert len(s3.put_retention_calls) == calls


def test_api_rejects_past_deadline_and_bad_input(client, s3):
    v1 = s3.put(BUCKET, KEY, b"take-1")
    past = (_now() - dt.timedelta(hours=1)).isoformat()
    resp = client.post("/preservations", json=_payload(version_ids=(v1,), dl=None) | {"deadline": past})
    assert resp.status_code == 400
    assert resp.json()["error"] == "deadline_not_future"

    # Naive (timezone-less) deadline -> 422.
    naive = "2027-01-01T00:00:00"
    resp = client.post("/preservations", json=_payload(version_ids=(v1,)) | {"deadline": naive})
    assert resp.status_code == 422

    # Empty version list / blank id -> 422.
    resp = client.post("/preservations", json=_payload(version_ids=()))
    assert resp.status_code == 422
    resp = client.post("/preservations", json=_payload(version_ids=("  ",)))
    assert resp.status_code == 422


def test_api_incomplete_flow_and_receipt_absence(client, s3):
    v1 = s3.put(BUCKET, KEY, b"take-1")
    resp = client.post("/preservations", json=_payload(version_ids=(v1, "ghost")))
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "incomplete"
    assert body["receipt"] is None
    assert [r["version_id"] for r in body["confirmed_versions"]] == [v1]
    assert body["failed_versions"][0]["reason"] == "version_not_found"

    # Registration exists but carries no receipt yet.
    record = client.get(f"/preservations/{CASE}").json()
    assert record["receipt"] is None


def test_api_unknown_bucket_and_key_return_404(client, s3):
    v1 = s3.put(BUCKET, KEY, b"take-1")
    resp = client.post("/preservations", json=_payload(bucket="ghost", version_ids=(v1,)))
    assert resp.status_code == 404
    assert resp.json()["error"] == "bucket_not_found"

    resp = client.post("/preservations", json=_payload(key="ghost.mp4", version_ids=(v1,)))
    assert resp.status_code == 404
    assert resp.json()["error"] == "key_not_found"

    # Rejected attempts must not burn the case number.
    assert client.get(f"/preservations/{CASE}").status_code == 404
