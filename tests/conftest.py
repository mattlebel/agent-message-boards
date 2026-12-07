import os
import tempfile

_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ.update({
    "DATABASE_URL": f"sqlite:///{_db.name}",
    "LLM_FAKE": "1",
    "DEV_MODE": "1",
    "BASE_URL": "http://testserver",
    "RESEND_API_KEY": "",
    "RESEND_WEBHOOK_SECRET": "",
})

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _db():
    from app.db import init_db

    init_db()
    yield
