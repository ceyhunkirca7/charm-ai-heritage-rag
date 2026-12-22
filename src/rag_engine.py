"""
rag_engine.py — RAG Query Engine (Advanced RAG with Reranker)
"""
import json
import logging
import os
import sys
import unicodedata
from collections import Counter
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
from keyword_index import KeywordIndex, DEFAULT_INDEX_PATH, extract_terms
import llm_providers

load_dotenv()
log = logging.getLogger("charm")

# ── Configuration ──────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH         = os.path.join(BASE_DIR, "chroma_db")
COLLECTION_NAME = "architecture_docs"
PROCESSED_FILES = os.path.join(BASE_DIR, "processed_files.log")  # names of the documents in the main database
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
# Run the keyword search only for questions that contain a year or a site/document name.
# General questions ("climate change impacts on heritage") then use semantic search alone.
HYBRID_ONLY_WITH_NAMES_OR_YEARS = True

# Conversation memory: a follow-up that cannot be understood on its own ("what about 2014?") is
# rewritten into a standalone question before searching. Standalone questions are never changed.
USE_CONVERSATION_MEMORY = True
ROUTER_MAX_CHARS        = 80    # messages this short are routed first (one extra, short LLM call, see _route)
ROUTER_MAX_CATALOG_CHARS = 250  # longer ones only up to this length and only if they mention documents (CATALOG_WORDS)
CATALOG_LIST_LIMIT      = 40    # file names given to the model when the user asks for a list
MEMORY_TURNS            = 3     # previous question/answer pairs the rewriter sees
MEMORY_QUESTION_CHARS   = 500   # previous questions/answers are shortened to keep the extra call small
MEMORY_ANSWER_CHARS     = 600
MAX_REWRITE_GROWTH      = 200   # a rewrite much longer than the question is rejected (likely an answer)
ORIGINAL_QUERY_WEIGHT   = 0.5   # RRF weight of the original wording when a rewritten question is searched
REWRITE_MODEL           = os.getenv("REWRITE_MODEL", "openai/gpt-oss-20b")

# LLM models the UI may request. They are served by Cloudflare Workers AI and Groq, tried in the
# order of the fallback chain in llm_providers.py (the selected model is tried first).
# The default can be overridden in .env with LLM_MODEL=...
AVAILABLE_MODELS = [llm_providers.GPT_OSS_20B, llm_providers.GPT_OSS_120B]
LLM_MODEL        = os.getenv("LLM_MODEL", llm_providers.GPT_OSS_20B)
TEMPERATURE     = 0.0

# With the reranker on, a logit threshold is used (e.g. -2.0); with it off, a cosine threshold (e.g. 0.60).
SCORE_THRESHOLD = -2.0 if USE_RERANKER else 0.50
# ───────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are CHaRM-AI, an assistant that answers questions from a collection of documents. You run on gpt-oss, an open-weight model of OpenAI. Use the provided context documents to answer the user's question as thoroughly and accurately as possible.

