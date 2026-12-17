# CHaRM-AI — RAG Question Answering for Cultural Heritage 🏛️
charmai.com.tr

CHaRM-AI is a **Retrieval-Augmented Generation (RAG)** system for asking questions about a large collection of cultural heritage documents: UNESCO World Heritage nomination files, state of conservation and periodic reports, ICOMOS charters, and disaster risk management studies (about 2 million text chunks).

Answers are generated only from the retrieved documents and cite their sources inline (`[Source 3, Page 11]`), with links to the original PDF pages.

The stack:
- **BAAI/bge-m3:** multilingual embeddings (English and Turkish questions).
- **ChromaDB:** local vector search.
- **SQLite FTS5:** keyword (BM25) search.
- **BAAI/bge-reranker-v2-m3:** optional cross-encoder reranking.
- **OpenAI gpt-oss-20b / gpt-oss-120b, served by Cloudflare Workers AI and Groq:** answer generation.

**Live site:** https://charmai.com.tr. Sign up, or continue as a guest, to ask questions about your own documents; the main document collection is open to admins only.

Demo presentation video: https://www.youtube.com/watch?v=ZNL_4c0UVZw

## 🚀 Features
- **Web UI:** Flask-based chat interface (English / Turkish) with chat history, model selection, document management and RAG settings.
- **Accounts:** Sign-in page with three roles: admins (created from the command line) work with the main document database, users sign up themselves, and guests get a 24-hour session in one click. See [Accounts and sign-in](#-accounts-and-sign-in).
- **Own documents for users and guests:** Users and guests never see the main database. They upload their own PDF/DOCX files under **My Documents** and their questions are answered from those files only, with storage and processing limits per account. See [Own documents](#-own-documents-users-and-guests).
- **Hybrid Retrieval:** Semantic search (bge-m3) is combined with keyword search (BM25) using Reciprocal Rank Fusion. Keyword search runs only when the question contains a year or a site/document name ("Göreme", "Burra Charter 1979"), where exact matching helps most; general questions use semantic search alone.
- **Conversation Memory:** Follow-up questions that cannot be understood on their own ("what about the 2014 report?") are rewritten into standalone questions using the last turns of the chat. Standalone questions are never changed.
- **Streaming Answers:** The answer appears in the chat while the LLM is still writing it (Server-Sent Events).
- **Provider Fallback:** The same gpt-oss models are served by Cloudflare Workers AI and Groq, each with its own free quota. When one provider's limit is used up or it is down, the next one answers; a provider that hit its limit is skipped until the limit resets.
- **Optional Reranker:** Switch between plain cosine similarity and cross-encoder reranking for higher context precision.
- **Document Ingestion:** Upload `.pdf` / `.docx` files or paste a link to one in the UI (downloaded safely: links to local or private network addresses are refused); the documents are parsed, chunked, embedded and added to both indexes. Failed batches are rolled back and reported instead of being silently skipped. One background worker processes the uploads of all accounts in turns, and questions get the CPU before uploads.
- **Year-Aware Filtering:** Questions such as "in the last 10 years" or "between 2010 and 2020" filter the sources by the year in their file name.
- **Evaluation:** RAGAS metrics (faithfulness, answer relevancy, context precision) and a blind LLM-judge evaluation.

## 🔎 How a question is answered
```text
question ──► (follow-up?) rewrite into a standalone question        gpt-oss-20b, only when needed
        ──► semantic search (bge-m3 + ChromaDB)
        ──► keyword search (BM25), only if the question has a name or a year
        ──► fuse the rankings (Reciprocal Rank Fusion)
        ──► reranker (optional) or cosine-similarity threshold
        ──► top chunks as context ──► gpt-oss answer, streamed with inline citations
                                       (Cloudflare 20b ─► Groq 20b ─► Groq 120b, first one available)
```

---

## 🛠️ Installation

**Requirements:** Python 3.13 (other recent 3.x versions may work), a [Groq API key](https://console.groq.com/) and/or a [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/get-started/rest-api/) account ID + API token (see [LLM providers](#-llm-providers-and-fallback)), and at least **16 GB RAM** for the full database (32 GB recommended; the vector index alone is about 7.5 GB).

**1. Clone the repository:**
```bash
git clone https://github.com/ceyhunkirca7/charm-ai-heritage-rag.git
cd charm-ai-heritage-rag
```

**2. Create a virtual environment and install the dependencies:**
```bash
python -m venv venv
# Windows
venv\Scripts\activate
# macOS / Linux
source venv/bin/activate

pip install -r requirements.txt
```
*On Windows, if PowerShell refuses to run `Activate.ps1` (execution policy), skip activation and call the interpreter directly: `.\venv\Scripts\python.exe src/app.py`.*

**3. Create a `.env` file in the project root:**
```env
GROQ_API_KEY=your_groq_api_key_here
CLOUDFLARE_ACCOUNT_ID=your_cloudflare_account_id
CLOUDFLARE_API_TOKEN=your_workers_ai_api_token

# Optional
OPENAI_API_KEY=your_openai_api_key_here   # only for the RAGAS evaluation
HF_TOKEN=your_huggingface_token_here      # only for scripts/download_chroma_db.py
LLM_MODEL=openai/gpt-oss-20b              # default answer model (or openai/gpt-oss-120b)
LLM_REASONING_EFFORT=low                  # low | medium | high
REWRITE_MODEL=openai/gpt-oss-20b          # model that rewrites follow-up questions
LLM_FALLBACK_CHAIN=cloudflare:openai/gpt-oss-20b,groq:openai/gpt-oss-20b,groq:openai/gpt-oss-120b
APP_HOST=127.0.0.1                        # keep on localhost; on a server, put a reverse proxy with HTTPS in front
SECRET_KEY=a_long_random_string           # signs the sign-in cookie; generated into user_data/ when not set
ALLOW_REGISTRATION=true                   # sign-up on the sign-in page (false: only admins create accounts)
ALLOW_GUESTS=true                         # "Continue as guest" button
SESSION_COOKIE_SECURE=false               # true when the site is served over HTTPS
TRUSTED_PROXY_COUNT=0                     # 1 behind one reverse proxy (e.g. nginx), so limits see real client addresses
USER_DATA_DIR=user_data                   # where accounts and users' own documents are stored
DOMAIN=qa.example.org                     # Docker deployment only: the site's domain name (see Deployment)
QUOTA_USER_MB=1024                        # users' own documents: total size of their files
QUOTA_USER_CHUNKS=150000                  #   ... and the chunks those files may be split into
QUOTA_USER_FILE_MB=50                     #   ... and the largest single file
QUOTA_GUEST_MB=100                        # the same for guests
QUOTA_GUEST_CHUNKS=15000
QUOTA_GUEST_FILE_MB=20
```

The embedding model (bge-m3, about 4.3 GB) is downloaded from Hugging Face on the first question; the reranker model is downloaded only if the reranker is switched on.

### 🔀 LLM providers and fallback
At least one provider is needed; with both, the free quotas add up. Requests go down the fallback chain (`LLM_FALLBACK_CHAIN`, default below) and the model selected in the UI is tried first:

| Order | Provider / model | Free quota (December 2026) |
|---|---|---|
| 1 | Cloudflare Workers AI, gpt-oss-20b | 10,000 neurons per day, about 110 questions; resets at 00:00 UTC |
| 2 | Groq, gpt-oss-20b | 8,000 tokens per minute, 200,000 per day: about 1 question per minute, 44 per day |
| 3 | Groq, gpt-oss-120b | same limits as above, counted separately |

- A provider that answers HTTP 429 (limit reached) is skipped until its limit resets: the provider's `retry-after` time, or 00:00 UTC for Cloudflare's daily allocation. Network errors and 5xx skip it for 30 seconds, a rejected API key for 10 minutes.
- Switching happens only before the first word of an answer is shown; an answer that breaks off halfway is reported as an error.
- Providers without credentials in `.env` are left out of the chain.
- Do not rotate several free accounts of the same provider to get around its limits: Groq's acceptable use policy forbids it, and limits are counted per organization, not per API key.

**Cloudflare setup:** in the Cloudflare dashboard open *Workers AI* → *Use REST API*, create a token with the *Workers AI* template, and copy the token and the account ID shown on the same page into `.env`. Cloudflare does not use Workers AI prompts for training.

---

## 📂 Building the Database

The repository does not contain documents or databases. Choose one of these options.

**Option A: Download the prebuilt database**
```bash
python scripts/download_chroma_db.py
```
This downloads the ChromaDB database from the Hugging Face dataset `ceyhunkirca7/chroma-db` into `chroma_db_download/`. An existing `chroma_db/` is never overwritten. It needs `HF_TOKEN` and access to the dataset. Rename the folder to `chroma_db/`, then build the keyword index (see below).

**Option B: Ingest your own documents via the web UI**
Start the app (see Usage) and use the **Database** menu to upload PDF/DOCX files or paste links to them.

**Option C: Ingest your own documents via the terminal**
Put the documents in a `data/` folder in the project root, then run:
```bash
python src/ingest.py
```
Processed files are recorded in `processed_files.log`. Files that fail are not recorded, so the next run retries them.

**Keyword index for hybrid search**
Documents added with options B and C go into the keyword index automatically. For a downloaded or older `chroma_db/`, build it once:
```bash
python scripts/build_keyword_index.py
```
This copies the chunk texts from ChromaDB into `keyword_index/keyword_index.sqlite3` (about 2.8 GB, no re-embedding; about 6 minutes for 2 million chunks). Until the index exists, the app uses semantic search only.

---

## 💡 Usage

### 🌐 Web interface
Create an admin account once (you are asked for the password at a hidden prompt):
```bash
python scripts/manage_users.py add-admin <username>
```
Then start the app:
```bash
python src/app.py
```
Open `http://127.0.0.1:5000` and sign in. The models are loaded when the first question is asked, so the first answer takes longer.

### 🔐 Accounts and sign-in
| | Admin | User | Guest |
|---|---|---|---|
| Created by | `scripts/manage_users.py` only | signing up on the sign-in page | "Continue as guest" (one click, no password) |
| Main document database: questions, upload, delete, RAG settings | ✅ | ❌ | ❌ |
| Own documents (My Documents): questions, upload, delete | — | ✅ 1 GB | ✅ 100 MB, deleted with the session |
| Account kept | until deleted | until deleted | 24 hours, or until the guest logs out |
| Sign-in lasts | 1 day | 30 days | 24 hours |

**Managing accounts:** `python scripts/manage_users.py` with `add-admin`, `add-user`, `list`, `set-password`, `set-role`, `set-quota`, `delete` or `purge-guests` (`--help` for details). Passwords are typed at a hidden prompt, never as an argument.

**How sign-in is protected:**
- Passwords are stored only as salted scrypt hashes in `user_data/users.db`.
- The session is a signed cookie that page scripts cannot read (HttpOnly, SameSite=Lax). It is signed with `SECRET_KEY`, or with a key generated into `user_data/.secret_key` on the first start. Changing an account's password or role, or deleting it, signs it out at once.
- After 5 wrong passwords for one username from one address (or 20 from one address in total), sign-in is blocked for 15 minutes. Each address can create 5 accounts and 20 guest sessions per hour.
- Requests that change something are refused when another website sends them (Origin check), and the pages cannot be shown inside other sites' frames.
- The pages load scripts, styles, fonts and images only from the site itself: the Lucide icons and the Inter font are served from `src/static/vendor/`, and a Content-Security-Policy blocks inline scripts and other sites' files. Over HTTPS, browsers are also told to stay on HTTPS (HSTS).
- Every route states which roles may use it; a route without that statement is refused for everyone.
- Each account's chat history is kept separately in the browser. Chats saved before accounts existed move to the first admin who signs in on that browser.
- `user_data/` is git-ignored. Never commit or share it: the key in it can sign in as anyone, and it holds the users' uploaded documents.

**Privacy notice and terms of use:** `/legal` shows the privacy notice (KVKK aydınlatma metni) and the terms of use in Turkish or English (`src/templates/legal.html`); the sign-in page and the user menu link to it. Signing up needs the terms accepted (the account's creation time records when); continuing as a guest accepts them too. The questions never go into the server's log. When the app changes what it stores or where it sends data, update the texts as well.

### 📄 Own documents (users and guests)
Users and guests upload PDF/DOCX files, or add one from a link, under **My Documents** in the sidebar. Each file is split into chunks and embedded in the background; the list shows its state (waiting, processing with a percentage, ready, or failed with the reason). Questions are answered from the account's ready documents only, and source links open the uploaded file at the cited page. Until a document is ready, questions are refused with an explanation.

**Limits.** Two limits apply to each account, and whichever is reached first counts:

| | User | Guest |
|---|---|---|
| Total size of the uploaded files | 1 GB | 100 MB |
| Chunks (the pieces the files are split into) | 150,000 | 15,000 |
| Largest single file | 50 MB | 20 MB |

File size alone does not say how much work a document is: a text-heavy file gives many more chunks than a scanned one of the same size, and chunks are what cost CPU time to embed and memory to search. The defaults can be changed in `.env` (`QUOTA_*`), and for one account from the command line:
```bash
python scripts/manage_users.py set-quota <username> 5GB             # chunks grow with the size: 750,000
python scripts/manage_users.py set-quota <username> 5GB --chunks 500000
python scripts/manage_users.py set-quota <username> default         # back to the .env limits
python scripts/manage_users.py list                                 # shows the space used and the limit
```

**What is checked on upload:** only `.pdf` and `.docx`; the content must really be a PDF or a Word document (a DOCX whose text part claims more than 200 MB is refused as a likely zip bomb); the size limits above; and no two documents of one account with the same name. Uploaded files are stored under a random name, never under the name they were uploaded with.

**Documents from links.** Pasting a link (for example `https://whc.unesco.org/document/153260`) makes the server download the file, so the download is guarded against requests to addresses only the server can reach (SSRF), such as the app itself, the local network or a cloud metadata service (`src/link_download.py`):
- only `http://` and `https://` links on the standard ports 80 and 443, without a user name or password;
- the host name is looked up once and every address it has must be a public internet address; the connection then goes to exactly that address (HTTPS still checks the certificate against the host name), so the name cannot point somewhere else between the check and the download;
- redirects are followed one by one, at most 5, and each new address is checked again;
- the download stops at the account's per-file limit or its free space (also for compressed answers), after 2 minutes, or as soon as the first bytes show it is not a PDF or DOCX (for example a web page);
- the file name comes from the server (`Content-Disposition`) or the link; the file then gets the same checks as an uploaded one.

An account may add 20 documents from links per hour, and at most 3 downloads run at once on the server. The admin's link upload to the main database uses the same protection, with a 500 MB / 10 minute limit.

**Deleting.** Deleting a document removes its file and all its chunks. A guest's documents are deleted when the guest logs out or the 24 hours are over. Documents of accounts deleted with `manage_users.py` are removed by the web app when it starts and every 15 minutes while it runs.

**Storage** (inside `user_data/`): `workspaces.db` (the documents and the per-account limits), `workspaces/<account id>/` (the uploaded files and the account's keyword index) and `workspace_vectors/` (one Chroma database with one collection per account).

### 💻 Terminal chat
```bash
python src/rag_engine.py
```

### 📊 Automated evaluation (RAGAS)
```bash
python evaluation/evaluate_ragas.py
```
Questions are read from `evaluation/datasets/question_answering.xlsx`; results are written to `evaluation/results/`. Uses `gpt-4o-mini` (OpenAI) as the RAGAS judge.

### 🧑‍⚖️ Blind LLM-judge evaluation
```bash
python evaluation/manual_eval.py
```
Takes a RAGAS result file, hides its scores, and has an independent judge model (`openai/gpt-oss-120b` via Groq) score each question, context and answer. Both sets of scores are then merged into a comparison table.

### ✅ Tests
```bash
python -m unittest discover -s tests -v
```
The unit tests use small fakes and temporary databases: no models, API keys or network are needed.

---

## 🐳 Deployment on a server (Docker)

`docker-compose.yml` runs the app behind [Caddy](https://caddyserver.com/), which gets and renews the HTTPS certificate by itself. The image holds only the code: the databases, documents and accounts stay in folders next to `docker-compose.yml`. The steps are written for Ubuntu 24.04 on x86-64 with at least 16 GB RAM, as root, and need a domain name.

**1. On the server: install Docker and get the code**
```bash
apt update && apt install -y git docker.io docker-compose-v2 docker-buildx
git clone https://github.com/ceyhunkirca7/charm-ai-heritage-rag.git charm-ai
```

**2. On your computer: copy the databases, the documents and `.env`** (stop the app first; run it in the project folder):
```powershell
scp -C -r chroma_db keyword_index data processed_files.log .env root@SERVER_IP:charm-ai/
```
This is about 23 GB, so it can take hours on a home connection. If it breaks off, run it again.

**3. On the server: add the domain and give the folders to the app**
```bash
cd charm-ai
printf '\nDOMAIN=qa.example.org\n' >> .env     # your domain name
mkdir -p chroma_db keyword_index data user_data && touch processed_files.log
chown -R 1000:1000 chroma_db keyword_index data user_data processed_files.log
```
The app runs as user id 1000 in its container, so these must belong to it. Before the first start, point the domain's DNS A records (the domain itself and `www`) to the server's IP address, so that Caddy can get the certificates; `www.<domain>` moves to the main address.

**4. Start, and create the admin account**
```bash
docker compose up -d --build
docker compose exec app python scripts/manage_users.py add-admin <username>
```
Then open `https://<your domain>`. The first build takes a few minutes, and the first question downloads the embedding model (about 4.3 GB, kept in a Docker volume).

`docker-compose.yml` sets `APP_HOST`, `SESSION_COOKIE_SECURE`, `TRUSTED_PROXY_COUNT` and `USER_DATA_DIR` itself; all other settings come from `.env`. Only Caddy's ports 80 and 443 are open: the app cannot be reached from outside directly.

**Later**
- Logs: `docker compose logs -f app`
- Update to the latest code: `git pull && docker compose up -d --build`
- Stop: `docker compose down` (the folders and the downloaded model are kept)
- Back up `user_data/` regularly: it holds the accounts, the session key and the users' own documents.

---

## ⚙️ Configuration

**In the web UI (RAG Settings menu), applied immediately:**
- **Reranker:** off (cosine similarity), `BAAI/bge-reranker-v2-m3`, or `cross-encoder/ms-marco-MiniLM-L-6-v2`.
- **Initial Top K:** candidates fetched before reranking (reranker mode only).
- **Top K:** chunks sent to the LLM.
- **Temperature.**
- **Score threshold:** cosine similarity (default 0.50), or the reranker logit (default -2.0).

**In `src/rag_engine.py` (configuration block at the top):**
- `USE_HYBRID`: hybrid (semantic + keyword) retrieval on/off. It can also be changed at runtime through `POST /api/rag-config` with `{"use_hybrid": false}`.
- `HYBRID_ONLY_WITH_NAMES_OR_YEARS`: run keyword search only for questions with a name or a year (default), or for every question.
- `USE_CONVERSATION_MEMORY`, `MEMORY_TURNS`: follow-up rewriting on/off, and how many previous turns it sees.
- `USE_RERANKER`, `RERANKER_MODEL`, `TOP_K`, `INITIAL_TOP_K`, `SCORE_THRESHOLD`: start-up defaults of the UI settings above.

---

## ⚠️ Known Issues
- **Missing vectors.** About 160,000 chunks (8%) of the prebuilt database have text and metadata but no vector in the HNSW index. Semantic search cannot find them. Keyword search can, and such chunks are embedded on the fly, which adds a short delay. Re-embedding them is planned.
- **Encoding in file names.** Some file names were stored with broken Turkish characters (e.g. Çatalhöyük), so these names are not recognized by the name/year check of the keyword search. Semantic search is not affected.
- **Long DOCX files ingested before the chunk ID fix.** A DOCX counts as a single page, and chunk IDs used to be numbered per batch of 50, so each batch overwrote the one before: a DOCX with more than 50 chunks kept only 50 of them in the main database. New uploads are stored completely. To repair an older one, delete it in the **Database** menu and upload it again.
- **Legacy `.doc` files.** Newly uploaded `.doc` files are accepted but usually cannot be parsed by `python-docx`; convert them to `.docx` or PDF first.
- **Source links.** Source links only open if the original document is present in `data/`.
- **RAGAS on current versions.** With the pinned packages, `evaluate_ragas.py` currently fails at import (`langchain_community.chat_models.vertexai`). The `gpt-4o-mini` judge it uses is scheduled to be retired by OpenAI in January 2027.
- **One server process.** The upload queue lives inside the web app and Chroma is not safe to use from several processes, so run the app as a single process (with threads, as `python src/app.py` does), not with several workers. For the same reason `manage_users.py` never touches the vector databases.
- **Disk space of deleted documents.** On Windows, Chroma keeps the vector files of a deleted account's collection until the app is restarted; they are removed at the next start.
- **Link downloads keep the request open.** The browser waits while the server downloads a link (up to 2 minutes, 10 for the admin). Behind a reverse proxy, allow requests to `/api/my-documents/link` and `/api/upload-url` at least that long (nginx: `proxy_read_timeout`; Caddy, used by the Docker setup, has no such limit). Link downloads connect directly and ignore the machine's proxy settings.
- **PDF reader import order.** On Windows, loading `pyarrow` after the `cryptography` package crashes the Python process (seen with pyarrow 24 and cryptography 46), so `document_processor.py` imports the text splitter, which loads `pyarrow`, before the PDF readers. Keep that order.

---

## 📁 Repository Structure
```text
.
├── src/                          # Application (Flask web UI + RAG pipeline)
│   ├── app.py                    # Web server / API entry point
│   ├── auth.py                   # Accounts (admin, user, guest) and password hashing
│   ├── web_auth.py               # Sign-in, sign-up, guest sessions, attempt limits and per-route access rules
│   ├── workspaces.py             # Users' and guests' own documents: uploads, limits, clean-up
│   ├── ingest_queue.py           # The background worker that processes uploaded documents
│   ├── link_download.py          # Safe downloads of documents from links (no local/private addresses)
│   ├── rag_engine.py             # Retrieval, memory, reranking & generation pipeline
│   ├── llm_providers.py          # LLM provider fallback chain (Cloudflare Workers AI, Groq)
│   ├── vector_store.py           # ChromaDB access and embeddings
│   ├── keyword_index.py          # BM25 keyword index (SQLite FTS5) for hybrid search
│   ├── document_processor.py     # PDF/DOCX parsing (pdfplumber, pypdf, python-docx) and chunking
│   ├── ingest.py                 # CLI ingestion of data/ into the databases
│   ├── static/                   # Frontend JS/CSS/images (workspace.js/.css: My Documents)
│   │   └── vendor/               # Lucide icons and Inter font, served from the site (with their licenses)
│   └── templates/                # HTML templates (legal.html: privacy notice and terms of use)
├── evaluation/                   # RAG evaluation
│   ├── evaluate_ragas.py         # RAGAS automated evaluation
│   ├── manual_eval.py            # Blind LLM-judge evaluation
│   ├── datasets/                 # Question sets used for evaluation
│   └── results/                  # Experiment outputs (git-ignored)
├── scripts/                      # Maintenance utilities (run from the project root)
│   ├── build_keyword_index.py    # Builds the keyword index from an existing ChromaDB
│   ├── download_chroma_db.py     # Downloads the prebuilt ChromaDB from Hugging Face
│   └── manage_users.py           # Creates and manages accounts (the only way to create admins)
├── tests/                        # Unit tests
├── docs/                         # Report, poster, presentation and UI design
├── Dockerfile                    # Image of the web app (see Deployment)
├── docker-compose.yml            # The app behind Caddy (HTTPS) on a server
├── Caddyfile                     # Caddy: HTTPS for the domain, www moves to it
├── requirements.txt              # Python dependencies (pinned)
└── README.md
```

*`data/`, `chroma_db/`, `keyword_index/`, `user_data/`, `venv/` and `.env` are ignored by git to keep the repository small and the secrets private.*
