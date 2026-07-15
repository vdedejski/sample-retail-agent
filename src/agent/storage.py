"""Object storage for Golden Trios and artifacts — local FS or S3/MinIO.

Selected by `config.STORAGE_BACKEND`:
  - "local" (default): reads trios from the golden_bucket/ directory.
  - "s3": reads/writes via boto3 (real S3, or MinIO when S3_ENDPOINT_URL is
    set). Identical calls, only the endpoint differs.
The retriever and report layer call these helpers and never see the backend.
"""
import json

from src.agent import config

_BUCKET_DIR = config.PROJECT_ROOT / "golden_bucket"


def list_trios() -> list[dict]:
    """Return all golden trios (question + SQL + analyst notes)."""
    if config.STORAGE_BACKEND == "s3":
        return _s3_list_trios()
    return [json.loads(p.read_text()) for p in sorted(_BUCKET_DIR.glob("*.json"))]


def put_artifact(key: str, body: bytes, content_type: str = "application/octet-stream") -> str:
    """Store a generated artifact (report export / chart); returns a fetch ref.

    Local: writes under data/artifacts/. S3: puts the object and returns a
    presigned GET URL (what the UI would fetch — never proxied through the agent).
    """
    if config.STORAGE_BACKEND == "s3":
        from src.agent import aws
        aws.client("s3").put_object(
            Bucket=config.S3_BUCKET, Key=f"artifacts/{key}",
            Body=body, ContentType=content_type,
        )
        return aws.client("s3").generate_presigned_url(
            "get_object",
            Params={"Bucket": config.S3_BUCKET, "Key": f"artifacts/{key}"},
            ExpiresIn=3600,
        )
    path = config.DATA_DIR / "artifacts" / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return str(path)


def _s3_list_trios() -> list[dict]:
    from src.agent import aws
    s3 = aws.client("s3")
    trios, token = [], None
    while True:
        kw = {"Bucket": config.S3_BUCKET, "Prefix": config.S3_TRIOS_PREFIX}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for obj in resp.get("Contents", []):
            if obj["Key"].endswith(".json"):
                body = s3.get_object(Bucket=config.S3_BUCKET, Key=obj["Key"])["Body"].read()
                trios.append(json.loads(body))
        if not resp.get("IsTruncated"):
            break
        token = resp.get("NextContinuationToken")
    return sorted(trios, key=lambda t: t.get("id", ""))
