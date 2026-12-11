import os
import threading
from contextlib import contextmanager

import chromadb
import numpy as np
from typing import List, Dict, Any, Optional
from langchain_huggingface import HuggingFaceEmbeddings

from keyword_index import KeywordIndex, DEFAULT_INDEX_PATH

EMBEDDING_MODEL_NAME = "BAAI/bge-m3"  # multilingual (50+ languages, including Turkish)
EMBED_BATCH_SIZE = 8  # texts embedded per turn while documents are stored (see EmbeddingGate)

_shared_model = None
_shared_model_lock = threading.Lock()


def get_embedding_model():
    """
    The embedding model, loaded once per process (about 2.3 GB of RAM) and shared by every
    VectorStore: the main database, the user workspaces and the ingestion worker.
    """
    global _shared_model
    if _shared_model is None:
        with _shared_model_lock:
            if _shared_model is None:
                _shared_model = HuggingFaceEmbeddings(model_name=EMBEDDING_MODEL_NAME)
    return _shared_model


class EmbeddingGate:
    """
    Lets one caller at a time use the shared embedding model. Parallel calls would only compete
    for the same CPU cores, so they gain nothing. A waiting question always goes before the next
    batch of a document being stored, so answers stay quick while large uploads are processed.
    """
    def __init__(self):
        self._cond = threading.Condition()
        self._busy = False
        self._questions_waiting = 0

    @contextmanager
    def question(self):
        with self._cond:
            self._questions_waiting += 1
            try:
                while self._busy:
                    self._cond.wait()
            finally:
                self._questions_waiting -= 1
            self._busy = True
        try:
            yield
        finally:
            self._release()

    @contextmanager
    def background(self):
        with self._cond:
            while self._busy or self._questions_waiting:
                self._cond.wait()
            self._busy = True
        try:
            yield
        finally:
            self._release()

    def _release(self):
        with self._cond:
            self._busy = False
            self._cond.notify_all()


embedding_gate = EmbeddingGate()


