from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.models import Transaction
from app.services.pdf_parser.types import ParsedStatement, ParsedTransaction
from app.services.upload_pipeline import ingest_statement

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "phonepe_sample.pdf"


def _upload_pdf(client: TestClient) -> dict:
    with FIXTURE.open("rb") as handle:
        response = client.post(
            "/api/statements/upload",
            files={"file": ("phonepe_sample.pdf", handle, "application/pdf")},
        )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.usefixtures("requires_postgres")
def test_upload_statement_parses_fixture(auth_client: TestClient) -> None:
    body = _upload_pdf(auth_client)
    assert body["parsed_count"] == 139
    assert body["new_count"] == 139
    assert body["needs_review_count"] >= 0


@pytest.mark.usefixtures("requires_postgres")
def test_reupload_same_pdf_is_idempotent(auth_client: TestClient) -> None:
    _upload_pdf(auth_client)
    second = _upload_pdf(auth_client)
    assert second["parsed_count"] == 139
    assert second["new_count"] == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("requires_postgres")
async def test_dedup_is_global_by_transaction_ref(
    auth_client: TestClient,
    db_engine: AsyncEngine,
) -> None:
    _upload_pdf(auth_client)
    session_factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with session_factory() as session:
        total = (await session.execute(select(func.count(Transaction.id)))).scalar_one()
        refs = (
            await session.execute(
                select(func.count(func.distinct(Transaction.transaction_ref)))
            )
        ).scalar_one()
    assert total == 139
    assert refs == 139


@pytest.mark.asyncio
async def test_ingest_warns_on_partially_parsed_statement() -> None:
    parsed = ParsedStatement(
        period_start=date(2026, 5, 1),
        period_end=date(2026, 5, 31),
        raw_text="",
        transactions=[
            ParsedTransaction(
                date=date(2026, 5, 1),
                time=None,
                description="Paid to Cafe",
                merchant_raw="Cafe",
                amount=Decimal("100.00"),
                type="debit",
                transaction_ref="REF1",
                utr_no=None,
                account_last4=None,
            )
        ],
        failed_block_count=2,
    )
    db = AsyncMock()
    # REF1 already exists, so nothing new is categorized or inserted.
    db.scalars.return_value = MagicMock(all=MagicMock(return_value=["REF1"]))
    with (
        patch(
            "app.services.upload_pipeline.parse_phonepe_pdf", return_value=parsed
        ),
        patch(
            "app.services.upload_pipeline.get_or_create_statement",
            new=AsyncMock(return_value=SimpleNamespace(id=7)),
        ),
    ):
        summary = await ingest_statement(
            pdf_bytes=b"pdf", filename="statement.pdf", db=db, llm=MagicMock()
        )
    assert summary.warnings == ["phonepe_parse_partial:2"]
