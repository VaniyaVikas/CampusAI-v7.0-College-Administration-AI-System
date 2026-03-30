"""
tools/ingest_policies.py
Reads all PDF/TXT files from data/policies/, chunks them,
embeds with multilingual sentence-transformers, and saves a FAISS index.

Usage:
    python tools/ingest_policies.py
    python tools/ingest_policies.py --force
"""
import os
import sys
import argparse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)

try:
    from langchain_huggingface import HuggingFaceEmbeddings
except ImportError:
    from langchain_community.embeddings import HuggingFaceEmbeddings

from langchain_community.document_loaders import PyPDFLoader, TextLoader
from langchain_community.vectorstores import FAISS
from langchain_text_splitters import RecursiveCharacterTextSplitter
from config import cfg


DEPT_KEYWORDS = {
    "exam":      ["exam", "atkt", "result", "revaluation", "hall"],
    "admin":     ["admin", "fee", "admission", "attendance", "fines"],
    "placement": ["placement", "helpdesk", "grievance", "internship"],
    "library":   ["library", "book", "borrow"],
    "hostel":    ["hostel", "room", "mess"],
}


def _detect_department(filename: str) -> str:
    name_lower = filename.lower()
    for dept, keywords in DEPT_KEYWORDS.items():
        if any(kw in name_lower for kw in keywords):
            return dept
    return "general"


def load_documents(policies_dir: str):
    docs = []
    for fname in sorted(os.listdir(policies_dir)):
        fpath = os.path.join(policies_dir, fname)
        if not os.path.isfile(fpath):
            continue
        ext = fname.lower().split(".")[-1]
        try:
            if ext == "pdf":
                loader = PyPDFLoader(fpath)
            elif ext == "txt":
                loader = TextLoader(fpath, encoding="utf-8")
            else:
                continue
            raw_docs   = loader.load()
            department = _detect_department(fname)
            for doc in raw_docs:
                doc.metadata["source"]     = fname
                doc.metadata["department"] = department
            docs.extend(raw_docs)
            print(f"  Loaded: {fname} ({len(raw_docs)} section(s), dept={department})")
        except Exception as e:
            print(f"  WARNING: Could not load {fname}: {e}")
    return docs


def main(force: bool = False):
    policies_dir = os.path.join(ROOT_DIR, cfg.POLICIES_DIR) if not os.path.isabs(cfg.POLICIES_DIR) else cfg.POLICIES_DIR
    index_path   = os.path.join(ROOT_DIR, cfg.FAISS_INDEX_PATH) if not os.path.isabs(cfg.FAISS_INDEX_PATH) else cfg.FAISS_INDEX_PATH

    print(f"\n{'='*60}")
    print(f"  CampusAI Policy Ingestion Tool")
    print(f"{'='*60}")
    print(f"  Policies dir : {policies_dir}")
    print(f"  Index path   : {index_path}")
    print(f"  Embedding    : {cfg.EMBEDDING_MODEL}")
    print(f"{'='*60}\n")

    if os.path.exists(index_path) and not force:
        print(f"  Index already exists at {index_path}")
        print("  Use --force to rebuild. Exiting.\n")
        return

    if not os.path.isdir(policies_dir):
        print(f"  ERROR: Policies directory not found: {policies_dir}")
        sys.exit(1)

    docs = load_documents(policies_dir)
    if not docs:
        print("  ERROR: No documents found. Add .pdf or .txt files to data/policies/")
        sys.exit(1)

    print(f"\n  Loaded {len(docs)} document section(s) total.")

    splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=80)
    chunks   = splitter.split_documents(docs)
    print(f"  Created {len(chunks)} chunks.\n")

    print(f"  Loading embedding model: {cfg.EMBEDDING_MODEL}")
    embeddings = HuggingFaceEmbeddings(
        model_name=cfg.EMBEDDING_MODEL,
        model_kwargs={"device": "cpu"},
        encode_kwargs={"normalize_embeddings": True},
    )

    print("  Building FAISS index ...")
    vs = FAISS.from_documents(chunks, embeddings)
    os.makedirs(index_path, exist_ok=True)
    vs.save_local(index_path)

    print(f"\n  FAISS index saved to: {index_path}")
    print(f"  {len(chunks)} chunks indexed from {len(docs)} document section(s)")
    print("\n  Done! You can now run:  python main.py\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ingest college policies into FAISS vector index")
    parser.add_argument("--force", action="store_true", help="Force rebuild even if index exists")
    args = parser.parse_args()
    main(force=args.force)