import os
import chromadb
import numpy as np
from typing import List, Dict, Any
from langchain_huggingface import HuggingFaceEmbeddings

from keyword_index import KeywordIndex, DEFAULT_INDEX_PATH

class VectorStore:
    """
    Sets up the vector database and manages documents (with metadata tags) using
    native ChromaDB (PersistentClient), without LangChain's ready-made wrappers
    such as 'langchain_chroma'.
    """
    def __init__(self, db_path: str = "chroma_db", collection_name: str = "architecture_docs",
                 keyword_index_path: str = DEFAULT_INDEX_PATH):
        # Create the local (serverless) database folder
        self.client = chromadb.PersistentClient(path=db_path)

        # Keyword (BM25) index for hybrid search; every chunk added here is mirrored into it
        self.keyword_index = KeywordIndex(keyword_index_path)

        # Configure the multilingual embedding model
        # Supports 50+ languages, including Turkish
        self.embedding_model = HuggingFaceEmbeddings(model_name="BAAI/bge-m3")

        # Create the collection (returns the existing one if it already exists)
        self.collection = self.client.get_or_create_collection(name=collection_name)
        print(f"Collection [{collection_name}] initialized successfully in {db_path}.")

    def add_chunks(self, chunks: List[Dict[str, Any]]):
        """
        Takes chunks from DocumentProcessor and stores them permanently in ChromaDB
        together with their metadata (page, source).
        """
        if not chunks:
            print("No chunks found to store.")
            return

        documents = []
        metadatas = []
        ids = []

        for i, chunk in enumerate(chunks):
            documents.append(chunk["text"])

            # Convert metadata to a safe (string) format
            clean_metadata = {k: str(v) for k, v in chunk["metadata"].items()}
            metadatas.append(clean_metadata)

            # Assign a unique ID to each chunk
            # In a real project a content hash would prevent duplicate entries.
            doc_id = f"doc_{i}_{clean_metadata.get('source', 'unknown')}_{clean_metadata.get('page', 'unknown')}"
            ids.append(doc_id)

        # Insert (or update) the records in the database.
        # Embeddings could be computed by ChromaDB itself,
        # but here they are computed explicitly with our own model.

        # Note: embeddings computed with HuggingFaceEmbeddings can be passed to collection.add() via 'embeddings=',
        # although ChromaDB can also embed texts on its own. We avoid extra code here.

        try:
            # Compute embeddings manually with the HuggingFace model
            print(f"Computing embeddings for {len(documents)} texts...")
            embeddings = self.embedding_model.embed_documents(documents)

            # upsert: overwrites existing IDs and inserts new ones, so re-runs don't raise warnings
            self.collection.upsert(
                documents=documents,
                embeddings=embeddings,
                metadatas=metadatas,
                ids=ids
            )
            print(f"Successfully added {len(documents)} chunks to the database.")
        except Exception as e:
            print(f"Error while adding to the database: {e}")
            return

        # Mirror the same chunks into the keyword index (a failure here must not undo the vector insert)
        try:
            self.keyword_index.add_chunks(ids, documents, metadatas)
        except Exception as e:
            print(f"Warning: could not add chunks to the keyword index: {e}")

    def embed_query(self, query: str) -> List[float]:
        """Embeds a query with the same model used for the documents (dimensions must match)."""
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

    def cosine_similarities(self, query_embedding: List[float], ids: List[str]) -> Dict[str, float]:
        """
        Cosine similarity between the query and the stored embeddings of the given chunk IDs.
        Used for chunks found only by keyword search, which have no vector distance yet.
        """
        if not ids:
            return {}
        try:
            stored = self.collection.get(ids=ids, include=["embeddings"])
        except Exception as e:
            print(f"Error while fetching embeddings: {e}")
            return {}

        query_vec = np.asarray(query_embedding, dtype=np.float32)
        query_norm = np.linalg.norm(query_vec)
        similarities = {}
        for chunk_id, embedding in zip(stored["ids"], stored["embeddings"]):
            vec = np.asarray(embedding, dtype=np.float32)
            denominator = float(query_norm * np.linalg.norm(vec)) or 1e-12
            similarities[chunk_id] = round(float(np.dot(query_vec, vec)) / denominator, 3)
        return similarities

# Test entry point
if __name__ == "__main__":
    print("Testing the vector database module...")
