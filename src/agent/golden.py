"""Golden Trios: retrieval of expert (Question → SQL → Analyst Notes) examples.

Two interchangeable retrieval backends behind one interface, chosen by
`config.VECTOR_BACKEND`:
  - "memory" (default): question embeddings cached to a JSON file, in-memory
    cosine search. Fine for a handful of trios; zero infra.
  - "qdrant": a real vector database (Qdrant). Purpose-built for kNN, handles
    the 3072-dim embeddings with a native HNSW index, and ships a web UI.
    Trios are embedded once and upserted; retrieval is a vector query.

Either way, if the embedding API is unavailable retrieval degrades to keyword
overlap rather than failing the whole agent.
"""
import hashlib
import json
import logging
import math
import re
from datetime import datetime

from langchain_google_genai import GoogleGenerativeAIEmbeddings

from src.agent import config, storage

_EMB_CACHE = config.DATA_DIR / "golden_embeddings.json"
_CANDIDATES = config.DATA_DIR / "candidate_trios.jsonl"

EMBED_MODEL = "models/gemini-embedding-001"
EMBED_DIM = 3072  # gemini-embedding-001 output dimensionality
TOP_K = 2


def _load_trios() -> list[dict]:
    # Local filesystem or S3/MinIO, per config.STORAGE_BACKEND.
    return storage.list_trios()


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


_STOPWORDS = {"the", "a", "an", "is", "are", "what", "which", "our", "me", "my", "for", "of"}


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", text.lower())) - _STOPWORDS


def _keyword_score(question: str, trio: dict) -> float:
    """Fallback scoring when embeddings are unavailable: token overlap."""
    q = _tokens(question)
    t = _tokens(trio["question"] + " " + trio["analyst_notes"])
    return len(q & t) / len(q | t) if q | t else 0.0


def format_examples(trios: list[dict]) -> str:
    """Render retrieved trios as a few-shot block for the SQL prompt."""
    if not trios:
        return ""
    blocks = ["## How expert analysts approached similar questions\n"]
    for t in trios:
        blocks.append(
            f"Question: {t['question']}\n"
            f"```sql\n{t['sql']}\n```\n"
            f"Analyst notes: {t['analyst_notes']}\n"
        )
    return "\n".join(blocks)


class GoldenRetriever:
    """In-memory backend: cached embeddings + cosine, keyword fallback."""

    def __init__(self):
        self.trios = _load_trios()
        self.embedder = GoogleGenerativeAIEmbeddings(model=EMBED_MODEL)
        self._embeddings = self._load_or_build_embeddings()

    def _load_or_build_embeddings(self) -> dict[str, list[float]] | None:
        cache = json.loads(_EMB_CACHE.read_text()) if _EMB_CACHE.exists() else {}
        result, dirty = {}, False
        for trio in self.trios:
            key = hashlib.sha256(trio["question"].encode()).hexdigest()[:16]
            if key not in cache:
                try:
                    cache[key] = self.embedder.embed_query(trio["question"])
                    dirty = True
                except Exception as exc:
                    logging.warning(f"Embedding unavailable ({exc}); keyword fallback in use")
                    return None
            result[trio["id"]] = cache[key]
        if dirty:
            _EMB_CACHE.parent.mkdir(exist_ok=True)
            _EMB_CACHE.write_text(json.dumps(cache))
        return result

    def retrieve(self, question: str, k: int = TOP_K) -> list[dict]:
        scored = None
        if self._embeddings is not None:
            try:
                q_emb = self.embedder.embed_query(question)
                scored = [
                    (_cosine(q_emb, self._embeddings[t["id"]]), t) for t in self.trios
                ]
            except Exception:
                pass  # embedding API down mid-session — degrade below
        if scored is None:
            scored = [(_keyword_score(question, t), t) for t in self.trios]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [t for score, t in scored[:k] if score > 0]

    format_examples = staticmethod(format_examples)