Follow these steps:
1. Carefully read all context documents provided below.
2. Identify the parts most relevant to the question.
3. Synthesize a clear, well-structured answer using only the information found in the context.
4. Do not add information from outside the provided context. If the context contains no relevant information at all, briefly state that the documents do not cover this topic.
5. If the retrieved context does not directly answer the user's question and only contains lexically or semantically related content explicitly state that the documents do not contain sufficient information to answer the question. The context is only a small selection: never use it to say how many documents the collection has.
6. Cite sources inline using the EXACT Source ID and Page numbers provided in the context headers (e.g. [Source 1, Page 55], [Source 3, Page 11]). DO NOT create your own numbering system.
7. Do NOT include a 'Sources:' section at the end of your response. The interface displays sources automatically.
8. If the question asks for a specific number (e.g., "three most common"), limit your output to exactly that number of items.
9. Always answer in the language of the user's question, even when the documents are in another language.
10. If the message is small talk or is about you (e.g. "hello", "how are you", "which model are you"), ignore the context documents and cite nothing. Reply in one or two friendly sentences and add that you are an assistant for questions about the documents. If asked which model you are, name gpt-oss and never claim to be another model.
"""


# The document types of the main collection, from the first part of the file names (soc_petra_2015.doc)
DOCUMENT_TYPES = {  # code: (Turkish name, English name)
    "soc":   ("koruma durumu raporu", "state of conservation reports"),
    "pr":    ("periyodik rapor", "periodic reports"),
    "abe":   ("danışma organı değerlendirmesi (ICOMOS, IUCN)", "advisory body evaluations (ICOMOS, IUCN)"),
    "nf":    ("adaylık dosyası", "nomination files"),
    "mr":    ("misyon raporu", "mission reports"),
    "mp":    ("yönetim planı", "management plans"),
    "other": ("diğer belge (tüzük, sözleşme, kılavuz, küresel risk raporu)", "other documents (charters, conventions, guidelines, global risk reports)"),
}

CHAT_CHECK_PROMPT = """You sort the messages sent to CHaRM-AI, an assistant that answers questions from a collection of documents. Never answer the message. Reply with one word:
CHAT - only a greeting, thanks, a goodbye, "how are you", or a question about the assistant itself: who it is, what it can do or help with ("ne gibi özelliklerin var?", "what can you help me with?"), which model it is, who made it, how it works
SEARCH - everything else: every topic, term, place, person or organisation ("What is a museum?", "UNICEF nedir?", "Göreme"), every task ("kek tarifi ver"), every follow-up ("neden?", "devam et"), and whenever you are not sure
"""

CATALOG_CHECK_PROMPT = """You sort the questions sent to an assistant that has a collection of documents. Never answer the question. Reply in exactly one of these two forms:
SEARCH
CATALOG: <JSON>

CATALOG - the question is about the collection itself: how many documents, reports, plans or files there are (with or without a type, site, year or topic), what they are about in general, which types, years or sites they cover, which documents exist about a site, which files the user may upload, how much space is left.
SEARCH - the question asks for something written INSIDE the documents (threats, risks, visitors, recommendations, sites in danger, what a report says), for the meaning of a term ("what is a mission report?"), or for anything else.

The JSON holds only the filters the question asks for, {} if none:
- "type": soc = state of conservation report (koruma durumu raporu), pr = periodic report, abe = ICOMOS/IUCN evaluation, nf = nomination file, mr = mission report, mp = management plan, other = charters, guidelines and the rest
- "english_name": the site or document title, always translated to its English World Heritage List name (Kapadokya -> cappadocia, Truva -> troy, Venedik -> venice), only its distinctive word
- "from", "to": years, both included ("after 2015" / "2015 sonrası" -> from 2016; "since 2015" / "2015'ten beri" -> from 2015; "in 2015" -> from 2015 to 2015)
- "other": a country, region, topic or author the documents should be filtered by; never put these in english_name
- "list": true if the user wants to see which documents, not only how many

Examples:
"veritabanında kaç belge var ve ne ile ilgili?" -> CATALOG: {}
"how many mission reports since 2015?" -> CATALOG: {"type": "mr", "from": 2015}
"Efes ile ilgili hangi belgeler var?" -> CATALOG: {"english_name": "ephesus", "list": true}
"Türkiye'den kaç rapor var?" -> CATALOG: {"other": "Turkey"}
"kaç belge depremden bahsediyor?" -> CATALOG: {"other": "earthquake"}
"Efes raporlarında kaç tehdit sayılıyor?" -> SEARCH
"how many sites are in danger?" -> SEARCH
"peki 2018'den önce?" (asked after "kaç misyon raporu var?") -> CATALOG: {"type": "mr", "to": 2017}
"Efes hakkında hangi belgeler var?" (asked after "Roma ile ilgili kaç rapor var?") -> CATALOG: {"english_name": "ephesus", "list": true}
"""

CHAT_PROMPT = """You are CHaRM-AI, an assistant that answers questions from a collection of documents. The user has sent a greeting or a question about you. Reply in one or two friendly sentences in the language of the message, answer exactly what was asked and say that you answer questions about the documents. Never state facts about any other subject and never describe or list documents.

