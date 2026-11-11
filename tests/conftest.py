import os
import tempfile
import pytest

# Ensure isolated temporary SQLite database for test execution
_test_dir = tempfile.mkdtemp()
_test_db = os.path.join(_test_dir, "test.sqlite3")
os.environ["DB_PATH"] = _test_db
os.environ["VK_GROUP_TOKEN"] = ""
os.environ["INTERNAL_PUSH_TOKEN"] = "test_internal_token"

import config
config.DB_PATH = _test_db

from db import init_db, get_connection

@pytest.fixture(autouse=True, scope="session")
def setup_test_db():
    init_db()
    # Ensure spot_id exists for existing tests before 1.1 migration is committed
    conn = get_connection()
    c = conn.cursor()
    c.execute("PRAGMA table_info(station_readings);")
    cols = [r[1] for r in c.fetchall()]
    if "spot_id" not in cols:
        c.execute("ALTER TABLE station_readings ADD COLUMN spot_id TEXT;")
    conn.commit()
    conn.close()
