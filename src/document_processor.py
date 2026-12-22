import logging
import os
import re
from typing import List, Dict, Any
# Keep this import first. langchain_text_splitters loads sentence-transformers and, through it,
# pyarrow. On Windows the whole process crashes (access violation) if pyarrow is loaded after the
# 'cryptography' package, which pdfplumber and pypdf load (seen with pyarrow 24, cryptography 46).
from langchain_text_splitters import RecursiveCharacterTextSplitter
import pdfplumber
import pypdf
from docx import Document as DocxDocument

log = logging.getLogger("charm")


class DocumentProcessor:
    """
    Reads PDF and text documents, cleans them and splits them into chunks
    suitable for the RAG system (ChromaDB).
    """
    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
            separators=["\n\n", "\n", ".", " ", ""]
        )

    def clean_text(self, text: str) -> str:
        """
        [DATA CLEANING STEP]
        Removes redundant whitespace, broken characters and meaningless
        consecutive line breaks (PDF extraction artifacts) from the raw text.
        """
        if not text:
            return ""
        # 1. Collapse consecutive whitespace (tabs etc.) into a single space.
        text = re.sub(r'\s+', ' ', text)
        # 2. Remove broken characters leaking from PDFs (null bytes etc.).
        text = text.replace('\x00', '')
        return text.strip()

    def extract_text(self, file_path: str) -> List[Dict[str, Any]]:
        """
        Picks the right reader based on the file extension.
        PDF -> pdfplumber/pypdf, DOCX -> python-docx
        """
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".pdf":
            return self.extract_text_from_pdf(file_path)
        elif ext in (".docx", ".doc"):
            return self.extract_text_from_docx(file_path)
        else:
            log.warning("Skipped a file of an unsupported format: %s", ext)
            return []

    def extract_text_from_pdf(self, pdf_path: str) -> List[Dict[str, Any]]:
        """
        Reads the given PDF, runs it through data cleaning and returns it
        as a list of pages.
        Tries pdfplumber first; falls back to pypdf if it returns 0 pages.
        """
        documents = self._read_with_pdfplumber(pdf_path)

        # Fallback: if pdfplumber extracts nothing, try pypdf
        if not documents:
            log.info("pdfplumber found no text in %s, trying pypdf", os.path.basename(pdf_path))
            documents = self._read_with_pypdf(pdf_path)

        return documents

    def extract_text_from_docx(self, docx_path: str) -> List[Dict[str, Any]]:
        """
        Reads a DOCX file. The whole document is treated as a single 'page'.
        """
        documents = []
        try:
            doc = DocxDocument(docx_path)
            full_text = "\n".join(
                para.text for para in doc.paragraphs if para.text.strip()
            )
            if full_text:
                cleaned = self.clean_text(full_text)
                # DOCX has no concept of pages, so it is added as a single block
                documents.append({
                    "text": cleaned,
                    "metadata": {
                        "source": os.path.basename(docx_path),
                        "page": 1
                    }
                })
        except Exception as e:
            log.warning("Could not read %s: %s", os.path.basename(docx_path), e)
        return documents

    def _read_with_pdfplumber(self, pdf_path: str) -> List[Dict[str, Any]]:
        """Reads a PDF with pdfplumber."""
        documents = []
        try:
            with pdfplumber.open(pdf_path) as pdf:
                for i, page in enumerate(pdf.pages):
                    raw_text = page.extract_text()
                    if raw_text:
                        cleaned_text = self.clean_text(raw_text)
                        documents.append({
                            "text": cleaned_text,
                            "metadata": {
                                "source": os.path.basename(pdf_path),
                                "page": i + 1
                            }
                        })
        except Exception as e:
            log.warning("pdfplumber could not read %s: %s", os.path.basename(pdf_path), e)
        return documents

    def _read_with_pypdf(self, pdf_path: str) -> List[Dict[str, Any]]:
        """Reads a PDF with pypdf (fallback for PDFs with broken headers or non-standard structure)."""
        documents = []
        try:
            reader = pypdf.PdfReader(pdf_path, strict=False)
            for i, page in enumerate(reader.pages):
                raw_text = page.extract_text()
                if raw_text:
                    cleaned_text = self.clean_text(raw_text)
                    documents.append({
                        "text": cleaned_text,
                        "metadata": {
                            "source": os.path.basename(pdf_path),
                            "page": i + 1
                        }
                    })
        except Exception as e:
            log.warning("pypdf could not read %s: %s", os.path.basename(pdf_path), e)
        return documents

    def split_documents(self, documents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Takes page-level texts and splits them into chunks of the configured size
        with overlap, using RecursiveCharacterTextSplitter.
        """
        chunks = []
        for doc in documents:
            text = doc["text"]
            metadata = doc["metadata"]

            # Split the long text into chunks
            split_texts = self.text_splitter.split_text(text)

            # Attach the original page number and source label to every chunk
            for chunk_text in split_texts:
                chunks.append({
                    "text": chunk_text,
                    "metadata": metadata
                })

        log.debug("Split %d pages into %d chunks", len(documents), len(chunks))
        return chunks

# Test entry point
if __name__ == "__main__":
    # Example scenario for testing the processor
    print("Document Processor module started in test mode.")
    # processor = DocumentProcessor()
    # sample_pages = processor.extract_text_from_pdf("sample_regulation.pdf")
    # chunks = processor.split_documents(sample_pages)
    # print(chunks[0])