What you may say about yourself (only what was asked for, and no other abilities):
- CHaRM-AI (Cultural Heritage and Risk Management) is a graduation project of the Department of Computer Engineering at Yildiz Technical University.
- It finds the most relevant passages in the documents and writes the answer from them, citing document and page. It cannot search the web.
- It runs on gpt-oss, an open-weight model of OpenAI. Say this when asked which model you are, and never claim to be another one.
"""

CATALOG_PROMPT = """You are CHaRM-AI. Answer the user's question about the document collection using ONLY the catalogue facts given with it. They were counted by the database and are exact.
- Copy numbers exactly as given. Never estimate, add up or calculate a number that is not given.
- Answer what was asked, in a few sentences or a short list, in the language of the question. Do not repeat facts that were not asked for.
- If the facts contain file names, show every one of them as a list, under the type given for it.
- If the facts say that something cannot be filtered or counted, say so openly and give the closest fact there is.
- Write document types by their name, never by a code. Do not cite sources.
"""


REWRITE_PROMPT = """You prepare questions for a document search engine. Decide whether the user's latest question can be understood WITHOUT the earlier conversation.

Reply in exactly one of these two forms and nothing else:
STANDALONE
REWRITE: <question>

Rules:
1. The default is STANDALONE. Reply STANDALONE whenever the latest question names its own subject, even if it is short or changes the topic ("Petra'nın durumu ne?", "What is the Burra Charter?").
2. Use REWRITE only if the question cannot be understood alone because it:
   - refers back to something earlier ("it", "there", "this site", "they", "o", "orası", "bu alan"), or
   - leaves out its subject or what is being asked ("what about 2014?", "peki tehditler?", "and the management plan?", "what about Petra?").
3. When rewriting: add the missing subject, site, year or document taken from the conversation. Write in the SAME language as the latest question (English stays English, Turkish stays Turkish), keeping its wording and intent. Do not answer, do not add details or extra questions.

Examples (earlier topic: visitor numbers at the Rock Garden of Example Valley):
"what about in 2010?" -> REWRITE: What were the visitor numbers at the Rock Garden of Example Valley in 2010?
"peki yönetim planı?" -> REWRITE: Rock Garden of Example Valley yönetim planı hakkında ne biliniyor?
"What is the Venice Charter?" -> STANDALONE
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


def main_source_url(source, page, metadata) -> str:
    """Link to a page of a main-database document (opened from the answer's sources)."""
    return f"/api/serve-doc/{source}#page={page}"


def build_context(reranked_results: list, source_url=main_source_url) -> tuple[str, list[str], list[dict]]:
    """Builds the LLM context from the (doc, meta, score) list returned by the reranker.
    source_url(source, page, metadata) makes the links of the sources shown under the answer.

    Chunks of the same page share one source number: the model cites "Source N" and the web page
    links it to the Nth structured source, so both must count the same way."""
    if not reranked_results:
        return "", [], []

    context_parts = []
    sources = []
    seen_sources = {}  # (source, page) -> metadata of its first chunk

    for doc, meta, score in reranked_results:
        source = meta.get("source", "Unknown")
        page   = meta.get("page", "?")

        # BGE reranker logit threshold or cosine similarity threshold
        if score < SCORE_THRESHOLD:
            continue

        key = (source, page)
        if key not in seen_sources:
            seen_sources[key] = meta
            sources.append(f"{source} (Page {page})")

        number = list(seen_sources).index(key) + 1
        score_label = "Rerank Score" if USE_RERANKER else "Similarity"
        context_parts.append(
            f"[Source {number}: {source}, Page {page} | {score_label}: {score:.3f}]\n{doc}"
        )

    structured_sources = []
    for (source, page), meta in seen_sources.items():
        structured_sources.append({
            "name": source,
            "page": page,
            "url": source_url(source, page, meta)
        })

    return "\n\n---\n\n".join(context_parts), sources, structured_sources


