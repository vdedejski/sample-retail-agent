"""boto3 client factory — one place that knows about local vs real AWS.

Local dev points S3 at MinIO and DynamoDB at dynamodb-local (per-service
endpoints); real AWS leaves the endpoints unset and uses boto3's default
resolution + the execution-role credential chain. Clients are created under a
lock (boto3's default session isn't safe for concurrent client creation) and
carry connect/read timeouts + bounded retries so a hung backend can't block a
request forever. boto3 is imported lazily.
"""
import threading

from src.agent import config

_clients: dict = {}
_resources: dict = {}
_lock = threading.Lock()


def _endpoint(service: str) -> str | None:
    if service == "s3":
        return config.S3_ENDPOINT_URL
    if service == "dynamodb":
        return config.DYNAMODB_ENDPOINT_URL
    return None


def _kwargs(service: str) -> dict:
    from botocore.config import Config

    cfg = {"retries": {"max_attempts": 3, "mode": "standard"},
           "connect_timeout": 5, "read_timeout": 15}
    if service == "s3":
        cfg["s3"] = {"addressing_style": "path"}      # MinIO needs path-style
        cfg["signature_version"] = "s3v4"
    kw: dict = {"region_name": config.AWS_REGION, "config": Config(**cfg)}
    endpoint = _endpoint(service)
    if endpoint:
        # Local (MinIO / dynamodb-local): explicit endpoint + dev credentials.
        kw["endpoint_url"] = endpoint
        kw["aws_access_key_id"] = config.AWS_ACCESS_KEY_ID
        kw["aws_secret_access_key"] = config.AWS_SECRET_ACCESS_KEY
    return kw


def client(service: str):
    if service not in _clients:
        with _lock:
            if service not in _clients:
                import boto3
                _clients[service] = boto3.client(service, **_kwargs(service))
    return _clients[service]


def resource(service: str):
    if service not in _resources:
        with _lock:
            if service not in _resources:
                import boto3
                _resources[service] = boto3.resource(service, **_kwargs(service))
    return _resources[service]
