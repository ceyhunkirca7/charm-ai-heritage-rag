"""
Fakes for the workspace tests: a vector backend without Chroma or the embedding model, a
document processor that reads plain text and a link downloader without network, so no models,
databases, real PDFs or connections are needed.

A test "PDF" is b"%PDF-1.4" followed by lines of text: every line is one page and one chunk.
"""
import io
import os
import sys
import tempfile
import time
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import link_download
from ingest_queue import IngestQueue
from workspaces import WorkspaceManager

QUOTA_VARIABLES = [f"QUOTA_{role}_{kind}" for role in ("USER", "GUEST") for kind in ("MB", "CHUNKS", "FILE_MB")]


def default_limits(**values):
    """Environment with the built-in limits, whatever .env says, except the given values."""
    env = {name: "" for name in QUOTA_VARIABLES}
    env.update({name: str(value) for name, value in values.items()})
    return mock.patch.dict(os.environ, env)


def pdf_bytes(*lines):
    return b"%PDF-1.4\n" + "\n".join(lines).encode("utf-8")


def docx_bytes(text="hello", main_part=True):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        if main_part:
            archive.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t>"
                                                  "</w:r></w:p></w:body></w:document>")
    return buffer.getvalue()


class FakeVectorStore:
    """A workspace's VectorStore: keeps the chunks in a dict; search returns them in order."""

    def __init__(self):
        self.chunks = {}        # chunk id -> (text, metadata)
        self.deleted_docs = []
        self.first_indexes = [] # first_index of each main-database batch
        self.before_add = None  # called with the chunk ids before each batch is stored

    def add_chunks(self, chunks, ids=None, first_index=0):
        if ids is None:  # the main database makes its own ids, like VectorStore
            self.first_indexes.append(first_index)
            ids = [f"doc_{first_index + i}_{chunk['metadata'].get('source')}" for i, chunk in enumerate(chunks)]
        if self.before_add:
            self.before_add(ids)
        for chunk_id, chunk in zip(ids, chunks):
            self.chunks[chunk_id] = (chunk["text"], {k: str(v) for k, v in chunk["metadata"].items()})

    def delete_document(self, doc_id):
        self.deleted_docs.append(doc_id)
        for chunk_id in [c for c in self.chunks if c.startswith(doc_id + ":")]:
            del self.chunks[chunk_id]

    def embed_query(self, query):
        return [1.0, 0.0]

    def search_by_embedding(self, query_embedding, top_k=5):
        ids = list(self.chunks)[:top_k]
        return {"ids": [ids], "documents": [[self.chunks[i][0] for i in ids]],
                "metadatas": [[self.chunks[i][1] for i in ids]], "distances": [[0.2 for _ in ids]]}

    def cosine_similarities(self, query_embedding, chunks):
        return {chunk_id: 0.9 for chunk_id in chunks}


class FakeVectors:
    """Stands in for workspaces.ChromaVectors."""

    def __init__(self):
        self.stores = {}
        self.dropped = []

    def open(self, owner, keyword_index_path, create=True):
        if owner not in self.stores:
            if not create:
                return None
            self.stores[owner] = FakeVectorStore()
        return self.stores[owner]

    def drop(self, owner):
        self.dropped.append(owner)
        return self.stores.pop(owner, None) is not None

    def owners(self):
        return set(self.stores)

    def remove_unused_folders(self):
        return 0


class FakeProcessor:
    """Like DocumentProcessor: every line after the first one of the file is a page and a chunk."""

    def __init__(self):
        self.read = []

    def extract_text(self, path):
        self.read.append(path)
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()[1:]
        return [{"text": line, "metadata": {"source": os.path.basename(path), "page": number}}
                for number, line in enumerate(lines, 1) if line.strip()]

    def split_documents(self, pages):
        return [{"text": page["text"], "metadata": page["metadata"]} for page in pages]


class FakeLinkDownloader:
    """Stands in for link_download.LinkDownloader without opening any connection: answers from
    `pages` (link -> (file name, bytes), or a DownloadError to raise) and records every call."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.calls = []      # (url, max_bytes, deadline)

    def download(self, url, max_bytes, deadline=link_download.DEADLINE):
        self.calls.append((url, max_bytes, deadline))
        page = self.pages.get(url)
        if page is None:
            raise link_download.DownloadError("download_failed", status=502)
        if isinstance(page, Exception):
            raise page
        name, data = page
        if len(data) > max_bytes:
            raise link_download.DownloadError("file_too_large", status=413)
        ext = link_download.sniff(data)
        if ext is None:
            raise link_download.DownloadError("not_a_document")
        file = tempfile.TemporaryFile()
        file.write(data)
        file.seek(0)
        return link_download.Download(name=name, ext=ext, file=file, size=len(data), url=url)


def make_manager(data_dir, account_role, clock=time.time):
    """A WorkspaceManager in data_dir with the fakes and a queue that runs only when told to."""
    return WorkspaceManager(data_dir, IngestQueue(autostart=False), account_role,
                            vectors=FakeVectors(), processor=FakeProcessor(), clock=clock)