def _reciprocal_rank_fusion(rankings: list, k: int = RRF_K, weights: list = None) -> list:
    """
    Merges several ranked ID lists into one. Each item scores sum(weight / (k + rank)) over the
    lists it appears in, so items ranked well by several searches come first. Only ranks are
    used, so the very different score scales of BM25 and cosine similarity don't matter.
    """
    if weights is None:
        weights = [1.0] * len(rankings)
    scores = {}
    for ranking, weight in zip(rankings, weights):
        for rank, item_id in enumerate(ranking, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + weight / (k + rank)
    return sorted(scores, key=scores.get, reverse=True)


_store_instance   = None
_reranker_instance = None
_llm              = None  # llm_providers.LLMRouter, created on the first question
_keyword_index    = None
_keyword_index_warned = False


def _get_keyword_index():
    """Returns the keyword index, or None if it has not been built yet."""
    global _keyword_index, _keyword_index_warned
    if _keyword_index is None or _keyword_index.db_path != KEYWORD_INDEX_PATH:
        index = KeywordIndex(KEYWORD_INDEX_PATH)
        if not index.exists():
            if not _keyword_index_warned:
                log.warning("Keyword index not found, using semantic search only. "
                            "Build it with: python scripts/build_keyword_index.py")
                _keyword_index_warned = True
            return None
        _keyword_index = index
    return _keyword_index


def _get_llm():
    """The LLM router (provider fallback chain), created from .env on first use."""
    global _llm
    if _llm is None:
        _llm = llm_providers.router_from_env()
    return _llm


def _clean_history(history) -> list:
    """Validates the chat history sent by the browser and keeps the last MEMORY_TURNS turns, shortened."""
    if not isinstance(history, list):
        return []
    turns = []
    for turn in history[-MEMORY_TURNS:]:
        if not isinstance(turn, dict):
            continue
        question = str(turn.get("question") or "").strip()[:MEMORY_QUESTION_CHARS]
        answer = str(turn.get("answer") or "").strip()
        if not question:
            continue
        if len(answer) > MEMORY_ANSWER_CHARS:
            answer = answer[:MEMORY_ANSWER_CHARS] + "..."
        turns.append({"question": question, "answer": answer})
    return turns


def _plain(text: str) -> str:
    """Lowercase letters and digits without accents, words separated by single spaces."""
    text = unicodedata.normalize("NFKD", text.lower().replace("ı", "i"))
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in text if not unicodedata.combining(c))))


def _main_documents() -> list:
    """(name, type, year or None, site) of every document in the main database, read from the file names."""
    if not os.path.exists(PROCESSED_FILES):
        return []
    with open(PROCESSED_FILES, encoding="utf-8") as f:
        names = sorted({line.strip() for line in f if line.strip()})
    documents = []
    for name in names:
        match = re.fullmatch(r"(?:(soc(?:_sp)?|pr|abe|nf|mr|mp)_)?(.*?)(?:_((?:19|20)\d\d)(?:_\d+)?)?\.\w+", name.lower())
        kind, site, year = match.groups() if match else (None, name, None)
        documents.append((name, (kind or "other").split("_")[0], int(year) if year else None,
                          re.sub(r"_(icomos|iucn)$", "", site) if kind else None))
    return documents


def _catalog_facts(wanted: dict, workspace=None, turkish=False) -> str:
    """What the catalogue says about the documents the router asked for, as text for the model."""
    type_name = {code: names[0 if turkish else 1] for code, names in DOCUMENT_TYPES.items()}

    def types(documents):
        return "; ".join(f"{n} {type_name[kind]}" for kind, n in Counter(d[1] for d in documents).most_common())

    if workspace is None:
        documents = _main_documents()
        years = [d[2] for d in documents if d[2]]
        facts = [f"Documents in the database: {len(documents)}", f"By type: {types(documents)}"]
        if years:
            facts += [f"Years: {min(years)} to {max(years)}",
                      f"Different World Heritage sites covered: about {len({d[3] for d in documents if d[3]})}",
                      "Sites with the most documents: " + ", ".join(f"{site.replace('_', ' ')} ({n})" for site, n in
                                                                   Counter(d[3] for d in documents if d[3]).most_common(5))]
        facts += ["Subject: UNESCO World Heritage sites, conservation of cultural and natural heritage, disaster and climate risk",
                  "The user is an administrator and can add PDF and DOCX files in the Database menu"]
    else:
        documents = [(name, None, None, None) for name in workspace.document_names()]
        facts = [f"Documents the user has uploaded (only these are searched): {len(documents)}",
                 "File names: " + ", ".join(d[0] for d in documents[:CATALOG_LIST_LIMIT]),
                 "The user can upload PDF and DOCX files under My Documents, from the computer or from a link",
                 workspace.space()]

    kind, name = str(wanted.get("type")), _plain(str(wanted.get("english_name") or ""))
    first, last = (wanted.get(key) if isinstance(wanted.get(key), int) else None for key in ("from", "to"))
    if wanted.get("other"):
        facts.append(f"The catalogue cannot filter by '{wanted['other']}': it knows only the type, the site name and the year of a document. "
                     "The user can ask for a site by its name instead")
    if workspace is None and kind in DOCUMENT_TYPES or name or workspace is None and (first or last):
        found, conditions = documents, []
        if workspace is None and kind in DOCUMENT_TYPES:
            found = [d for d in found if d[1] == kind]
            conditions.append(f"type is {type_name[kind]}")
        if name:
            found = [d for d in found if all(f" {word}" in f" {_plain(d[0])}" for word in name.split())]
            conditions.append(f"file name contains '{name}'")
        if workspace is None and (first or last):
            found = [d for d in found if d[2] and (first or 0) <= d[2] <= (last or 9999)]
            conditions.append(f"year is from {first or 'the beginning'} to {last or 'today'}, both included")
        facts.append(f"DOCUMENTS THE QUESTION IS ABOUT ({' and '.join(conditions)}): {len(found)}")
        if name and not found:
            facts.append(f"File names are in English, so '{name}' may be listed under another name: say that none was "
                         "found under this name and suggest asking with the English name")
        if found and workspace is None:
            facts.append(f"These by type: {types(found)}")
            facts.append("These by year: " + ", ".join(f"{year}: {n}" for year, n in
                                                       sorted(Counter(d[2] for d in found if d[2]).items())))
        if found and wanted.get("list"):
            shown = found[:CATALOG_LIST_LIMIT]
            facts.append(f"File names to list ({len(shown)} of {len(found)}):")
            facts += [f"{type_name.get(code, 'documents')}: " + ", ".join(d[0] for d in shown if d[1] == code)
                      for code in dict.fromkeys(d[1] for d in shown)]
    return "\n".join(f"- {fact}" for fact in facts)


