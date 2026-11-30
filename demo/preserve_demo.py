"""End-to-end demonstration of the evidence-preservation API.

Assumes ``demo.seed`` has run. Exercises the preservation contract over HTTP
and cross-checks the object-lock state directly via S3, finishing with a
takedown + /cleanup pass that must keep the preserved versions and the delete
marker while reclaiming the unprotected old version.

    docker compose exec cleaner python -m demo.preserve_demo
    CLEANUP_API=http://127.0.0.1:8000 MINIO_ENDPOINT=http://127.0.0.1:9000 \
        python -m demo.preserve_demo
"""
from __future__ import annotations

import datetime as dt
import json
import os

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import ClientError

from .seed import ARCHIVE_KEY, BUCKET, EVIDENCE_KEY

API = os.getenv("CLEANUP_API", "http://127.0.0.1:8000")

CASE1 = "CASE-DEMO-0001"
CASE2 = "CASE-DEMO-0002"
CASE3 = "CASE-DEMO-0003"


def s3_client():
    return boto3.client(
        "s3",
        endpoint_url=os.getenv("MINIO_ENDPOINT", "http://127.0.0.1:9000"),
        aws_access_key_id=os.getenv("MINIO_ACCESS_KEY", "minioadmin"),
        aws_secret_access_key=os.getenv("MINIO_SECRET_KEY", "minioadmin"),
        region_name=os.getenv("MINIO_REGION", "us-east-1"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def show(title: str, payload) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def content_version_ids(key: str):
    listing = requests.get(
        f"{API}/buckets/{BUCKET}/keys/{key}/versions", timeout=10
    ).json()
    return [v["version_id"] for v in listing["versions"] if not v["is_delete_marker"]]


def preserve(case: str, key: str, version_ids, deadline: dt.datetime):
    return requests.post(
        f"{API}/preservations",
        json={
            "case_number": case,
            "bucket": BUCKET,
            "key": key,
            "version_ids": list(version_ids),
            "deadline": deadline.isoformat(),
        },
        timeout=30,
    )


def lock_of(s3, vid):
    head = s3.head_object(Bucket=BUCKET, Key=EVIDENCE_KEY, VersionId=vid)
    return head.get("ObjectLockMode"), head.get("ObjectLockRetainUntilDate")


def main() -> None:
    s3 = s3_client()
    now = dt.datetime.now(dt.timezone.utc)
    deadline = now + dt.timedelta(hours=24)

    print(f"API endpoint: {API}")
    print(f"bucket: {BUCKET}")

    # 0. Health + discover the seeded content versions -------------------------
    show("health", requests.get(f"{API}/health", timeout=10).json())
    ids = content_version_ids(EVIDENCE_KEY)
    assert len(ids) == 3, f"expected 3 seeded content versions, got {ids}"
    preserved_ids, free_id = ids[:2], ids[2]
    print(f"versions to preserve: {preserved_ids}; unprotected: {free_id}")

    # 1. First application: lock two versions until now+24h --------------------
    resp = preserve(CASE1, EVIDENCE_KEY, preserved_ids, deadline)
    show(f"POST /preservations {CASE1} -> HTTP {resp.status_code}", resp.json())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "preserved", body
    assert body["receipt"] is not None
    receipt_id = body["receipt"]["receipt_id"]
    assert len(body["confirmed_versions"]) == 2 and body["failed_versions"] == []

    # Cross-check the locks directly against S3.
    for vid in preserved_ids:
        mode, until = lock_of(s3, vid)
        print(f"[verify] {vid}: mode={mode} until={until}")
        assert mode == "COMPLIANCE" and until >= deadline

    # 2. Receipt re-fetch + idempotent resubmission (补办) ----------------------
    record = requests.get(f"{API}/preservations/{CASE1}", timeout=10).json()
    show(f"GET /preservations/{CASE1}", record)
    assert record["receipt"]["receipt_id"] == receipt_id

    resp = preserve(CASE1, EVIDENCE_KEY, list(reversed(preserved_ids)), deadline)
    assert resp.status_code == 200
    again = resp.json()
    assert again["status"] == "preserved"
    assert again["receipt"]["receipt_id"] == receipt_id, "resubmission must reissue the same receipt"
    assert all(v["action"] == "kept_existing_retention" for v in again["confirmed_versions"])
    print("[re-submit] identical application returned the same receipt")

    # 3. Conflicting reuse of the case number -> 409, locks untouched ----------
    resp = preserve(CASE1, EVIDENCE_KEY, preserved_ids, now + dt.timedelta(hours=72))
    show(f"POST /preservations {CASE1} other deadline -> HTTP {resp.status_code}", resp.json())
    assert resp.status_code == 409
    assert resp.json()["error"] == "case_conflict"
    assert "deadline" in resp.json()["details"]["mismatches"]

    # 4. Second case, same version, earlier deadline: later lock is kept -------
    resp = preserve(CASE2, EVIDENCE_KEY, [preserved_ids[0]], now + dt.timedelta(hours=1))
    show(f"POST /preservations {CASE2} (earlier deadline) -> HTTP {resp.status_code}", resp.json())
    assert resp.status_code == 200 and resp.json()["status"] == "preserved"
    assert resp.json()["confirmed_versions"][0]["action"] == "kept_existing_retention"
    _, until = lock_of(s3, preserved_ids[0])
    assert until >= deadline, "existing later retention must not be shortened"
    print(f"[two-cases] version keeps its later retain-until {until}")

    # 5. First application with a past deadline -> 400 --------------------------
    resp = preserve("CASE-DEMO-PAST", EVIDENCE_KEY, [free_id], now - dt.timedelta(hours=1))
    show("POST /preservations past deadline -> HTTP 400", resp.json())
    assert resp.status_code == 400
    assert resp.json()["error"] == "deadline_not_future"

    # 6. Partial failure: one real + one non-existent version id ---------------
    archive_ids = content_version_ids(ARCHIVE_KEY)
    assert len(archive_ids) == 1
    resp = preserve(CASE3, ARCHIVE_KEY, [archive_ids[0], "no-such-version-id"], deadline)
    show(f"POST /preservations {CASE3} (one bogus id) -> HTTP {resp.status_code}", resp.json())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "incomplete"
    assert body["receipt"] is None
    assert [v["version_id"] for v in body["confirmed_versions"]] == archive_ids
    assert body["failed_versions"][0]["reason"] == "version_not_found"
    record = requests.get(f"{API}/preservations/{CASE3}", timeout=10).json()
    assert record["receipt"] is None
    print("[partial] confirmed version locked, bogus id reported, no receipt")

    # 7. Takedown, then /cleanup: preserved versions + marker stay -------------
    s3.delete_object(Bucket=BUCKET, Key=EVIDENCE_KEY)
    print("\n[takedown] delete marker placed on", EVIDENCE_KEY)
    resp = requests.post(
        f"{API}/cleanup", json={"bucket": BUCKET, "key": EVIDENCE_KEY}, timeout=30
    )
    show(f"POST /cleanup {EVIDENCE_KEY} -> HTTP {resp.status_code}", resp.json())
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "retained"
    deleted_content = [v["version_id"] for v in body["deleted_versions"] if not v["is_delete_marker"]]
    assert deleted_content == [free_id], "only the unprotected old version may be reclaimed"
    retained = {v["version_id"]: v["reason"] for v in body["retained_versions"]}
    for vid in preserved_ids:
        assert retained[vid] == "object_locked"
    assert all(m["deleted"] is False for m in body["delete_markers"])

    try:
        s3.head_object(Bucket=BUCKET, Key=EVIDENCE_KEY)
        raise AssertionError("original URL must stay inaccessible")
    except ClientError as exc:
        status = int(exc.response["ResponseMetadata"]["HTTPStatusCode"])
        print(f"[takedown] original URL HTTP status after cleanup: {status} (must stay 404/405)")
        assert status in (404, 405)

    print("\nALL PRESERVATION DEMO CHECKS PASSED")


if __name__ == "__main__":
    main()
