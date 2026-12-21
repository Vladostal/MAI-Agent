import json
import asyncio
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from app.semantic_cache import cache_eligible
from app import semantic_cache


def test_synthetic_semantic_cache_benchmark_has_requested_counts():
    path = Path(__file__).parent / "fixtures" / "semantic_cache_questions.json"
    benchmark = json.loads(path.read_text(encoding="utf-8"))
    assert len(benchmark["paraphrases"]) == 30
    assert len(benchmark["near_misses"]) == 30
    assert "no admissions-approved answers" in benchmark["notice"]
    assert {item["intent"] for item in benchmark["paraphrases"]} == {
        "budget_2025", "budget_2026", "paid_2025", "paid_2026"
    }
    assert {item["intent"] for item in benchmark["near_misses"]} == {
        "budget_2025", "budget_2026", "paid_2025", "paid_2026"
    }
    assert len(benchmark["test_answers"]) == 4
    assert all(item["is_test"] for item in benchmark["test_answers"])
    assert all(item.get("source_url", "").startswith("https://") for item in benchmark["test_answers"])
    assert all(item["approval_status"] == "user_confirmed_not_admissions_approved" for item in benchmark["test_answers"])


def test_cache_bypasses_sensitive_contextual_and_image_queries():
    assert not cache_eligible("Мои баллы ЕГЭ 2025 года")
    assert not cache_eligible("Дата рождения 01.02.2008")
    assert not cache_eligible("А если я поступаю на платное?")
    assert not cache_eligible("Какие условия бюджета в 2025?", has_image=True)
    assert cache_eligible("Какие условия поступления на бюджет в 2025 году?")
    assert semantic_cache.query_basis("бюджет") == "budget"
    assert semantic_cache.query_basis("платное обучение") == "paid"
    assert semantic_cache.query_basis("бюджет или платное") is None


def test_cache_query_excludes_test_rows_and_rejects_distant_near_miss(monkeypatch):
    monkeypatch.setattr(semantic_cache, "get_settings", lambda: SimpleNamespace(
        embedding_base_url="https://relay.invalid/v1", embedding_api_key="fake",
        embedding_model="bge-m3", embedding_dimensions=1024,
        semantic_cache_similarity_threshold=0.98,
    ))
    async def fake_embed(_):
        return [0.0] * 1024
    monkeypatch.setattr(semantic_cache, "embed", fake_embed)

    class Result:
        def first(self):
            return (SimpleNamespace(answer="approved answer"), 0.05)

    class Db:
        def execute(self, query):
            sql = str(query.compile(dialect=postgresql.dialect()))
            assert "is_test IS false" in sql
            assert "campaign_year =" in sql
            assert sql.count("ILIKE") >= 2
            return Result()

    assert asyncio.run(semantic_cache.find_answer(Db(), "бюджет 2025")) is None


def test_one_thousand_known_paraphrase_cache_lookups_use_cache_path(monkeypatch):
    monkeypatch.setattr(semantic_cache, "get_settings", lambda: SimpleNamespace(
        embedding_base_url="https://relay.invalid/v1", embedding_api_key="fake",
        embedding_model="bge-m3", embedding_dimensions=1024,
        semantic_cache_similarity_threshold=0.95,
    ))
    async def fake_embed(_):
        return [0.0] * 1024
    monkeypatch.setattr(semantic_cache, "embed", fake_embed)

    class Result:
        def first(self):
            return (SimpleNamespace(answer="approved fixture answer"), 0.01)

    class Db:
        def execute(self, _query):
            return Result()

    benchmark = json.loads(
        (Path(__file__).parent / "fixtures" / "semantic_cache_questions.json").read_text(encoding="utf-8")
    )
    questions = [benchmark["paraphrases"][index % 30]["question"] for index in range(1000)]

    async def run_all():
        return await asyncio.gather(*(semantic_cache.find_answer(Db(), question) for question in questions))

    answers = asyncio.run(run_all())
    assert len(answers) == 1000
    assert all(answer == "approved fixture answer" for answer in answers)