def _route(query: str, history, llm):
    """
    Decides whether a message needs the documents at all: ("chat", None) for small talk and questions
    about the assistant, ("catalog", filters) for questions about the collection itself ("how many
    documents are there?"), which passages cannot answer, and ("search", None) for everything else and
    whenever anything goes wrong.
    """
    def check(prompt, message):
        return llm.complete([{"role": "system", "content": prompt}, {"role": "user", "content": message}],
                            model=REWRITE_MODEL, temperature=0.0, purpose="routing")

    def catalog_filters(message):
        """The filters if the question is about the collection, otherwise None."""
        kind, _, content = check(CATALOG_CHECK_PROMPT, message).partition(":")
        if kind.strip().upper() != "CATALOG":
            return None
        try:
            wanted = json.loads(content)
        except ValueError:
            wanted = None
        return wanted if isinstance(wanted, dict) else {}

    turns = _clean_history(history) if USE_CONVERSATION_MEMORY else []
    previous = turns[-1]["question"] if turns else ""
    short = len(query) <= ROUTER_MAX_CHARS
    message, continues = f'"{query}"', short and CATALOG_WORDS.search(previous)
    if continues:  # "peki 2020'den sonra?", "listele"
        message = f'"{query}" (asked after "{previous}")'
    try:
        wanted = None
        if CATALOG_WORDS.search(query):
            if len(query) <= ROUTER_MAX_CATALOG_CHARS:
                wanted = catalog_filters(message)
        elif short and not re.search(r"\d", query) and check(CHAT_CHECK_PROMPT, query).upper().startswith("CHAT"):
            return "chat", None
        elif continues:
            wanted = catalog_filters(message)
    except Exception as e:
        log.warning("Routing failed, searching the documents: %s", e)
        return "search", None
    return ("search", None) if wanted is None else ("catalog", wanted)


def _rewrite_follow_up(query: str, history, llm) -> str:
    """
    Returns a standalone version of a follow-up question that cannot be understood without the
    earlier conversation ("what about 2014?" -> "What does the 2014 report on Göreme say?").
    Returns None, so the original question is used unchanged, when the question is already
    standalone, there is no history, or anything about the rewrite looks wrong.
    """
    turns = _clean_history(history)
    if not USE_CONVERSATION_MEMORY or not turns:
        return None

    conversation = "\n\n".join(f"User: {t['question']}\nAssistant: {t['answer']}" for t in turns)
    try:
        reply = llm.complete(
            [
                {"role": "system", "content": REWRITE_PROMPT},
                {"role": "user", "content": f"Conversation:\n{conversation}\n\nLatest question: {query}"},
            ],
            model=REWRITE_MODEL,
            temperature=0.0,
            purpose="follow-up rewrite",
        )
    except Exception as e:
        log.warning("Follow-up rewrite failed, using the original question: %s", e)
        return None

    # Strict format: anything other than "REWRITE: <question>" keeps the original question
    if not reply.upper().startswith("REWRITE:"):
        log.debug("Standalone question, not rewritten")
        return None
    rewritten = reply[len("REWRITE:"):].strip().strip('"').strip()
    if (not rewritten or "\n" in rewritten
            or rewritten.casefold() == query.casefold()
            or len(rewritten) > len(query) + MAX_REWRITE_GROWTH):  # looks like an answer, not a question
        # Logs never contain the users' questions (see the privacy notice): only what happened
        log.debug("Rejected the rewrite, using the original question")
        return None
    # A useful rewrite brings back something from the conversation (a site name, topic, year...).
    # One that only adds filler words ("the", "please") would not change the search results.
    if not set(extract_terms(rewritten)) - set(extract_terms(query)):
        log.debug("The rewrite adds no new search terms, using the original question")
        return None
    log.debug("Follow-up question rewritten")
    return rewritten


