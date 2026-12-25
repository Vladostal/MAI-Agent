"""Compare two Git snapshots using the same isolated FIS outage."""
import asyncio
import inspect
import json
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path


async def run():
    from app import mcp_tools as tools
    from fastmcp.exceptions import ToolError
    from sqlalchemy.exc import OperationalError
    from unittest.mock import MagicMock

    now = 0
    if hasattr(tools, "service_guards"):
        tools.service_guards[tools.Service.FIS]._clock = lambda: now

    db = MagicMock()
    db.scalars.return_value = []
    tools.FisSessionLocal = MagicMock()
    tools.FisSessionLocal.return_value.__enter__.return_value = db
    search = tools.search_synthetic_ege_results
    search = getattr(search, "fn", search)
    series = []
    for now in [0] + [1] * 20 + [32, 33]:
        before = db.scalars.call_count
        db.scalars.side_effect = OperationalError("", {}, OSError("offline")) if now == 1 else None
        try:
            result = search("Demo Test", date(2000, 1, 1))
            if inspect.isawaitable(result):
                result = await result
            assert result["match_count"] == 0 and now != 1
        except (OperationalError, ToolError):
            if now != 1:
                raise
        reached = db.scalars.call_count - before
        assert reached in (0, 1)
        if now == 1:
            series.append(reached)
        else:
            assert reached == 1
    print(json.dumps(series))


def compare():
    root = Path(__file__).resolve().parents[1]
    output = root / "tmp"
    output.mkdir(exist_ok=True)
    results = []
    for ref in ("622b924", "c9ce4c5"):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["git", "archive", ref, "backend/app"], cwd=root,
                           stdout=(Path(folder) / "source.tar").open("wb"), check=True)
            subprocess.run(["tar", "-xf", "source.tar"], cwd=folder, check=True)
            print(ref, flush=True)
            data = subprocess.check_output([
                "docker", "run", "--rm", "--network", "none",
                "-v", f"{folder}:/snapshot:ro", "-v", f"{Path(__file__).resolve()}:/test.py:ro",
                "-e", "DATABASE_URL=sqlite://", "-e", "FIS_DATABASE_URL=sqlite://",
                "-e", "OWN_DATABASE_URL=sqlite://", "mai-agent-develop-check:local",
                "python", "/test.py", "worker"])
            series = json.loads(data.splitlines()[-1])
            print(sum(series), "/ 20", flush=True)
            results.append(series)
    assert results == [[1]*20, [1]*5 + [0]*15]
    page = Path(__file__).with_suffix(".html").read_text(encoding="utf8")
    (output / "comparison.html").write_text(page.replace("RESULTS", json.dumps(results)), encoding="utf8")


if __name__ == "__main__":
    if sys.argv[1:] == ["worker"]:
        sys.path.insert(0, "/snapshot/backend")
        asyncio.run(run())
    else:
        compare()
