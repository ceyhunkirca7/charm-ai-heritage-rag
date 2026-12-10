"""
download_chroma_db.py — Downloads the prebuilt ChromaDB database from HuggingFace.

Usage (from the project root):
    python scripts/download_chroma_db.py [target_dir]

The token is read from the .env file:  HF_TOKEN=hf_...
The default target is chroma_db_download/, so the existing
chroma_db/ folder is never overwritten.
"""
import os
import sys

from dotenv import load_dotenv
from huggingface_hub import snapshot_download

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ID      = "ceyhunkirca7/chroma-db"

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

target_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(PROJECT_ROOT, "chroma_db_download")

snapshot_download(
    repo_id=REPO_ID,
    repo_type="dataset",
    local_dir=target_dir,
    token=os.getenv("HF_TOKEN"),
)
print(f"Downloaded to: {target_dir}")