class QdrantRetriever:
    """Qdrant backend — the production-shaped vector store.

    Runtime is database-only: trios are read *from Qdrant* (seeded ahead of time
    by scripts/seed_backends.py — `ingest_trios_to_qdrant`), never from local
    files. Retrieval is a vector kNN query; Qdrant indexes the full 3072-dim
    vectors natively (HNSW, no dimension cap) and exposes a web UI at
    :6333/dashboard. The payloads pulled back also feed the keyword fallback, so
    a single connection to Qdrant is all the app needs.
    """

    COLLECTION = "golden_trios"

    def __init__(self):
        from qdrant_client import QdrantClient

        self.embedder = GoogleGenerativeAIEmbeddings(model=EMBED_MODEL)
        self.client = QdrantClient(url=config.QDRANT_URL, timeout=10)
        self.trios = self._load_from_qdrant()
        if not self.trios:
            logging.warning(
                "Qdrant collection '%s' is empty — run `python scripts/seed_backends.py` "
                "to seed the golden trios. Retrieval returns no examples until then.",
                self.COLLECTION,
            )

    @staticmethod
    def _point_id(trio_id: str) -> str:
        import uuid
        return str(uuid.uuid5(uuid.NAMESPACE_URL, trio_id))

    def _load_from_qdrant(self) -> list[dict]:
        """Read every trio's payload out of Qdrant (for the keyword fallback)."""
        if not self.client.collection_exists(self.COLLECTION):
            return []
        trios, offset = [], None
        while True:
            points, offset = self.client.scroll(
                self.COLLECTION, with_payload=True, with_vectors=False,
                limit=256, offset=offset,
            )
            trios.extend(p.payload for p in points)
            if offset is None:
                break
        return sorted(trios, key=lambda t: t.get("id", ""))

    def retrieve(self, question: str, k: int = TOP_K) -> list[dict]:
        try:
            q_emb = self.embedder.embed_query(question)
        except Exception:
            # Embedding API down — degrade to keyword scoring over the trios.
            scored = sorted(
                ((_keyword_score(question, t), t) for t in self.trios),
                key=lambda pair: pair[0], reverse=True,
            )
            return [t for score, t in scored[:k] if score > 0]
        hits = self.client.query_points(self.COLLECTION, query=q_emb, limit=k).points
        return [h.payload for h in hits]

    format_examples = staticmethod(format_examples)


def ingest_trios_to_qdrant(trios: list[dict]) -> int:
    """Embed trios and upsert them into Qdrant. Returns how many were newly added.

    This is the *seed-time* entry point (called by scripts/seed_backends.py) —
    the only place trios enter the vector store. Point ids are deterministic
    UUIDs from the trio id, so re-running is idempotent (already-present trios
    are skipped, not re-embedded).
    """
    from qdrant_client import QdrantClient
    from qdrant_client.models import Distance, PointStruct, VectorParams

    embedder = GoogleGenerativeAIEmbeddings(model=EMBED_MODEL)
    client = QdrantClient(url=config.QDRANT_URL, timeout=30)
    if not client.collection_exists(QdrantRetriever.COLLECTION):
        client.create_collection(
            QdrantRetriever.COLLECTION,
            vectors_config=VectorParams(size=EMBED_DIM, distance=Distance.COSINE),
        )
    ids = [QdrantRetriever._point_id(t["id"]) for t in trios]
    existing = {p.id for p in client.retrieve(QdrantRetriever.COLLECTION, ids=ids)}
    points = []
    for trio in trios:
        pid = QdrantRetriever._point_id(trio["id"])
        if pid in existing:
            continue
        vec = embedder.embed_query(trio["question"])
        points.append(PointStruct(id=pid, vector=vec, payload={
            "id": trio["id"], "question": trio["question"],
            "sql": trio["sql"], "analyst_notes": trio["analyst_notes"],
        }))
    if points:
        client.upsert(QdrantRetriever.COLLECTION, points=points)
    return len(points)


def build_retriever():
    """Return the retriever for the configured VECTOR_BACKEND."""
    if config.VECTOR_BACKEND == "qdrant":
        return QdrantRetriever()
    return GoldenRetriever()


def capture_candidate(user: str, question: str, sql: str) -> None:
    """Log a successful interaction as a candidate trio for analyst review.

    System-level learning loop: candidates are promoted into the golden bucket
    only after human approval. Backend is env-gated (config.CANDIDATES_BACKEND):
    "file" appends to a JSONL; "dynamodb" writes to a table (prod: an SQS queue).
    """
    entry = {
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "user": user,
        "question": question,
        "sql": sql,
        "status": "pending_review",
    }
    if config.CANDIDATES_BACKEND == "dynamodb":
        try:
            import uuid
            from src.agent import aws
            entry["id"] = f"c-{uuid.uuid4().hex[:12]}"
            aws.resource("dynamodb").Table(config.DDB_CANDIDATES_TABLE).put_item(Item=entry)
            return
        except Exception as exc:
            logging.warning(f"candidate capture to DynamoDB failed ({exc}); using file")
    _CANDIDATES.parent.mkdir(exist_ok=True)
    with _CANDIDATES.open("a") as f:
        f.write(json.dumps(entry) + "\n")
