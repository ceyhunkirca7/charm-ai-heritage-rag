"""
rag_engine.py — RAG Query Engine (Advanced RAG with Reranker)
"""
import os
import sys
from dotenv import load_dotenv

if __name__ == "__main__":
    print("=" * 60, flush=True)
    print("  RAG Engine — Terminal Test Mode", flush=True)
    print("  Type 'quit' to exit", flush=True)
    print("=" * 60, flush=True)
    print("\nLoading AI models and the large vector database into memory...", flush=True)
    print("(This may take 1-3 minutes on first launch, please wait)\n", flush=True)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from vector_store import VectorStore
from keyword_index import KeywordIndex, DEFAULT_INDEX_PATH

load_dotenv()

# ── Configuration ──────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH         = os.path.join(BASE_DIR, "chroma_db")
COLLECTION_NAME = "architecture_docs"
USE_RERANKER    = False  # True enables the reranker; False falls back to plain cosine similarity (Naive RAG). Can be toggled at runtime from the UI's RAG settings.

INITIAL_TOP_K   = 40  # Number of candidate chunks fetched from ChromaDB first (used only when the reranker is on)
TOP_K           = 15  # Final number of chunks sent to the LLM
RERANKER_MODEL = "BAAI/bge-reranker-v2-m3"

# Hybrid search: semantic (dense) results are fused with keyword (BM25) results, which catch exact
# site names, years and codes that embeddings tend to miss. Falls back to semantic-only search
# if the keyword index has not been built (python scripts/build_keyword_index.py).
USE_HYBRID         = True
KEYWORD_INDEX_PATH = DEFAULT_INDEX_PATH
RRF_K              = 60  # Reciprocal Rank Fusion constant (60 is the standard value from the original paper)

# LLM models served by Groq that the UI may request (the Llama/Qwen models were shut down by Groq in 2026).
# The default can be overridden in .env with LLM_MODEL=...
AVAILABLE_MODELS = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
LLM_MODEL        = os.getenv("LLM_MODEL", "openai/gpt-oss-20b")
# gpt-oss models are reasoning models: "low" keeps latency down (alternatives: "medium", "high")
REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "low")
TEMPERATURE     = 0.0

# With the reranker on, a logit threshold is used (e.g. -2.0); with it off, a cosine threshold (e.g. 0.60).
SCORE_THRESHOLD = -2.0 if USE_RERANKER else 0.50
# ───────────────────────────────────────────────────────────

SYSTEM_PROMPT = """Use the provided context documents to answer the user's question as thoroughly and accurately as possible.

Follow these steps:
1. Carefully read all context documents provided below.
2. Identify the parts most relevant to the question.
3. Synthesize a clear, well-structured answer using only the information found in the context.
4. Do not add information from outside the provided context. If the context contains no relevant information at all, briefly state that the documents do not cover this topic.
5. If the retrieved context does not directly answer the user's question and only contains lexically or semantically related content explicitly state that the documents do not contain sufficient information to answer the question.
6. Cite sources inline using the EXACT Source ID and Page numbers provided in the context headers (e.g. [Source 1, Page 55], [Source 3, Page 11]). DO NOT create your own numbering system.
7. Do NOT include a 'Sources:' section at the end of your response. The interface displays sources automatically.
8. If the question asks for a specific number (e.g., "three most common"), limit your output to exactly that number of items.
"""


import re
from datetime import datetime

def _extract_year_range(query: str):
    """Extracts a year range from the query. Returns None when no filtering is needed."""
    current_year = datetime.now().year

    # "last/past N years" (the 'son' / 'yıl' alternatives match Turkish queries)
    m = re.search(r'\b(?:last|past|recent|son)\s+(\d+)\s+(?:years?|yıl)', query, re.IGNORECASE)
    if m:
        n = int(m.group(1))
        return (current_year - n, current_year)

    # "since YEAR" / "from YEAR"
    m = re.search(r'\b(?:since|from)\s+(\d{4})', query, re.IGNORECASE)
    if m:
        return (int(m.group(1)), current_year)

    # "between YEAR and YEAR"
    m = re.search(r'\bbetween\s+(\d{4})\s+and\s+(\d{4})', query, re.IGNORECASE)
    if m:
        return (int(m.group(1)), int(m.group(2)))

    # "YEAR-YEAR" or "YEAR to YEAR"
    m = re.search(r'(\d{4})\s*[-–]\s*(\d{4})', query)
    if m:
        return (int(m.group(1)), int(m.group(2)))

    return None