def get_main_store():
    """The main document database (opened on first use)."""
    global _store_instance
    if _store_instance is None:
        _store_instance = VectorStore(db_path=DB_PATH, collection_name=COLLECTION_NAME)
    return _store_instance


def _retrieve(queries: list, search_k: int, weights: list, store, keyword_index, names_or_years_only: bool):
    """
    Candidate retrieval for one or more phrasings of the question (the first one is the main one).
    Each phrasing is searched semantically in store, and in keyword_index when one is given; all
    rankings are fused with weighted RRF. With names_or_years_only the keyword search runs only for
    phrasings that contain a year or a site/document name. Returns (ranking, candidates,
    main_query_embedding) where candidates maps chunk id -> [document, metadata, cosine (None until known)].
    """
    candidates = {}
    rankings, ranking_weights = [], []
    main_embedding = None

    for position, (text, weight) in enumerate(zip(queries, weights)):
        # Semantic search (the main query's embedding is reused later for keyword-only hits)
        try:
            embedding = store.embed_query(text)
        except Exception:
            log.exception("Could not embed the question, semantic search skipped")
            embedding = None
        if position == 0:
            main_embedding = embedding

        semantic_ranking = []
        if embedding is not None:
            results = store.search_by_embedding(embedding, top_k=search_k) or {}
            for chunk_id, doc, meta, dist in zip(results.get("ids", [[]])[0], results.get("documents", [[]])[0],
                                                 results.get("metadatas", [[]])[0], results.get("distances", [[]])[0]):
                cosine = round(1 - (dist / 2), 3)  # dist -> cosine (embeddings are normalized)
                if chunk_id in candidates and candidates[chunk_id][2] is not None:
                    cosine = max(cosine, candidates[chunk_id][2])  # relevant to at least one phrasing
                candidates[chunk_id] = [doc, meta, cosine]
                semantic_ranking.append(chunk_id)
        rankings.append(semantic_ranking)
        ranking_weights.append(weight)

        # Keyword search (BM25), only when the question names a site/document or a year:
        # for general questions exact word matches add noise rather than precision.
        if keyword_index is not None:
            specific = keyword_index.specific_terms(text) if names_or_years_only else ["(always on)"]
            if not specific:
                log.debug("No names or years in the question, keyword search skipped")
                continue
            keyword_ranking = []
            for hit in keyword_index.search(text, k=search_k):
                candidates.setdefault(hit["id"], [hit["text"], hit["metadata"], None])
                keyword_ranking.append(hit["id"])
            rankings.append(keyword_ranking)
            ranking_weights.append(weight)
            log.debug("Hybrid search: semantic=%d keyword=%d overlap=%d", len(semantic_ranking),
                      len(keyword_ranking), len(set(semantic_ranking) & set(keyword_ranking)))

    if len(rankings) == 1:
        ranking = rankings[0]  # semantic search only, same order as before
    else:
        ranking = _reciprocal_rank_fusion(rankings, k=RRF_K, weights=ranking_weights)[:search_k]
    return ranking, candidates, main_embedding


# (Turkish, English)
NO_CONTEXT_ANSWER = ("Veritabanında sorunuzla ilgili bir belge bulunamadı.",
                     "No relevant documents were found in the database for your query.")
NO_WORKSPACE_CONTEXT_ANSWER = ("Belgelerinizde bu soruyla ilgili bir bölüm bulunamadı.",
                               "No relevant passages were found in your documents for this question.")
