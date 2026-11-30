"""FastAPI application: MinIO version preservation + single-key cleanup API."""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .cleanup import (
    CleanupError,
    STATUS_REJECTED,
    cleanup_key,
    list_versions,
)
from .config import get_settings
from .preservation import (
    PreservationApplication,
    PreservationError,
    CaseNotFoundError,
    preserve_versions,
)
from .s3 import get_s3_client
from .store import PreservationStore, StoreError, get_store

app = FastAPI(
    title="MinIO Evidence Preservation & Cleanup API",
    version="2.0.0",
    description=(
        "Preserves specific recording versions under COMPLIANCE object locks "
        "per case number (with persistent receipts), and deletes old versions "
        "of one MinIO/S3 key after takedown. Locked versions and delete "
        "markers survive cleanup; unprotected old versions are reclaimed."
    ),
)


class CleanupRequest(BaseModel):
    bucket: str = Field(min_length=1, description="Bucket name (versioning + object lock enabled)")
    key: str = Field(min_length=1, description="Object key to clean up")


class PreserveRequest(BaseModel):
    case_number: str = Field(
        min_length=1, max_length=128,
        description="Case number; one registration per number, conflicts are rejected",
    )
    bucket: str = Field(min_length=1, description="Bucket name (versioning + object lock enabled)")
    key: str = Field(min_length=1, description="Recording object key")
    version_ids: List[str] = Field(
        min_length=1, description="Content version IDs to preserve (delete markers not allowed)",
    )
    deadline: _dt.datetime = Field(
        description="UTC time every listed version must stay locked until (e.g. 2027-01-01T00:00:00Z)",
    )

    @field_validator("version_ids")
    @classmethod
    def _ids_not_blank(cls, value: List[str]) -> List[str]:
        if any(not v or not v.strip() for v in value):
            raise ValueError("version_ids must not contain blank entries")
        # The version set is what matters; deduplicate, keep request order.
        return list(dict.fromkeys(value))

    @field_validator("deadline")
    @classmethod
    def _deadline_must_be_utc_aware(cls, value: _dt.datetime) -> _dt.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("deadline must carry a timezone offset (UTC, e.g. ...T00:00:00Z)")
        return value.astimezone(_dt.timezone.utc)


class PreserveResponse(BaseModel):
    case_number: str
    bucket: str
    key: str
    version_ids: List[str]
    deadline: str
    registered_at: str
    status: str
    message: str
    confirmed_versions: List[Dict[str, Any]]
    failed_versions: List[Dict[str, Any]]
    receipt: Optional[Dict[str, Any]]


class CleanupResponse(BaseModel):
    bucket: str
    key: str
    status: str
    message: str
    snapshot_version_count: int
    deleted_versions: List[Dict[str, Any]]
    retained_versions: List[Dict[str, Any]]
    delete_markers: List[Dict[str, Any]]


@app.exception_handler(CleanupError)
async def cleanup_error_handler(_request, exc: CleanupError):
    return JSONResponse(
        status_code=exc.http_status,
        content={
            "status": STATUS_REJECTED,
            "error": exc.code,
            "message": exc.message,
            "details": exc.details,
        },
    )


@app.exception_handler(PreservationError)
async def preservation_error_handler(_request, exc: PreservationError):
    return JSONResponse(
        status_code=exc.http_status,
        content={
            "status": STATUS_REJECTED,
            "error": exc.code,
            "message": exc.message,
            "details": exc.details,
        },
    )


@app.exception_handler(StoreError)
async def store_error_handler(_request, exc: StoreError):
    return JSONResponse(
        status_code=500,
        content={
            "status": STATUS_REJECTED,
            "error": "store_unavailable",
            "message": str(exc),
            "details": {},
        },
    )


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/buckets/{bucket}/keys/{key:path}/versions")
def inspect_versions(bucket: str, key: str, s3=Depends(get_s3_client)):
    """Inspection helper used by the demo: list versions and delete markers."""
    entries = list_versions(s3, bucket, key)
    return {
        "bucket": bucket,
        "key": key,
        "count": len(entries),
        "latest_is_delete_marker": next((e.is_delete_marker for e in entries if e.is_latest), None),
        "versions": [
            {
                "version_id": e.version_id,
                "is_delete_marker": e.is_delete_marker,
                "is_latest": e.is_latest,
                "last_modified": e.last_modified,
                "size": e.size,
                "etag": e.etag,
            }
            for e in entries
        ],
    }


@app.post("/cleanup", response_model=CleanupResponse)
def cleanup(req: CleanupRequest, s3=Depends(get_s3_client)):
    settings = get_settings()
    result = cleanup_key(
        s3,
        req.bucket,
        req.key,
        max_versions_per_key=settings.max_versions_per_key,
    )
    return CleanupResponse(
        bucket=result.bucket,
        key=result.key,
        status=result.status,
        message=result.message,
        snapshot_version_count=result.snapshot_version_count,
        deleted_versions=result.deleted_versions,
        retained_versions=result.retained_versions,
        delete_markers=result.delete_markers,
    )


@app.post("/preservations", response_model=PreserveResponse)
def preserve(
    req: PreserveRequest,
    s3=Depends(get_s3_client),
    store: PreservationStore = Depends(get_store),
):
    """Register a case and COMPLIANCE-lock the listed versions until the deadline.

    Idempotent for identical re-submissions (remediation); conflicting reuse of
    the case number is rejected before any lock is modified.
    """
    application = PreservationApplication(
        case_number=req.case_number,
        bucket=req.bucket,
        key=req.key,
        version_ids=req.version_ids,
        deadline=req.deadline,
    )
    result = preserve_versions(s3, store, application)
    return PreserveResponse(
        case_number=result.case_number,
        bucket=result.bucket,
        key=result.key,
        version_ids=result.version_ids,
        deadline=result.deadline,
        registered_at=result.registered_at,
        status=result.status,
        message=result.message,
        confirmed_versions=result.confirmed_versions,
        failed_versions=result.failed_versions,
        receipt=result.receipt,
    )


@app.get("/preservations/{case_number}")
def get_preservation(case_number: str, store: PreservationStore = Depends(get_store)):
    """Re-fetch a case registration and its receipt (survives restarts)."""
    record = store.get(case_number)
    if record is None:
        raise CaseNotFoundError(f"no preservation registered for case '{case_number}'")
    return record
