import os
import tempfile
import pytest

# Ensure isolated temporary SQLite database for test execution
_test_dir = tempfile.mkdtemp()
_test_db = os.path.join(_test_dir, "test.sqlite3")
os.environ["DB_PATH"] = _test_db
os.environ["ICE_MEDIA_DIR"] = os.path.join(_test_dir, "media", "ice")
os.environ["VK_GROUP_TOKEN"] = ""
os.environ["INTERNAL_PUSH_TOKEN"] = "test_internal_token"

import config
config.DB_PATH = _test_db

from db import init_db, get_connection

@pytest.fixture(autouse=True, scope="session")
def setup_test_db():
    init_db()