class VectorStore:
    """
    Sets up the vector database and manages documents (with metadata tags) using
    native ChromaDB (PersistentClient), without LangChain's ready-made wrappers
    such as 'langchain_chroma'.
    """
    def __init__(self, db_path: str = "chroma_db", collection_name: str = "architecture_docs",
                 keyword_index_path: str = DEFAULT_INDEX_PATH, embedding_model=None, create: bool = True):
        # Create the local (serverless) database folder
        self.client = chromadb.PersistentClient(path=db_path)

        # Keyword (BM25) index for hybrid search; every chunk added here is mirrored into it
        self.keyword_index = KeywordIndex(keyword_index_path)

        # The embedding model: the shared one unless another is given; loaded on first use
        self.embedding_model = embedding_model

        # Create the collection (returns the existing one if it already exists).
        # With create=False a missing collection raises chromadb.errors.NotFoundError instead.
        if create:
            self.collection = self.client.get_or_create_collection(name=collection_name)
        else:
            self.collection = self.client.get_collection(name=collection_name)
        print(f"Collection [{collection_name}] initialized successfully in {db_path}.")

    @property
    def embedding_model(self):
        model = getattr(self, "_embedding_model", None)
        if model is None:
            model = self._embedding_model = get_embedding_model()
        return model

    @embedding_model.setter
    def embedding_model(self, model):
        self._embedding_model = model

    def add_chunks(self, chunks: List[Dict[str, Any]], ids: Optional[List[str]] = None, first_index: int = 0):
        """
        Takes chunks from DocumentProcessor and stores them permanently in ChromaDB
        together with their metadata (page, source).
        ids: one ID per chunk; without them IDs are made from the position, source and page.
        first_index: position of the first chunk in its document, when a document is stored in
        several batches. The position must count across the whole document: a DOCX is a single
        "page", so positions counted per batch gave every batch the same IDs and each batch
        overwrote the one before it.
        Raises RuntimeError if the chunks could not be stored completely.
        """
        if not chunks:
            print("No chunks found to store.")
            return
        if ids is not None and len(ids) != len(chunks):
            raise ValueError(f"{len(ids)} IDs given for {len(chunks)} chunks")

        documents = []
        metadatas = []
        generated_ids = []

        for i, chunk in enumerate(chunks):
            documents.append(chunk["text"])

            # Convert metadata to a safe (string) format
            clean_metadata = {k: str(v) for k, v in chunk["metadata"].items()}
            metadatas.append(clean_metadata)

            # Assign a unique ID to each chunk: its position in the document, source and page.
            # The first batch (first_index 0) gets the same IDs as before this was fixed.
            doc_id = (f"doc_{first_index + i}_{clean_metadata.get('source', 'unknown')}"
                      f"_{clean_metadata.get('page', 'unknown')}")
            generated_ids.append(doc_id)
        ids = list(ids) if ids is not None else generated_ids

        # Insert (or update) the records in the database.
        # Embeddings could be computed by ChromaDB itself,
        # but here they are computed explicitly with our own model.

        # Note: embeddings computed with HuggingFaceEmbeddings can be passed to collection.add() via 'embeddings=',
        # although ChromaDB can also embed texts on its own. We avoid extra code here.

        # Compute embeddings manually with the HuggingFace model
        print(f"Computing embeddings for {len(documents)} texts...")
        embeddings = self.embed_documents(documents)

        # ChromaDB writes the text/metadata and the vector index in separate steps, so an insert can
        # succeed in one and fail in the other (e.g. when memory runs low while the HNSW index grows).
        # That used to be printed and ignored, which left ~160k chunks without vectors. Now every batch
        # is verified, and on any failure the batch is removed again and the error is raised, so the
        # caller does not mark the file as processed and it can simply be ingested again.
        try:
            # upsert: overwrites existing IDs and inserts new ones, so re-runs don't raise warnings
            self.collection.upsert(
                documents=documents,
                embeddings=embeddings,
                metadatas=metadatas,
                ids=ids
            )
            self._verify_stored(ids)
        except Exception as e:
            self._remove_partial_batch(ids)
            raise RuntimeError(f"Could not add {len(ids)} chunks to ChromaDB: {e}") from e
        print(f"Successfully added {len(documents)} chunks to the database.")

        # Mirror the same chunks into the keyword index (a failure here must not undo the vector insert)
        try:
            self.keyword_index.add_chunks(ids, documents, metadatas)
        except Exception as e:
            print(f"Warning: could not add chunks to the keyword index: {e}")

    def _verify_stored(self, ids: List[str]):
        """Raises if any of the IDs is missing its metadata or its vector after an insert."""
        # Asking for the embeddings reads the vector index; ChromaDB fails here if a vector is missing
        stored = self.collection.get(ids=ids, include=["embeddings"])
        stored_ids = set(stored["ids"])
        vectors = stored.get("embeddings")
        if stored_ids != set(ids) or vectors is None or len(vectors) != len(stored["ids"]):
            missing = len(set(ids) - stored_ids)
            raise RuntimeError(f"verification failed: {missing} of {len(ids)} chunks missing after insert")

    def _remove_partial_batch(self, ids: List[str]):
        """Best effort: removes a failed batch so the metadata and the vector index stay consistent."""
        try:
            self.collection.delete(ids=ids)
        except Exception as e:
            print(f"Warning: could not roll back the failed batch: {e}")

    def delete_document(self, doc_id: str):
        """Removes every chunk of one workspace document (metadata doc_id, chunk IDs '<doc_id>:<n>')."""
        self.collection.delete(where={"doc_id": doc_id})
        self.keyword_index.delete_chunk_prefix(f"{doc_id}:")

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        """Embeds texts for storage, a few at a time, letting waiting questions go first."""
        vectors = []
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            with embedding_gate.background():
                vectors.extend(self.embedding_model.embed_documents(texts[start:start + EMBED_BATCH_SIZE]))
        return vectors

    def embed_query(self, query: str) -> List[float]:
        """Embeds a query with the same model used for the documents (dimensions must match)."""
        with embedding_gate.question():
            return self.embedding_model.embed_query(query)

    def search_by_embedding(self, query_embedding: List[float], top_k: int = 5) -> Dict[str, Any]:
        """
        Searches the vector space with an already computed query embedding and returns the
        'N' nearest chunks with their IDs, distances and metadata (page, PDF name).
        """
        print(f"Running semantic search in the database (top_k={top_k})...")
        try:
            return self.collection.query(
                query_embeddings=[query_embedding],
                n_results=top_k
            )
        except Exception as e:
            print(f"Error during search: {e}")
            return {}

    def semantic_search(self, query: str, top_k: int = 5) -> Dict[str, Any]:
        """
        Searches the vector space for the query and returns the 'N' most relevant
        chunks using cosine similarity, together with their metadata (page, PDF name).
        """
        try:
            query_embedding = self.embed_query(query)
        except Exception as e:
            print(f"Error during search: {e}")
            return {}
        return self.search_by_embedding(query_embedding, top_k=top_k)

    def _fetch_embeddings(self, ids: List[str]) -> Dict[str, Any]:
        """Stored embeddings by chunk ID; chunks missing from the vector index are left out."""
        try:
            stored = self.collection.get(ids=ids, include=["embeddings"])
            return dict(zip(stored["ids"], stored["embeddings"]))
        except Exception:
            # A single ID missing from the vector index fails the whole call, so retry one by one
            found = {}
            for chunk_id in ids:
                try:
                    stored = self.collection.get(ids=[chunk_id], include=["embeddings"])
                    found.update(zip(stored["ids"], stored["embeddings"]))
                except Exception:
                    pass
            return found

    def cosine_similarities(self, query_embedding: List[float], chunks: Dict[str, str]) -> Dict[str, float]:
        """
        Cosine similarity between the query and the given chunks ({chunk_id: text}).
        Used for chunks found only by keyword search, which have no vector distance yet.
        The stored embedding is used when the vector index has it. Some chunks exist in ChromaDB's
        metadata but not in its HNSW vector index; their text is embedded on the fly instead.
        """
        if not chunks:
            return {}
        vectors = self._fetch_embeddings(list(chunks))

        missing = [chunk_id for chunk_id in chunks if chunk_id not in vectors]
        if missing:
            print(f"[hybrid] {len(missing)} keyword hit(s) not in the vector index, embedding their text")
            try:
                with embedding_gate.question():
                    new_vectors = self.embedding_model.embed_documents([chunks[chunk_id] for chunk_id in missing])
                vectors.update(zip(missing, new_vectors))
            except Exception as e:
                print(f"Error while embedding chunks: {e}")

        query_vec = np.asarray(query_embedding, dtype=np.float32)
        query_norm = np.linalg.norm(query_vec)
        similarities = {}
        for chunk_id, embedding in vectors.items():
            vec = np.asarray(embedding, dtype=np.float32)
            denominator = float(query_norm * np.linalg.norm(vec)) or 1e-12
            similarities[chunk_id] = round(float(np.dot(query_vec, vec)) / denominator, 3)
        return similarities

# Test entry point
if __name__ == "__main__":
    print("Testing the vector database module...")
