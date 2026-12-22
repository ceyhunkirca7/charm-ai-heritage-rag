# CHaRM-AI — Question Answering for Cultural Heritage and Risk Management 🏛️

CHaRM-AI answers questions about a large collection of cultural heritage documents: UNESCO World Heritage nomination files, state of conservation and periodic reports, ICOMOS charters and disaster risk management studies. That is about 11,000 documents, split into about 2 million text passages.

It is a **Retrieval-Augmented Generation (RAG)** system. For every question it first finds the most relevant passages in the documents, then lets a language model write the answer from those passages only. Each statement in the answer cites its source document and page (`[Source 3, Page 11]`), and the sources open the original PDF at that page.

**Live site:** https://charmai.com.tr · **Demo video:** https://www.youtube.com/watch?v=ZNL_4c0UVZw

Graduation project, Department of Computer Engineering, Yildiz Technical University.

---

## 🧩 System at a glance
```text
Browser ──HTTPS──► Caddy ──► Flask web app (waitress)
                               ├── RAG engine ──► ChromaDB (vectors) + SQLite FTS5 (keywords)
                               │                   bge-m3 embeddings, optional reranker (on CPU)
                               ├── LLM providers ──► Cloudflare Workers AI / Groq (gpt-oss)
                               ├── accounts and personal document workspaces (SQLite)
                               └── ingestion worker: turns uploaded documents into searchable passages
```
Everything except answer generation runs on our own server: the documents, both search indexes and the embedding model. Only the question, the last few messages of the chat and the passages selected for it are sent to the language model.

---

## 🔎 How a question is answered
```text
question ──► small talk? answer it at once                              (short messages only)
        ──► about the collection ("how many reports since 2015?")? count in the catalogue instead of searching
        ──► follow-up? rewrite it into a standalone question          (gpt-oss-20b, only when needed)
        ──► semantic search: bge-m3 embedding ──► ChromaDB
        ──► keyword search: BM25 in SQLite FTS5                         (only if the question has a name or a year)
        ──► merge both rankings (Reciprocal Rank Fusion)
        ──► keep the best passages: similarity threshold, or reranker
        ──► year filter                                                 (only for questions like "in the last 10 years")
        ──► gpt-oss writes the answer from these passages, with citations, streamed to the browser
```

**1. Understanding follow-up questions.** A question like "what about 2014?" means nothing without the chat before it. Such questions are rewritten into a standalone question ("What does the 2014 report on Göreme say?") by gpt-oss-20b, which sees the last 3 questions and answers. Questions that already make sense on their own are never changed. A rewrite is thrown away if it looks like an answer, or if it adds no new search terms (a site name, a year, a topic). The rewritten question is searched together with the original wording, which gets half the weight.

**2. Semantic search.** The question is turned into a vector by **BAAI/bge-m3**, a multilingual embedding model, so Turkish and English questions both find the English documents. **ChromaDB** returns the passages whose vectors are closest in meaning (cosine similarity).

**3. Keyword search.** Embeddings capture meaning well but miss exact tokens: site names, years, document codes. When the question contains such a name or a year ("Göreme", "Burra Charter 1979"), the same passages are also searched in a **SQLite FTS5** full-text index ranked with **BM25**. The file names are indexed too, because they usually contain the site name and year. General questions skip this step, since it would not improve them. Very common words (found in more than 10% of passages) are left out of the keyword query, which keeps it to milliseconds.

**4. Merging the rankings.** The two ranked lists are merged with **Reciprocal Rank Fusion**: each passage scores Σ weight / (60 + its rank in each list). A passage that ranks well in both lists rises to the top.

**5. Choosing the passages.** Two modes, switchable in the RAG settings:
- **Default:** the best 15 passages, each with a cosine similarity of at least 0.50 to the question.
- **Reranker:** 40 candidates are re-scored by a cross-encoder (**BAAI/bge-reranker-v2-m3**), which reads the question and the passage together. The best 15 with a score above -2.0 are kept. It is more precise but slower on CPU.