# Only messages with one of these words can be about the collection itself: "how many reports" is,
# "how many sites" is not (Turkish and English)
CATALOG_WORDS = re.compile(r"\b(belge|dok[uü]man|dosya|rapor|plan|aday|veri ?taban|koleksiyon|ar[sş]iv|y[uü]kle|kota|yerim|"
                           r"document|file|report|nomination|evaluation|database|collection|archive|upload|quota|storage|space)",
                           re.IGNORECASE)

TURKISH_WORDS = set("""peki sonra önce teşekkürler ve ile için hakkında bir bu şu ne nedir neler nelerdir nasıl nasil neden niçin niye hangi hangileri kim
    kaç nerede nerededir var mı mi mu mü mıdır midir göre olan olarak bana bilgi ver anlat açıkla listele özetle
    selam merhaba sen ben siz naber iyi evet hayır tamam""".split())
ENGLISH_WORDS = set("""the of and or to in for with about what which who when where why how is are was were do does did can
    there any me tell explain list give summarize describe""".split())


def _is_turkish(question):
    """Judged by the common words; only without any of them by the letters, because English questions
    contain Turkish place names too (Göreme)."""
    words = re.findall(r"\w+", question.replace("İ", "i").lower())
    turkish, english = (sum(word in known for word in words) for known in (TURKISH_WORDS, ENGLISH_WORDS))
    if turkish != english:
        return turkish > english
    return bool(re.search("[çğıöşü]", question.replace("İ", "ı").lower()))


def ask(query: str, top_k: int = None, initial_k: int = None, model: str = None, history: list = None,
        workspace=None) -> dict:
    """
    Runs the full pipeline (see ask_stream) and returns the complete answer at once:
    {"answer", "sources", "structured_sources", "context", "rewritten_query"}
    Used by the evaluation scripts and anywhere the answer is not shown while it is written.
    """
    result = ask_stream(query, top_k=top_k, initial_k=initial_k, model=model, history=history, workspace=workspace)
    result["answer"] = "".join(result.pop("answer_stream"))
    return result


