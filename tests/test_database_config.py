import os
from pathlib import Path
import subprocess
import sys


def test_local_postgres_import_without_data_urls(tmp_path):
    env = os.environ.copy()
    env.pop("OWN_DATABASE_URL", None)
    env.pop("FIS_DATABASE_URL", None)
    env.update({
        "DATABASE_URL": "postgresql+psycopg://mai_backend_runtime:placeholder@localhost:5432/mai_backend",
        "OWN_DB_PASSWORD": "own-placeholder",
        "FIS_DB_PASSWORD": "fis-placeholder",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "backend"),
    })
    subprocess.run([sys.executable, "-c", """
from app.main import app
from app.db import engine, own_engine, fis_engine
assert own_engine.url.database == 'mai_agent'
assert fis_engine.url.database == 'mai_fis_gia'
assert len({engine.url.username, own_engine.url.username, fis_engine.url.username}) == 3
assert own_engine.url.password == 'own-placeholder'
assert fis_engine.url.password == 'fis-placeholder'
"""], cwd=tmp_path, env=env, check=True, capture_output=True)