**6. Time filter.** Questions such as "in the last 10 years", "since 2015" or "between 2010 and 2020" keep only the passages whose document year (from the file name) falls in that range. Passages from documents without a year in their name are kept.

**7. Writing the answer.** The selected passages go to the language model, each with a header such as `[Source 3: <file>, Page 11]`. The instructions are to answer only from these passages, to cite them inline with exactly those numbers, and to say so when the documents do not cover the question. Temperature is 0, so answers do not drift. If no passage passes the threshold, the model is not called at all and the user is told that the documents do not cover the topic.

**8. Streaming and sources.** The answer appears word by word while the model is still writing it (Server-Sent Events). Below it, the sources are listed with their pages and links to the original PDF.

### 🔀 Language models and fallback
Answers come from OpenAI's open-weight **gpt-oss-20b** and **gpt-oss-120b**, served by two providers, each with its own free quota. Requests go down a fallback chain, and the model selected in the interface is tried first:

| Order | Provider / model | Free quota |
|---|---|---|
| 1 | Cloudflare Workers AI, gpt-oss-20b | about 110 questions per day |
| 2 | Groq, gpt-oss-20b | about 1 question per minute, 44 per day |
| 3 | Groq, gpt-oss-120b | same, counted separately |

When a provider's limit is used up, it is down, or it rejects the key, the next one answers. A provider that hit its limit is skipped until the limit resets, so later questions do not wait for it. Switching happens only before the first word of an answer appears.

---

## 📥 How documents become searchable
```text
PDF / DOCX ──► text per page ──► clean ──► split into passages ──► bge-m3 vectors ──► ChromaDB
                                                                └─────────────────────► keyword index
```
1. **Reading:** PDFs are read page by page with **pdfplumber**, with **pypdf** as a fallback when pdfplumber finds no pages. Word files are read with **python-docx**. Page numbers are kept for the citations.
2. **Cleaning:** repeated whitespace and broken characters left over from PDF extraction are removed.
3. **Splitting:** the text is split into passages of up to 1,000 characters with a 150-character overlap, preferably at paragraph, line and sentence boundaries (LangChain `RecursiveCharacterTextSplitter`). The overlap keeps a sentence that crosses a boundary readable in both passages.
4. **Indexing:** each passage is embedded with bge-m3 and stored in ChromaDB with its file name and page. The same passage goes into the keyword index. Every stored batch is checked, and a batch that failed is rolled back and reported instead of being silently skipped.

Admins add documents in the **Database** menu, as files or as links. A single background worker processes the uploads of all accounts one at a time, taking turns between accounts, so one large upload does not hold everyone else back. Questions get the CPU before uploads.

---

## 👥 Accounts and personal workspaces
| | Admin | User | Guest |
|---|---|---|---|
| Created by | the command line only | signing up | "Continue as guest", one click |
| Main document collection | ✅ questions, uploads, settings | ❌ | ❌ |
| Own documents (My Documents) | — | ✅ up to 1 GB | ✅ up to 100 MB |
| Account kept | until deleted | until deleted | 24 hours |

Users and guests never see the main collection. Under **My Documents** they upload their own PDF/DOCX files, or add one from a link. Those files go through the same pipeline into a vector collection and keyword index of their own, and their questions are answered from those files only. Each account has a storage limit and a passage limit, since passages are what cost CPU time and memory. A guest's documents are deleted when the guest logs out or after 24 hours.

When a document is added from a link, the server downloads it. Links to local or private network addresses are refused (SSRF protection), redirects are checked one by one, and the download stops at the size limit or as soon as the file turns out not to be a PDF or DOCX.

---

