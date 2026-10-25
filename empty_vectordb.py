"""Rebuild the FAISS index from the error_logs table.

Run this once after upgrading: it replaces the old index (which held raw error
text, including email addresses, and many near-identical copies) with one entry
per distinct normalized error, the same form db_app.py now writes.

    python3 empty_vectordb.py
"""
import os
import psycopg2   # import psycopg2 to connect to PostgreSQL
from dotenv import load_dotenv   #load api keys from .env file
load_dotenv()
from langchain_core.documents import Document
from langchain_openai import OpenAIEmbeddings
from langchain_community.vectorstores import FAISS   # import FAISS vector store to store the error logs in a vector database
from error_utils import normalize_error

def connect():
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        return psycopg2.connect(db_url.replace("postgresql+psycopg2://", "postgresql://", 1))
    return psycopg2.connect(dbname="self_healing_app", user="siddhantamohanty", password="", host="localhost", port="5432")

def fetch_error_logs():  # Fetch error logs from the database
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, error_message, source FROM error_logs ORDER BY id;")
        return [{"id": r[0], "message": r[1], "source": r[2]} for r in cur.fetchall()]

def store_in_vector_db(error_logs):
    embedder = OpenAIEmbeddings(model="text-embedding-3-small")  # Initialize the OpenAI embeddings model

    docs, seen = [], set()
    for e in error_logs:
        text = normalize_error(e["message"])
        if text in seen:     # one entry per distinct error
            continue
        seen.add(text)
        docs.append(Document(page_content=text, metadata={"source": e["source"], "error_id": e["id"]}))
    if not docs:   # FAISS can't be created empty
        docs = [Document(page_content="init", metadata={"seed": True})]

    FAISS.from_documents(docs, embedder).save_local("faiss_index")   # saves the error db on local disk
    print(f"✅ Stored {len(docs)} distinct errors (from {len(error_logs)} log rows) in local FAISS DB.")

if __name__ == "__main__":
    store_in_vector_db(fetch_error_logs())
