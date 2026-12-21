"""Conservative shared lookup for admissions-approved semantic answers."""

from __future__ import annotations

import re

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import CachedChatMessage, VerifiedSemanticAnswer

_SENSITIVE = re.compile(
    r"\b(фио|фамили\w*|имя абитуриента|дата рождения|родил\w*|"
    r"мой балл\w*|мои балл\w*|балл\w*|результат\w* егэ|"
    r"сколько у меня балл\w*)\b|\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b",
    re.IGNORECASE,
)
_CONTEXT = re.compile(r"^(?:а\b|и\b)|\b(а если|а тогда|а для этого|а в таком случае|уточни|ещ[её]|почему тогда)\b", re.I)
_BUDGET = re.compile(r"\b(бюджет\w*|бесплатн\w*)\b", re.I)
_PAID = re.compile(r"\b(платн\w*|коммерч\w*|договор\w*|оплат\w*)\b|\bза плату\b", re.I)


def cache_eligible(text: str, *, has_image: bool = False) -> bool:
    normalized = text.strip()
    return bool(normalized) and not has_image and not _SENSITIVE.search(normalized) and not _CONTEXT.search(normalized)


def query_basis(text: str) -> str | None:
    budget = bool(_BUDGET.search(text))
    paid = bool(_PAID.search(text))
    if budget == paid:
        return None
    return "budget" if budget else "paid"


async def embed(text: str) -> list[float] | None:
    settings = get_settings()
    if not settings.embedding_base_url or not settings.embedding_api_key:
        return None
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(
                settings.embedding_base_url.rstrip("/") + "/embeddings",
                headers={"Authorization": f"Bearer {settings.embedding_api_key}"},
                json={"model": settings.embedding_model, "input": text},
            )
            response.raise_for_status()
            vector = response.json()["data"][0]["embedding"]
        return vector if len(vector) == settings.embedding_dimensions else None
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        return None


async def find_answer(db: Session, question: str, *, has_image: bool = False) -> str | None:
    if not cache_eligible(question, has_image=has_image):
        return None
    year_match = re.search(r"\b(2025|2026)\b", question)
    basis = query_basis(question)
    if year_match is None or basis is None:
        return None
    vector = await embed(question)
    if vector is None:
        return None
    settings = get_settings()
    # No threshold is enabled until it has been calibrated against the reviewed set.
    threshold = settings.semantic_cache_similarity_threshold
    if threshold is None:
        return None
    query = select(
        VerifiedSemanticAnswer,
        VerifiedSemanticAnswer.embedding.cosine_distance(vector).label("distance"),
    ).where(
        VerifiedSemanticAnswer.embedding_model == settings.embedding_model,
        VerifiedSemanticAnswer.is_test.is_(False),
    )
    query = query.where(VerifiedSemanticAnswer.campaign_year == int(year_match.group(1)))
    if basis == "budget":
        query = query.where(VerifiedSemanticAnswer.question.ilike("%бюдж%") | VerifiedSemanticAnswer.question.ilike("%бесплат%"))
    else:
        query = query.where(
            VerifiedSemanticAnswer.question.ilike("%платн%")
            | VerifiedSemanticAnswer.question.ilike("%коммерч%")
            | VerifiedSemanticAnswer.question.ilike("%договор%")
            | VerifiedSemanticAnswer.question.ilike("%оплат%")
        )
    result = db.execute(
        query
        .order_by("distance")
        .limit(1)
    ).first()
    if result is None:
        return None
    row, distance = result
    return row.answer if float(distance) <= 1 - threshold else None


def store_cached_exchange(db: Session, session_id, question: str, answer: str) -> None:
    db.add_all((
        CachedChatMessage(session_id=session_id, role="user", content=question),
        CachedChatMessage(session_id=session_id, role="assistant", content=answer),
    ))
    db.commit()


def cached_history(db: Session, session_id) -> list[dict[str, str]]:
    return [
        {"role": row.role, "content": row.content}
        for row in db.scalars(
            select(CachedChatMessage).where(CachedChatMessage.session_id == session_id)
            .order_by(CachedChatMessage.id)
        )
    ]
