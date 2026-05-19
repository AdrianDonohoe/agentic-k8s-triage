"""
memory/procedural.py — Procedural memory backed by ChromaDB.

Ingestion strategy:
  Each runbook is split into its constituent sections (Meaning, Impact,
  Diagnosis, Mitigation, etc.) and each section is stored as a separate
  ChromaDB document with shared metadata (runbook_id, title, filename).
  This gives finer-grained semantic retrieval: a query about "how to fix
  OOMKilled" will surface the Mitigation section rather than diluting the
  embedding with the Meaning section.

Retrieval strategy:
  After vector search, results are de-duplicated by runbook_id so the
  caller always receives at most one RunbookMatch per runbook.  The match
  carries the best-scoring section's text plus the full runbook content
  for the LLM context.  Scores are re-ranked by:
    combined_score = 0.7 * similarity + 0.3 * historical_success_rate
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction

import config

_LEARNED_CONTENT_PATH = config.CHROMA_DIR / "learned_content.json"


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class RunbookSection:
    heading: str    # e.g. "Diagnosis"
    content: str    # section body text


@dataclass
class ParsedRunbook:
    title: str
    filename: str
    runbook_id: str          # stable MD5 of filename
    full_content: str        # raw file text (for LLM context)
    sections: list[RunbookSection]


@dataclass
class RunbookMatch:
    runbook_id: str
    title: str
    filename: str
    matched_section: str     # which section had the best similarity score
    content: str             # full runbook text for LLM context
    similarity_score: float
    success_rate: float = 0.5
    combined_score: float = field(init=False)

    def __post_init__(self) -> None:
        self.combined_score = 0.7 * self.similarity_score + 0.3 * self.success_rate


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_SECTION_RE = re.compile(r"^#{1,3}\s+(.+)$", re.MULTILINE)


def _parse_runbook(path: Path) -> ParsedRunbook:
    """
    Parse a runbook markdown file into a ParsedRunbook.

    Handles the standard format:
        ---
        title: Kube API Down
        weight: 20
        ---
        # KubeAPIDown
        ## Meaning
        ...
        ## Diagnosis
        ...
    """
    raw = path.read_text(encoding="utf-8")
    runbook_id = hashlib.md5(path.name.encode()).hexdigest()[:12]

    # --- Extract frontmatter title ---
    title = _extract_frontmatter_title(raw, path)

    # --- Strip frontmatter for section parsing ---
    body = _FRONTMATTER_RE.sub("", raw).strip()

    # --- Split into sections by ## headings ---
    sections = _split_sections(body)

    return ParsedRunbook(
        title=title,
        filename=path.name,
        runbook_id=runbook_id,
        full_content=raw,
        sections=sections,
    )


def _extract_frontmatter_title(raw: str, path: Path) -> str:
    """
    Return the title from YAML frontmatter if present.
    Falls back to the first H1 heading, then the filename stem.
    """
    fm_match = _FRONTMATTER_RE.match(raw)
    if fm_match:
        for line in fm_match.group(1).splitlines():
            if line.lower().startswith("title:"):
                return line.split(":", 1)[1].strip().strip('"\'')

    # Try first H1
    h1 = re.search(r"^#\s+(.+)$", raw, re.MULTILINE)
    if h1:
        return h1.group(1).strip()

    # Fallback: filename
    return path.stem.replace("-", " ").replace("_", " ").title()


def _split_sections(body: str) -> list[RunbookSection]:
    """
    Split the runbook body into sections at ## or ### headings.
    Returns a list of RunbookSection objects.
    If there are no headings, the whole body is one section.
    """
    headings = list(_SECTION_RE.finditer(body))
    if not headings:
        return [RunbookSection(heading="Overview", content=body.strip())]

    sections: list[RunbookSection] = []

    # Content before the first heading (if any)
    preamble = body[: headings[0].start()].strip()
    if preamble:
        sections.append(RunbookSection(heading="Overview", content=preamble))

    for i, match in enumerate(headings):
        heading_text = match.group(1).strip()
        start = match.end()
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        section_body = body[start:end].strip()
        if section_body:
            sections.append(RunbookSection(heading=heading_text, content=section_body))

    return sections


# ---------------------------------------------------------------------------
# ProceduralMemory
# ---------------------------------------------------------------------------

class ProceduralMemory:
    """
    Runbook store with section-level embeddings and success-rate re-ranking.
    """

    def __init__(self, success_rates: Optional[dict[str, float]] = None, static_only: bool = False, ephemeral: bool = False) -> None:
        self._static_only = static_only
        self._client = (
            chromadb.EphemeralClient()
            if ephemeral
            else chromadb.PersistentClient(path=str(config.CHROMA_DIR))
        )
        self._ef = SentenceTransformerEmbeddingFunction(
            model_name=config.EMBEDDING_MODEL
        )
        self._collection = self._client.get_or_create_collection(
            name=config.CHROMA_COLLECTION_RUNBOOKS,
            embedding_function=self._ef,
            metadata={"hnsw:space": "cosine"},
        )
        # Keyed by filename: {filename: float 0-1}
        self._success_rates: dict[str, float] = success_rates or {}

        # Full runbook content keyed by runbook_id.
        # Learned runbooks (no backing file) are persisted to _LEARNED_CONTENT_PATH
        # so their content survives process restarts.
        self._full_content: dict[str, str] = {}
        if _LEARNED_CONTENT_PATH.exists():
            try:
                self._full_content.update(json.loads(_LEARNED_CONTENT_PATH.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                pass

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------

    def _existing_created_at(self, runbook_id: str) -> str:
        """Return the stored created_at for a runbook, or empty string if new."""
        result = self._collection.get(
            where={"runbook_id": runbook_id},
            include=["metadatas"],
            limit=1,
        )
        if result["metadatas"]:
            return result["metadatas"][0].get("created_at", "")
        return ""

    def ingest_runbook(self, path: Path) -> str:
        """
        Parse a runbook and upsert each section as a separate ChromaDB document.
        Returns the runbook_id (stable across re-ingestion of the same file).
        """
        parsed = _parse_runbook(path)
        self._full_content[parsed.runbook_id] = parsed.full_content

        now = datetime.now().isoformat(timespec="seconds")
        created_at = self._existing_created_at(parsed.runbook_id) or now

        for section in parsed.sections:
            # Section ID is deterministic: runbook_id + section heading
            section_id = f"{parsed.runbook_id}:{section.heading}"
            doc_text = f"{section.heading}\n\n{section.content}"

            self._collection.upsert(
                ids=[section_id],
                documents=[doc_text],
                metadatas=[{
                    "runbook_id": parsed.runbook_id,
                    "title":      parsed.title,
                    "filename":   parsed.filename,
                    "section":    section.heading,
                    "created_at": created_at,
                    "updated_at": now,
                }],
            )

        return parsed.runbook_id

    def ingest_directory(self, directory: Path) -> list[str]:
        """Ingest all *.md files recursively. Returns list of unique runbook_ids."""
        seen: set[str] = set()
        for md_path in sorted(directory.glob("**/*.md")):
            rid = self.ingest_runbook(md_path)
            seen.add(rid)
        return list(seen)

    def ingest_text(self, title: str, content: str, stable_key: str = "") -> str:
        """
        Ingest a runbook supplied as a plain string (e.g. synthesised by the
        learn node) rather than read from a file.  Returns the runbook_id.

        stable_key: if provided, the runbook_id is derived from this value instead
        of the title.  Use the incident_type so that re-running the same scenario
        overwrites the existing learned entry rather than creating a duplicate.
        """
        runbook_id = hashlib.md5((stable_key or title).encode()).hexdigest()[:12]
        self._full_content[runbook_id] = content
        _LEARNED_CONTENT_PATH.write_text(
            json.dumps(self._full_content, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        now = datetime.now().isoformat(timespec="seconds")
        created_at = self._existing_created_at(runbook_id) or now

        body = _FRONTMATTER_RE.sub("", content).strip()
        sections = _split_sections(body)

        for section in sections:
            section_id = f"{runbook_id}:{section.heading}"
            doc_text = f"{section.heading}\n\n{section.content}"
            self._collection.upsert(
                ids=[section_id],
                documents=[doc_text],
                metadatas=[{
                    "runbook_id": runbook_id,
                    "title":      title,
                    "filename":   f"learned_{runbook_id}.md",
                    "section":    section.heading,
                    "created_at": created_at,
                    "updated_at": now,
                }],
            )

        return runbook_id

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def retrieve(self, query: str, top_k: int = config.TOP_K_RUNBOOKS) -> list[RunbookMatch]:
        """
        Retrieve top-k runbooks by semantic similarity, de-duplicated by
        runbook_id (best section wins), re-ranked by combined score.
        """
        if self._collection.count() == 0:
            return []

        # Fetch many section candidates so de-duplication has enough to work with
        n_candidates = min(top_k * 6, self._collection.count())
        results = self._collection.query(
            query_texts=[query],
            n_results=n_candidates,
            include=["documents", "metadatas", "distances"],
        )

        # De-duplicate: keep only the best-scoring section per runbook,
        # discarding any result below the minimum similarity threshold.
        best: dict[str, dict] = {}   # runbook_id → best hit dict
        for doc, meta, dist in zip(
            results["documents"][0],
            results["metadatas"][0],
            results["distances"][0],
        ):
            similarity = 1.0 - dist
            if similarity < config.MIN_RUNBOOK_SIMILARITY:
                continue
            rid = meta["runbook_id"]
            if rid not in best or similarity > best[rid]["similarity"]:
                best[rid] = {
                    "meta":       meta,
                    "similarity": similarity,
                    "section":    meta.get("section", ""),
                }

        # Build RunbookMatch objects and re-rank
        matches: list[RunbookMatch] = []
        for rid, hit in best.items():
            meta = hit["meta"]
            filename = meta.get("filename", "")
            full_text = self._full_content.get(rid, "")

            # Fallback: if we don't have the full text cached (e.g. after restart),
            # reconstruct from the section text that was stored in the vector DB.
            if not full_text:
                full_text = hit.get("section_text", "(full content not cached)")

            match = RunbookMatch(
                runbook_id=rid,
                title=meta.get("title", filename),
                filename=filename,
                matched_section=hit["section"],
                content=full_text,
                similarity_score=hit["similarity"],
                success_rate=self._success_rates.get(filename, 0.5),
            )
            matches.append(match)

        matches.sort(key=lambda m: m.combined_score, reverse=True)
        if self._static_only:
            matches = [m for m in matches if not m.filename.startswith("learned_")]
        return matches[:top_k]

    # ------------------------------------------------------------------
    # Maintenance
    # ------------------------------------------------------------------

    def list_runbooks(self) -> list[dict]:
        """
        Return one summary dict per unique runbook, sorted by title.
        Each dict has: runbook_id, title, filename, section_count, success_rate.
        """
        if self._collection.count() == 0:
            return []

        all_meta = self._collection.get(include=["metadatas"])["metadatas"]

        seen: dict[str, dict] = {}
        for meta in all_meta:
            rid = meta["runbook_id"]
            if rid not in seen:
                seen[rid] = {
                    "runbook_id":    rid,
                    "title":         meta.get("title", ""),
                    "filename":      meta.get("filename", ""),
                    "section_count": 0,
                    "success_rate":  self._success_rates.get(meta.get("filename", ""), None),
                    "created_at":    meta.get("created_at", ""),
                    "updated_at":    meta.get("updated_at", ""),
                }
            seen[rid]["section_count"] += 1

        return sorted(seen.values(), key=lambda r: r["title"].lower())

    def get_runbook_content(self, runbook_id: str) -> str | None:
        """Return the full text of a runbook by ID, or None if not found."""
        if runbook_id in self._full_content:
            return self._full_content[runbook_id]

        # Fallback: reconstruct from section documents stored in ChromaDB.
        # Handles learned runbooks ingested before the JSON sidecar was introduced.
        result = self._collection.get(
            where={"runbook_id": runbook_id},
            include=["documents", "metadatas"],
        )
        if not result["documents"]:
            return None

        pairs = sorted(
            zip(result["metadatas"], result["documents"]),
            key=lambda x: x[0].get("section", ""),
        )
        reconstructed = "\n\n".join(doc for _, doc in pairs)

        # Persist so future calls are instant and survive restarts
        filename = result["metadatas"][0].get("filename", "")
        if filename.startswith("learned_"):
            self._full_content[runbook_id] = reconstructed
            _LEARNED_CONTENT_PATH.parent.mkdir(parents=True, exist_ok=True)
            _LEARNED_CONTENT_PATH.write_text(
                json.dumps(self._full_content, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        return reconstructed

    def delete_runbook(self, runbook_id: str) -> int:
        """
        Delete all section documents for a runbook and remove it from the
        full-content cache and JSON sidecar.  Returns the number of sections deleted.
        """
        result = self._collection.get(
            where={"runbook_id": runbook_id},
            include=["metadatas"],
        )
        ids = result.get("ids", [])
        if ids:
            self._collection.delete(ids=ids)

        self._full_content.pop(runbook_id, None)
        if _LEARNED_CONTENT_PATH.exists():
            try:
                data = json.loads(_LEARNED_CONTENT_PATH.read_text(encoding="utf-8"))
                data.pop(runbook_id, None)
                _LEARNED_CONTENT_PATH.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except (json.JSONDecodeError, OSError):
                pass

        return len(ids)

    def has_runbook(self, runbook_id: str) -> bool:
        """Return True if any section for this runbook_id is already stored."""
        result = self._collection.get(
            where={"runbook_id": runbook_id},
            include=["metadatas"],
            limit=1,
        )
        return bool(result["metadatas"])

    def update_success_rates(self, rates: dict[str, float]) -> None:
        """Refresh success rates from episodic memory. Called by graph.py on startup."""
        self._success_rates.update(rates)

    @property
    def count(self) -> int:
        """Total number of section documents in the store."""
        return self._collection.count()

    @property
    def runbook_count(self) -> int:
        """Number of unique runbooks (distinct runbook_ids)."""
        if self._collection.count() == 0:
            return 0
        all_meta = self._collection.get(include=["metadatas"])["metadatas"]
        return len({m["runbook_id"] for m in all_meta})