def _filter_by_year(results, year_range):
    """Filters results by the year found in the source file name."""
    min_year, max_year = year_range
    filtered = []
    for item in results:
        doc, meta, score = item
        source = meta.get('source', '')
        m = re.search(r'_(\d{4})\.[^.]+$', source)
        if m:
            year = int(m.group(1))
            if min_year <= year <= max_year:
                filtered.append(item)
        else:
            filtered.append(item)  # Keep results without year information
    return filtered


def build_context(reranked_results: list) -> tuple[str, list[str], list[dict]]:
    """Builds the LLM context from the (doc, meta, score) list returned by the reranker."""
    if not reranked_results:
        return "", [], []

    context_parts = []
    sources = []
    seen_sources = {}  # (source, page) -> True

    for i, (doc, meta, score) in enumerate(reranked_results):
        source = meta.get("source", "Unknown")
        page   = meta.get("page", "?")

        # BGE reranker logit threshold or cosine similarity threshold
        if score < SCORE_THRESHOLD:
            continue

        score_label = "Rerank Score" if USE_RERANKER else "Similarity"
        context_parts.append(
            f"[Source {i+1}: {source}, Page {page} | {score_label}: {score:.3f}]\n{doc}"
        )

        key = (source, page)
        if key not in seen_sources:
            seen_sources[key] = True
            sources.append(f"{source} (Page {page})")

    structured_sources = []
    for (source, page) in seen_sources.keys():
        structured_sources.append({
            "name": source,
            "page": page,
            "url": f"/api/serve-doc/{source}#page={page}"
        })

    return "\n\n---\n\n".join(context_parts), sources, structured_sources


def _reciprocal_rank_fusion(rankings: list, k: int = RRF_K) -> list:
    """
    Merges several ranked ID lists into one. Each item scores sum(1 / (k + rank)) over the
    lists it appears in, so items ranked well by both searches come first. Only ranks are
    used, so the very different score scales of BM25 and cosine similarity don't matter.
    """
    scores = {}
    for ranking in rankings:
        for rank, item_id in enumerate(ranking, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=scores.get, reverse=True)


_store_instance   = None
_reranker_instance = None
_groq_client      = None
_keyword_index    = None
_keyword_index_warned = False


def _get_keyword_index():
    """Returns the keyword index, or None if it has not been built yet."""
    global _keyword_index, _keyword_index_warned
    if _keyword_index is None or _keyword_index.db_path != KEYWORD_INDEX_PATH:
        index = KeywordIndex(KEYWORD_INDEX_PATH)
        if not index.exists():
            if not _keyword_index_warned:
                print("[hybrid] Keyword index not found, using semantic search only. "
                      "Build it with: python scripts/build_keyword_index.py")
                _keyword_index_warned = True
            return None
        _keyword_index = index
    return _keyword_index


