"""
agents/policy_agent.py

FIX LIST:
1. HuggingFaceEmbeddings import moved to langchain_huggingface (deprecation fix)
2. Falls back gracefully to langchain_community if new import fails
3. BM25 keyword search added as hybrid retrieval (no extra dep needed)
4. FAISS score conversion fixed: L2 distance → similarity (was inverted)
5. policy_summary LLM call uses safe_invoke for retry protection
6. Module-level singleton protected with a lock to prevent double-init
7. Ingest-on-startup: if index missing, auto-builds from data/policies/
"""
import os
import re
import logging
import threading
from typing import List

from langchain_core.messages import HumanMessage, SystemMessage
from config import cfg
from llm_factory import get_llm, safe_invoke
from state import AgentState, PolicyChunk

logger = logging.getLogger(__name__)

# ── Optional imports with graceful fallback ───────────────────────────────────
try:
    from langchain_huggingface import HuggingFaceEmbeddings
except ImportError:
    from langchain_community.embeddings import HuggingFaceEmbeddings   # type: ignore

try:
    from langchain_community.vectorstores import FAISS
    FAISS_OK = True
except ImportError:
    FAISS_OK = False
    logger.warning("faiss-cpu not installed – vector search disabled")

# ── Module-level singletons ────────────────────────────────────────────────────
_vectorstore = None
_embeddings   = None
_lock         = threading.Lock()

SUMMARY_PROMPT = """You are a college policy analyst.
Given retrieved policy excerpts and a student query, write a concise policy summary (3-5 sentences)
covering ONLY the rules relevant to this query.
Do NOT add information absent from the excerpts.
Output plain text only – no markdown, no bullet points."""

# ── BM25 keyword re-ranker ────────────────────────────────────────────────────
def _bm25_rerank(query: str, chunks: List[PolicyChunk], top_k: int = 5) -> List[PolicyChunk]:
    """
    Simple keyword overlap re-ranking (no extra dep).
    Boosts chunks that share words with the query.
    """
    q_words = set(re.sub(r"[^a-z0-9\s]", "", query.lower()).split())
    scored = []
    for chunk in chunks:
        c_words = set(re.sub(r"[^a-z0-9\s]", "", chunk["content"].lower()).split())
        overlap  = len(q_words & c_words)
        # Hybrid score: 70% semantic (from FAISS) + 30% BM25-style keyword overlap
        bm25_score = overlap / (len(q_words) + 1)
        hybrid     = 0.7 * chunk["score"] + 0.3 * bm25_score
        scored.append((hybrid, chunk))
    scored.sort(key=lambda x: x[0], reverse=True)
    result = [c for _, c in scored[:top_k]]
    # Update scores to reflect hybrid ranking
    for i, chunk in enumerate(result):
        chunk["score"] = round(scored[i][0], 4)
    return result


# ── Embedding singleton ────────────────────────────────────────────────────────
def _get_embeddings() -> HuggingFaceEmbeddings:
    global _embeddings
    if _embeddings is None:
        _embeddings = HuggingFaceEmbeddings(
            model_name=cfg.EMBEDDING_MODEL,
            model_kwargs={"device": "cpu"},
            encode_kwargs={"normalize_embeddings": True},
        )
    return _embeddings


# ── Auto-ingest if index missing ───────────────────────────────────────────────
def _auto_ingest():
    """Build FAISS index from data/policies/ if it doesn't exist yet."""
    import sys, subprocess
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools", "ingest_policies.py")
    if os.path.exists(script):
        logger.info("Auto-ingesting policies (first run) …")
        result = subprocess.run(
            [sys.executable, script],
            capture_output=True, text=True,
            cwd=os.path.dirname(os.path.dirname(__file__)),
        )
        if result.returncode == 0:
            logger.info("Auto-ingest completed successfully")
        else:
            logger.error(f"Auto-ingest failed: {result.stderr[:300]}")


# ── Vectorstore loader ─────────────────────────────────────────────────────────
def get_vectorstore():
    global _vectorstore
    if _vectorstore is not None:
        return _vectorstore

    with _lock:
        if _vectorstore is not None:          # double-check after acquiring lock
            return _vectorstore

        if not FAISS_OK:
            return None

        index_path = cfg.FAISS_INDEX_PATH
        if not os.path.exists(index_path):
            _auto_ingest()                    # try to build on first run

        if os.path.exists(index_path):
            try:
                _vectorstore = FAISS.load_local(
                    index_path,
                    _get_embeddings(),
                    allow_dangerous_deserialization=True,
                )
                logger.info(f"FAISS index loaded from {index_path}")
            except Exception as e:
                logger.error(f"Failed to load FAISS index: {e}")
        else:
            logger.warning("FAISS index not found even after auto-ingest attempt")

    return _vectorstore


# ── Agent node ────────────────────────────────────────────────────────────────
def policy_agent(state: AgentState) -> AgentState:
    """LangGraph node: retrieve relevant policy chunks (hybrid) and summarise."""
    query = state.get("normalized_query") or state["raw_query"]
    vs    = get_vectorstore()

    retrieved: List[PolicyChunk] = []

    if vs is None:
        no_index_summary = (
            "Policy database not yet initialised. "
            "Run:  python tools/ingest_policies.py  then restart the server."
        )
        return {
            **state,
            "retrieved_policies": [],
            "policy_summary":     no_index_summary,
            "errors": state.get("errors", []) + ["PolicyAgent: FAISS index not found."],
        }

    # ── FAISS semantic search ─────────────────────────────────────────────────
    try:
        docs_with_scores = vs.similarity_search_with_score(query, k=8)
        for doc, dist in docs_with_scores:
            # FIX: FAISS returns L2 distance; convert to 0-1 similarity
            # similarity = 1 / (1 + distance)   works for any non-negative distance
            similarity = round(1.0 / (1.0 + float(dist)), 4)
            retrieved.append(
                PolicyChunk(
                    content=doc.page_content,
                    source=doc.metadata.get("source", "unknown"),
                    department=doc.metadata.get("department", "general"),
                    score=similarity,
                )
            )
    except Exception as e:
        logger.error(f"PolicyAgent FAISS retrieval error: {e}")
        return {
            **state,
            "retrieved_policies": [],
            "policy_summary":     "Could not retrieve policies due to an internal error.",
            "errors": state.get("errors", []) + [f"PolicyAgent retrieval error: {e}"],
        }

    # ── Hybrid re-rank (semantic + keyword) ───────────────────────────────────
    if retrieved:
        retrieved = _bm25_rerank(query, retrieved, top_k=5)

    # ── LLM policy summary ────────────────────────────────────────────────────
    llm = get_llm(temperature=0.0, fast=False)
    excerpts = "\n\n".join(
        f"[{p['source']} | {p['department']} | score:{p['score']}]\n{p['content']}"
        for p in retrieved
    )
    messages = [
        SystemMessage(content=SUMMARY_PROMPT),
        HumanMessage(content=f"Student query: {query}\n\nPolicy excerpts:\n{excerpts}"),
    ]

    try:
        policy_summary = safe_invoke(llm, messages, context="PolicyAgent-summary")
    except Exception as e:
        logger.warning(f"PolicyAgent summary LLM failed, using raw excerpts: {e}")
        policy_summary = excerpts[:1200]

    return {
        **state,
        "retrieved_policies": retrieved,
        "policy_summary":     policy_summary,
    }
