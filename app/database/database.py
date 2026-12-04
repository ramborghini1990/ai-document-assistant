import sqlite3
import uuid
from typing import Optional
from app.config import get_db_path


def get_db_connection():
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
    """)

    conn.commit()
    conn.close()


def create_user() -> str:
    user_id = str(uuid.uuid4())
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO users (id) VALUES (?);", (user_id,))
    conn.commit()
    conn.close()
    return user_id


def ensure_user(user_id: str) -> None:
    """Register a caller-supplied user id (API); idempotent. `create_user` stays the generator of anonymous ids."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string.")
    conn = get_db_connection()
    try:
        conn.execute("INSERT OR IGNORE INTO users (id) VALUES (?);", (user_id,))
        conn.commit()
    finally:
        conn.close()


def create_document(user_id: str, filename: str, document_id: Optional[str] = None) -> str:
    """Register an upload. `filename` is a display name; the returned id is the document's identity.

    Pass `document_id` when it was already generated (it is stamped on the chunks before they are stored);
    otherwise a fresh uuid4 is made. Two uploads with the same file name always get two different ids.
    """
    if document_id is not None and not document_id.strip():
        raise ValueError("document_id must be a non-empty string when given.")
    doc_id = document_id if document_id is not None else str(uuid.uuid4())
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO documents (id, user_id, filename) VALUES (?, ?, ?);", (doc_id, user_id, filename))
    conn.commit()
    conn.close()
    return doc_id
