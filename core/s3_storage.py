import os
import psycopg2
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

_conn = None


def _get_conn():
    """Lazy DB connection (similar to _get_s3)"""
    global _conn
    if _conn is None:
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL not set in .env")

        _conn = psycopg2.connect(DATABASE_URL)
        _conn.autocommit = True

        _init_tables()

    return _conn


def _init_tables():
    """Create tables if not exist"""
    conn = _conn
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS artifacts (
        id SERIAL PRIMARY KEY,
        key TEXT,
        content TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    conn.commit()
    cursor.close()


# 📄 FILE STORAGE (still local)
BASE_DIR = "local_storage"
os.makedirs(BASE_DIR, exist_ok=True)


def _get_file_path(key):
    return os.path.join(BASE_DIR, key.replace("/", os.sep))


def upload_file(local_path: str, s3_key: str) -> bool:
    """Store files locally (like S3 upload_file)"""
    try:
        dest = _get_file_path(s3_key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)

        with open(local_path, "rb") as src, open(dest, "wb") as dst:
            dst.write(src.read())

        print(f"✅ File saved locally: {dest}")
        return True

    except Exception as e:
        print(f"⚠️ upload_file failed: {e}")
        return False


# 🧠 TEXT STORAGE (DB replaces S3)
def upload_text(content: str, s3_key: str) -> bool:
    try:
        conn = _get_conn()
        cursor = conn.cursor()

        cursor.execute(
            "INSERT INTO artifacts (key, content) VALUES (%s, %s)",
            (s3_key, content)
        )

        conn.commit()
        cursor.close()

        print(f"✅ DB upload OK: {s3_key}")
        return True

    except Exception as e:
        print(f"⚠️ upload_text failed: {e}")
        return False


def download_text(s3_key: str) -> str:
    try:
        conn = _get_conn()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT content FROM artifacts WHERE key=%s ORDER BY id DESC LIMIT 1",
            (s3_key,)
        )

        result = cursor.fetchone()
        cursor.close()

        return result[0] if result else ""

    except Exception as e:
        print(f"⚠️ download_text failed: {e}")
        return ""


def list_files(prefix: str) -> list:
    try:
        conn = _get_conn()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT key FROM artifacts WHERE key LIKE %s",
            (prefix + "%",)
        )

        results = cursor.fetchall()
        cursor.close()

        return [row[0] for row in results]

    except Exception as e:
        print(f"⚠️ list_files failed: {e}")
        return []