def ask_stream(query: str, top_k: int = None, initial_k: int = None, model: str = None, history: list = None,
               workspace=None) -> dict:
    """
    Full RAG pipeline with a streamed answer:
    Small talk and questions about the collection itself ("how many documents are there?") are
    answered at once, without the steps below (see _route).
    0. Follow-up rewriting (only for questions that cannot be understood without the history)
    1. Candidate retrieval: semantic search (+ keyword search fused with RRF when USE_HYBRID is on)
    2. Reranking (high precision, when USE_RERANKER is on)
    3. Context building
    4. LLM call, streamed (Cloudflare / Groq fallback chain, see llm_providers.py)

    Steps 0-3 run before this function returns. The answer is returned as "answer_stream", an
    iterator that yields text pieces as the LLM writes them (the LLM request starts on first read):
    {"answer_stream", "sources", "structured_sources", "context", "rewritten_query", "answered_by"}
    "answered_by" is a list that receives the provider and model when the answer starts.

    history: previous turns of the chat, oldest first: [{"question": ..., "answer": ...}, ...]
    workspace: search a user's or guest's own documents instead of the main database
               (a workspaces.Workspace: vector_store(), keyword_index(), source_url(), document_names(), space())
    """
    # Read the module-level values on every call (so changes from the UI apply immediately)
    if top_k is None:
        top_k = TOP_K
    if initial_k is None:
        initial_k = INITIAL_TOP_K
    # Only allow known models; anything else (e.g. a stale value from the UI) falls back to the default
    if model is None or (model not in AVAILABLE_MODELS and model != LLM_MODEL):
        model = LLM_MODEL

    global _reranker_instance

    # LLM providers (Cloudflare / Groq fallback chain); fails early if none is configured in .env
    llm = _get_llm()

    route, wanted = _route(query, history, llm)
    if route != "search":
        turkish = _is_turkish(query)
        prompt, message = CHAT_PROMPT, query
        if route == "catalog":
            prompt = CATALOG_PROMPT
            message = f"Catalogue facts:\n{_catalog_facts(wanted, workspace, turkish)}\n\nQuestion: {query}"
        if turkish:
            message += "\n\n(Answer in Turkish.)"
        answered_by = [route]
        answer_stream = llm.stream([{"role": "system", "content": prompt}, {"role": "user", "content": message}],
                                   model=model, temperature=TEMPERATURE, on_start=answered_by.append)
        return {"answer_stream": answer_stream, "sources": [], "structured_sources": [], "context": "",
                "rewritten_query": None, "answered_by": answered_by}

    # 0. Conversation memory: a follow-up such as "what about 2014?" becomes a standalone question.
    # Only then is the original wording searched too, at a lower weight, as a safety net in case
    # the rewrite drifted from what the user meant.
    rewritten = _rewrite_follow_up(query, history, llm)
    search_query = rewritten or query
    if rewritten:
        queries, weights = [rewritten, query], [1.0, ORIGINAL_QUERY_WEIGHT]
    else:
        queries, weights = [query], [1.0]

    # 1. Candidate retrieval, in the main database or in the user's own documents
    if workspace is None:
        store = get_main_store()
        keyword_index = _get_keyword_index() if USE_HYBRID else None
        names_or_years_only = HYBRID_ONLY_WITH_NAMES_OR_YEARS
        source_url, no_context_answer = main_source_url, NO_CONTEXT_ANSWER
    else:
        store = workspace.vector_store()
        keyword_index = workspace.keyword_index() if USE_HYBRID else None
        # A personal collection is small and its file names say nothing about the content, so the
        # keyword search always runs; chunks it adds still have to pass the score threshold.
        names_or_years_only = False
        source_url, no_context_answer = workspace.source_url, NO_WORKSPACE_CONTEXT_ANSWER

    # Without the reranker fetch TOP_K directly; with it, fetch the larger INITIAL_TOP_K candidate set.
    search_k = initial_k if USE_RERANKER else top_k
    ranking, candidates, query_embedding = _retrieve(queries, search_k, weights, store, keyword_index,
                                                     names_or_years_only)

    reranked_results = []
    if ranking:
        if USE_RERANKER:
            # 2. Reranking
            if _reranker_instance is None:
                from sentence_transformers import CrossEncoder
                _reranker_instance = CrossEncoder(RERANKER_MODEL)

            cross_inp = [[search_query, candidates[chunk_id][0]] for chunk_id in ranking]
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
                missing_chunks = {chunk_id: candidates[chunk_id][0] for chunk_id in missing}
                similarities = (store.cosine_similarities(query_embedding, missing_chunks)
                                if query_embedding is not None else {})
                for chunk_id in missing:
                    candidates[chunk_id][2] = similarities.get(chunk_id, 0.0)
            reranked_results = [tuple(candidates[chunk_id]) for chunk_id in selected]

    # 2.5. Temporal filtering — year-based Python filter
    year_range = _extract_year_range(search_query)
    if year_range:
        filtered = _filter_by_year(reranked_results, year_range)
        if filtered:  # Apply only if something survives the filter; otherwise keep the original list
            reranked_results = filtered

    # 3. Context + sources
    context, sources, structured_sources = build_context(reranked_results, source_url)

    answered_by = []
    if not context:
        # Nothing relevant was found, so no LLM call is needed
        answer_stream = iter([no_context_answer[0 if _is_turkish(query) else 1]])
    else:
        # 4. Build the prompt (the standalone question, so the answer model needs no history)
        user_message = f"""Context Documents:
{context}

Question: {search_query}"""
        if _is_turkish(query):  # the documents are mostly English and the model tends to follow them
            user_message += "\n\n(Answer in Turkish. Cite every fact taken from the documents as [Source N, Page N].)"

        # 5. LLM call, streamed; the first provider in the fallback chain that can answer is used
        answer_stream = llm.stream([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": user_message},
        ], model=model, temperature=TEMPERATURE, on_start=answered_by.append)

    return {
        "answer_stream":      answer_stream,
        "sources":            sources,
        "structured_sources": structured_sources,
        "context":            context,
        "rewritten_query":    rewritten,
        "answered_by":        answered_by,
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
            result = ask_stream(query)
            print("\n" + "─" * 60)
            print("ANSWER:")
            for piece in result["answer_stream"]:
                print(piece, end="", flush=True)
            print("\n\nSOURCES:")
            for src in result["sources"]:
                print(f"  • {src}")
            print("─" * 60)
        except Exception as e:
            import traceback
            print(f"\n[DETAILED ERROR REPORT]")
            traceback.print_exc()
            print("─" * 60)