def ask(query: str, top_k: int = None, initial_k: int = None, model: str = None) -> dict:
    """
    Full RAG pipeline:
    1. Candidate retrieval: semantic search (+ keyword search fused with RRF when USE_HYBRID is on)
    2. Reranking (high precision, when USE_RERANKER is on)
    3. Context building
    4. LLM call
    5. Return answer + sources
    """
    # Read the module-level values on every call (so changes from the UI apply immediately)
    if top_k is None:
        top_k = TOP_K
    if initial_k is None:
        initial_k = INITIAL_TOP_K
    # Only allow known models; anything else (e.g. a stale value from the UI) falls back to the default
    if model is None or (model not in AVAILABLE_MODELS and model != LLM_MODEL):
        model = LLM_MODEL

    global _store_instance
    global _reranker_instance
    from groq import Groq

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ValueError("GROQ_API_KEY not found. Please check your .env file.")

    # 1. Candidate retrieval
    if _store_instance is None:
        _store_instance = VectorStore(db_path=DB_PATH, collection_name=COLLECTION_NAME)

    # Without the reranker fetch TOP_K directly; with it, fetch the larger INITIAL_TOP_K candidate set.
    search_k = initial_k if USE_RERANKER else top_k

    # 1a. Semantic search (the query embedding is reused below for keyword-only hits)
    try:
        query_embedding = _store_instance.embed_query(query)
    except Exception as e:
        print(f"Error while embedding the query: {e}")
        query_embedding = None
    results = _store_instance.search_by_embedding(query_embedding, top_k=search_k) if query_embedding is not None else {}

    ids       = results.get("ids", [[]])[0]
    docs      = results.get("documents", [[]])[0]
    metas     = results.get("metadatas", [[]])[0]
    distances = results.get("distances", [[]])[0]

    # chunk id -> [document, metadata, cosine similarity (None until known)]
    candidates = {}
    semantic_ranking = []
    for chunk_id, doc, meta, dist in zip(ids, docs, metas, distances):
        candidates[chunk_id] = [doc, meta, round(1 - (dist / 2), 3)]  # dist -> cosine (embeddings are normalized)
        semantic_ranking.append(chunk_id)
    ranking = semantic_ranking

    # 1b. Keyword search (BM25), fused with the semantic results
    if USE_HYBRID:
        keyword_index = _get_keyword_index()
        if keyword_index is not None:
            keyword_ranking = []
            for hit in keyword_index.search(query, k=search_k):
                candidates.setdefault(hit["id"], [hit["text"], hit["metadata"], None])
                keyword_ranking.append(hit["id"])
            ranking = _reciprocal_rank_fusion([semantic_ranking, keyword_ranking], k=RRF_K)[:search_k]
            print(f"[hybrid] semantic={len(semantic_ranking)} keyword={len(keyword_ranking)} "
                  f"overlap={len(set(semantic_ranking) & set(keyword_ranking))} fused={len(ranking)}")

    reranked_results = []
    if ranking:
        if USE_RERANKER:
            # 2. Reranking
            if _reranker_instance is None:
                from sentence_transformers import CrossEncoder
                _reranker_instance = CrossEncoder(RERANKER_MODEL)

            cross_inp = [[query, candidates[chunk_id][0]] for chunk_id in ranking]
            scores = _reranker_instance.predict(cross_inp)

            # Combine into (doc, meta, score) tuples and sort by score, highest first
            combined = [(candidates[chunk_id][0], candidates[chunk_id][1], score)
                        for chunk_id, score in zip(ranking, scores)]
            combined.sort(key=lambda x: x[2], reverse=True)

            # Keep only the best top_k
            reranked_results = combined[:top_k]
        else:
            # Without the reranker the cosine similarity is used for the score threshold.
            # Chunks found only by keyword search don't have one yet: compute it from their stored embeddings.
            selected = ranking[:top_k]
            missing = [chunk_id for chunk_id in selected if candidates[chunk_id][2] is None]
            if missing:
                similarities = (_store_instance.cosine_similarities(query_embedding, missing)
                                if query_embedding is not None else {})
                for chunk_id in missing:
                    candidates[chunk_id][2] = similarities.get(chunk_id, 0.0)
            reranked_results = [tuple(candidates[chunk_id]) for chunk_id in selected]

    # 2.5. Temporal filtering — year-based Python filter
    year_range = _extract_year_range(query)
    if year_range:
        filtered = _filter_by_year(reranked_results, year_range)
        if filtered:  # Apply only if something survives the filter; otherwise keep the original list
            reranked_results = filtered

    # 3. Context + sources
    context, sources, structured_sources = build_context(reranked_results)

    if not context:
        return {
            "answer": "No relevant documents were found in the database for your query.",
            "sources": [],
            "structured_sources": [],
            "context": ""
        }

    # 4. Build the prompt
    user_message = f"""Context Documents:
{context}

Question: {query}"""

    # 5. Groq LLM call (singleton, so a new connection is not created for every query)
    global _groq_client
    if _groq_client is None:
        _groq_client = Groq(api_key=api_key)
    client = _groq_client

    # Reasoning settings only apply to reasoning models (gpt-oss); the reasoning text itself is not needed
    reasoning_kwargs = {}
    if model.startswith("openai/gpt-oss"):
        reasoning_kwargs = {"reasoning_effort": REASONING_EFFORT, "include_reasoning": False}

    response = client.chat.completions.create(
        model=model,
        temperature=TEMPERATURE,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": user_message},
        ],
        **reasoning_kwargs
    )

    answer = response.choices[0].message.content

    return {
        "answer":             answer,
        "sources":            sources,
        "structured_sources": structured_sources,
        "context":            context
    }


# ── Terminal Test ──────────────────────────────────────────
if __name__ == "__main__":
    while True:
        print()
        query = input("Your question: ").strip()

        if not query:
            continue
        if query.lower() in ("quit", "exit", "q"):
            print("Exiting...")
            break

        print("\nSearching...")
        try:
            result = ask(query)
            print("\n" + "─" * 60)
            print("ANSWER:")
            print(result["answer"])
            print("\nSOURCES:")
            for src in result["sources"]:
                print(f"  • {src}")
            print("─" * 60)
        except Exception as e:
            import traceback
            print(f"\n[DETAILED ERROR REPORT]")
            traceback.print_exc()
            print("─" * 60)
