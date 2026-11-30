"""Mark a key as taken down: plain DeleteObject -> latest entry becomes a delete marker.

Usage:
    python -m demo.takedown [bucket] [key]
    docker compose exec cleaner python -m demo.takedown videos evidence-recording.mp4
"""
from __future__ import annotations

import sys

from .seed import BUCKET, EVIDENCE_KEY, client


def main() -> None:
    bucket = sys.argv[1] if len(sys.argv) > 1 else BUCKET
    key = sys.argv[2] if len(sys.argv) > 2 else EVIDENCE_KEY
    s3 = client()
    resp = s3.delete_object(Bucket=bucket, Key=key)
    print(f"takedown done: {bucket}/{key} delete marker version={resp.get('VersionId')}")


if __name__ == "__main__":
    main()
