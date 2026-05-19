"""
memory/semantic.py — Semantic memory backed by ChromaDB.

Stores cluster-level knowledge: known-bad image versions, recurring
misconfigurations, service dependency notes.  This is written to by the
Remediation Agent after each incident and read by the Triage Agent to
contextualise incoming alerts.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Optional

import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction

import config


@dataclass
class KnowledgeEntry:
    entry_id: str
    category: str         # "bad_image" | "misconfiguration" | "dependency" | "pattern"
    summary: str
    detail: str
    relevance_score: float = 0.0


class SemanticMemory:
    """
    Cluster-level knowledge base.  Written incrementally as incidents are
    resolved; queried by the Triage Agent to enrich incoming alert context.
    """

    def __init__(self, collection_name: str | None = None, ephemeral: bool = False) -> None:
        self._client = (
            chromadb.EphemeralClient()
            if ephemeral
            else chromadb.PersistentClient(path=str(config.CHROMA_DIR))
        )
        self._ef = SentenceTransformerEmbeddingFunction(
            model_name=config.EMBEDDING_MODEL
        )
        self._collection_name = collection_name or config.CHROMA_COLLECTION_SEMANTIC
        self._collection = self._client.get_or_create_collection(
            name=self._collection_name,
            embedding_function=self._ef,
            metadata={"hnsw:space": "cosine"},
        )

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def store(self, category: str, summary: str, detail: str, key: str | None = None) -> str:
        """Store a knowledge entry.  Returns the generated entry_id.

        Pass ``key`` to make the entry idempotent (upsert on the same slot).
        Without a key the MD5 of category+summary is used, which produces a new
        entry whenever the summary text changes.
        """
        entry_id = hashlib.md5((key or f"{category}:{summary}").encode()).hexdigest()[:12]
        self._collection.upsert(
            ids=[entry_id],
            documents=[f"{summary}\n\n{detail}"],
            metadatas=[{"category": category, "summary": summary}],
        )
        return entry_id

    def clear(self) -> None:
        """Delete and recreate the semantic memory collection."""
        self._client.delete_collection(self._collection_name)
        self._collection = self._client.get_or_create_collection(
            name=self._collection_name,
            embedding_function=self._ef,
            metadata={"hnsw:space": "cosine"},
        )

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def query(self, text: str, top_k: int = 5) -> list[KnowledgeEntry]:
        """Return the most relevant knowledge entries for a free-text query."""
        if self._collection.count() == 0:
            return []

        n = min(top_k, self._collection.count())
        results = self._collection.query(
            query_texts=[text],
            n_results=n,
            include=["documents", "metadatas", "distances"],
        )

        entries: list[KnowledgeEntry] = []
        for doc, meta, dist in zip(
            results["documents"][0],
            results["metadatas"][0],
            results["distances"][0],
        ):
            score = 1.0 - dist
            if score < config.MIN_SEMANTIC_SIMILARITY:
                continue
            entries.append(
                KnowledgeEntry(
                    entry_id=meta.get("entry_id", ""),
                    category=meta.get("category", ""),
                    summary=meta.get("summary", ""),
                    detail=doc,
                    relevance_score=score,
                )
            )
        return entries

    @property
    def count(self) -> int:
        return self._collection.count()