## 🔐 Security and privacy
- Passwords are stored only as salted **scrypt** hashes. The session is a signed cookie that page scripts cannot read.
- Wrong passwords, sign-ups and guest sessions are rate-limited per address. Users and guests also have an hourly question limit, so nobody can use up the language model's free quota with automated questions.
- Requests sent from other websites are refused (Origin check). A Content-Security-Policy blocks inline scripts and other sites' files, so all icons, fonts and scripts are served from the site itself. HTTPS is enforced (HSTS).
- Every route states which roles may use it, and a route without that statement is refused for everyone.
- Users' and guests' chat history stays in their browser. An admin's chats are kept on the server, so the account shows them on every device; other admins cannot see them. Only when someone likes or dislikes an answer is that question and answer stored, for the admins to review. Questions are never written to the server's logs.
- The privacy notice (KVKK) and terms of use are at [/legal](https://charmai.com.tr/legal), in Turkish and English. Signing up requires accepting them.

---

## 🛠️ Technologies
| Part | Used |
|---|---|
| Embeddings | BAAI/bge-m3 (multilingual), via sentence-transformers / LangChain, on CPU |
| Vector database | ChromaDB (HNSW index) |
| Keyword search | SQLite FTS5 with BM25 |
| Reranker (optional) | BAAI/bge-reranker-v2-m3, cross-encoder/ms-marco-MiniLM-L-6-v2 |
| Language models | gpt-oss-20b / gpt-oss-120b on Cloudflare Workers AI and Groq |
| Document reading | pdfplumber, pypdf, python-docx, LangChain text splitter |
| Backend | Python 3.13, Flask, waitress |
| Frontend | HTML, CSS, plain JavaScript; Turkish and English interface |
| Hosting | Docker Compose and Caddy (automatic HTTPS) on an Ubuntu server in Germany |
| Evaluation | RAGAS, LLM-as-a-judge |

---

## 🌐 Deployment
The site runs on an Ubuntu server with Docker Compose in two containers:
- **app:** the Flask app on waitress, as one process with 16 threads. It must stay one process, because the upload queue lives inside the app and ChromaDB cannot be shared safely between processes.
- **Caddy:** receives the visitors over HTTPS, gets and renews the certificate by itself, and redirects `www` to the main address.

The image holds only the code. The databases, the documents and the accounts live in folders on the server, so a code update does not touch them. The accounts and the admins' chats are copied every day to `user_data/backups`, where the copies are kept for 14 days. API keys and settings come from a `.env` file that is not in the repository.

```bash
git pull && docker compose up -d --build                                  # update to the latest code
docker compose exec app python scripts/manage_users.py add-admin <name>   # create an admin account
tail -f user_data/logs/charm.log                                          # follow the log
```

---

## 📊 Evaluation
- **RAGAS:** faithfulness (is the answer supported by the passages?), answer relevancy and context precision, measured on a set of questions (`evaluation/evaluate_ragas.py`).
- **Blind LLM judge:** an independent model (gpt-oss-120b) scores each question, its passages and its answer without seeing the RAGAS scores. The two sets of scores are then compared (`evaluation/manual_eval.py`).
- **Unit tests:** `python -m unittest discover -s tests`. These need no models, API keys or network.

The results are discussed in the project report (`docs/report.pdf`).

---

## 📁 Repository structure
```text
.
├── src/
│   ├── app.py                  # Web server and API
│   ├── rag_engine.py           # Question answering pipeline: rewrite, search, fusion, reranking, answer
│   ├── vector_store.py         # ChromaDB and bge-m3 embeddings
│   ├── keyword_index.py        # BM25 keyword index (SQLite FTS5)
│   ├── llm_providers.py        # Fallback chain over Cloudflare Workers AI and Groq
│   ├── document_processor.py   # Reading PDF/DOCX and splitting into passages
│   ├── ingest.py               # Command-line ingestion of a data/ folder
│   ├── ingest_queue.py         # Background worker for uploads
│   ├── auth.py, web_auth.py    # Accounts, sign-in, limits and per-route access rules
│   ├── workspaces.py           # Users' and guests' own documents
│   ├── link_download.py        # Safe downloads from links
│   └── static/, templates/     # Interface (Turkish/English) and the privacy notice
├── scripts/                    # Account management, keyword index build, database download
├── evaluation/                 # RAGAS and LLM-judge evaluation, question sets
├── tests/                      # Unit tests
├── docs/                       # Report, poster, interface design
├── Dockerfile, docker-compose.yml, Caddyfile   # Deployment
└── requirements.txt
```
