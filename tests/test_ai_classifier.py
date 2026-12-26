"""Camada de IA: seleção só de ambíguas, JSON estrito, fallback determinístico e log de custo."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.ai.classifier import (
    AMBIGUOUS_CATEGORY_VALUES,
    CONFIDENCE_THRESHOLD,
    FALLBACK_MODEL,
    AIClassification,
    LLMError,
    LLMTimeoutError,
    classify_pending,
    keyword_classify,
    parse_llm_output,
    select_candidates,
)
from app.exporters.powerbi import VIEWS_SQL_PATH
from app.models import AIUsageLog, Invoice, InvoiceClassification
from tests.fakes import FakeLLM, valid_json


def _logs(db, org="org_a") -> list[AIUsageLog]:
    return list(db.scalars(select(AIUsageLog).where(AIUsageLog.organization_id == org).order_by(AIUsageLog.id)))


def _ambiguous_numbers(manifest) -> set[str]:
    return {a["invoice_number"] for a in manifest["ambiguous_invoices"]}


def test_only_ambiguous_uncategorized_invoices_are_candidates(loaded_db, manifest):
    candidates = select_candidates(loaded_db, "org_a")
    numbers = {inv.invoice_number for inv, _ in candidates}
    assert numbers == _ambiguous_numbers(manifest)
    # Faturas com categoria definida na origem (resolvidas pelo SQL) nunca entram.
    assert all(inv.category is None or inv.category.strip().lower() in AMBIGUOUS_CATEGORY_VALUES
               for inv, _ in candidates)
    supplier_hint = {inv.invoice_number: hint for inv, hint in candidates}
    assert supplier_hint["TNV-2026-0100"] == "hardware"  # fornecedor com categoria única conhecida
    assert supplier_hint["GHZ-2026-0001"] is None


def test_llm_is_never_called_for_invoices_resolved_by_sql(loaded_db, manifest):
    llm = FakeLLM()
    run = classify_pending(loaded_db, "org_a", llm)

    called = {json.loads(c.split("<fatura>\n", 1)[1].split("\n</fatura>")[0])["invoice_number"] for c in llm.calls}
    # TechNova sai pelo histórico SQL; só as 5 realmente ambíguas chegam ao LLM.
    assert called == _ambiguous_numbers(manifest) - {"TNV-2026-0100"}
    assert run.candidates == 6
    assert run.resolved_by_sql_history == 1
    assert run.resolved_by_llm == 5 and run.resolved_by_fallback == 0
    assert run.llm_calls == 5


def test_fallback_without_api_key_classifies_deterministically(loaded_db, manifest):
    run = classify_pending(loaded_db, "org_a", llm=None)
    assert run.resolved_by_fallback == 5 and run.resolved_by_llm == 0 and run.llm_calls == 0

    by_number = {r.invoice_number: r for r in run.results}
    for expected in manifest["ambiguous_invoices"]:
        outcome = by_number[expected["invoice_number"]]
        assert outcome.category == expected["expected_category"]
        assert outcome.resolution_source == expected["expected_resolution_without_api_key"]
        assert outcome.needs_human_review is expected["expected_needs_human_review"]

    logs = _logs(loaded_db)
    assert len(logs) == 5  # histórico SQL não é execução de IA
    assert all(log.used_fallback and log.fallback_reason == "no_api_key" for log in logs)
    assert all(log.prompt_tokens == 0 and log.completion_tokens == 0 for log in logs)
    assert all(log.model == FALLBACK_MODEL and log.latency_ms >= 0 for log in logs)


def test_valid_llm_response_is_used_and_cost_is_logged(loaded_db):
    llm = FakeLLM(valid_json("software", 0.91), prompt_tokens=150, completion_tokens=40)
    run = classify_pending(loaded_db, "org_a", llm)
    assert run.prompt_tokens == 5 * 150 and run.completion_tokens == 5 * 40

    logs = _logs(loaded_db)
    assert len(logs) == 5
    for log in logs:
        assert log.organization_id == "org_a"
        assert log.invoice_id is not None
        assert log.model == "fake-model-1" and log.provider == "fake"
        assert (log.prompt_tokens, log.completion_tokens) == (150, 40)
        assert log.used_fallback is False and log.fallback_reason is None
        assert isinstance(log.latency_ms, int)

    clf = loaded_db.scalars(
        select(InvoiceClassification).where(InvoiceClassification.resolution_source == "ai_llm")
    ).all()
    assert len(clf) == 5 and all(c.category == "software" and c.model == "fake-model-1" for c in clf)


@pytest.mark.parametrize(
    ("behavior", "reason", "tokens_logged"),
    [
        (LLMTimeoutError("demorou"), "timeout", False),
        (TimeoutError("demorou"), "timeout", False),
        (LLMError("503"), "llm_error", False),
        (RuntimeError("boom"), "llm_error", False),
        ("Claro! Segue a classificação: {}", "parse_error", True),
        ('```json\n{"category": "software"}\n```', "parse_error", True),
        (json.dumps({"category": "software", "confidence": "0.9", "executive_summary": "x" * 20,
                     "needs_human_review": False}), "parse_error", True),           # string != float (strict)
        (json.dumps({"category": "marketing", "confidence": 0.9, "executive_summary": "x" * 20,
                     "needs_human_review": False}), "parse_error", True),           # fora da taxonomia
        (json.dumps({"category": "software", "confidence": 0.9, "executive_summary": "x" * 20,
                     "needs_human_review": False, "extra": 1}), "parse_error", True),  # campo extra
        (valid_json("software", 0.55), "low_confidence", True),
        (valid_json("software", CONFIDENCE_THRESHOLD - 0.01), "low_confidence", True),
    ],
)
def test_fallback_triggers_are_logged(loaded_db, manifest, behavior, reason, tokens_logged):
    llm = FakeLLM(behavior, prompt_tokens=100, completion_tokens=30)
    run = classify_pending(loaded_db, "org_a", llm)

    assert run.resolved_by_fallback == 5 and run.resolved_by_llm == 0
    expected = {a["invoice_number"]: a["expected_category"] for a in manifest["ambiguous_invoices"]}
    assert all(r.category == expected[r.invoice_number] for r in run.results)

    logs = _logs(loaded_db)
    assert len(logs) == 5
    assert all(log.used_fallback and log.fallback_reason == reason for log in logs)
    assert all(log.model == "fake-model-1" for log in logs)  # o modelo tentado fica registrado
    assert all((log.prompt_tokens > 0) is tokens_logged for log in logs)


def test_confidence_at_threshold_is_accepted(loaded_db):
    run = classify_pending(loaded_db, "org_a", FakeLLM(valid_json("hardware", CONFIDENCE_THRESHOLD)))
    assert run.resolved_by_llm == 5 and run.resolved_by_fallback == 0


def test_classification_is_idempotent_and_tenant_isolated(loaded_db, db, sample_dir, manifest):
    first = classify_pending(loaded_db, "org_a", FakeLLM())
    assert first.candidates == 6

    llm = FakeLLM()
    second = classify_pending(loaded_db, "org_a", llm)
    assert second.candidates == 0 and llm.calls == []  # nada é reclassificado (custo zero)
    assert len(_logs(loaded_db)) == 5

    assert classify_pending(db, "org_b", FakeLLM()).candidates == 0
    assert db.scalar(select(func.count(AIUsageLog.id)).where(AIUsageLog.organization_id == "org_b")) == 0


def test_strict_schema_contract():
    ok = parse_llm_output("  " + valid_json("nuvem", 1) + "\n")  # int 1 é aceito como float em JSON
    assert ok.category == "nuvem" and ok.confidence == 1.0
    for bad in (
        '{"category": "nuvem"}',
        valid_json("nuvem", 1.2),
        json.dumps({"category": "nuvem", "confidence": 0.9, "executive_summary": "curto",
                    "needs_human_review": False}),
        json.dumps({"category": "nuvem", "confidence": 0.9, "executive_summary": "x" * 20,
                    "needs_human_review": "false"}),
    ):
        with pytest.raises(ValidationError):
            AIClassification.model_validate_json(bad)


def test_keyword_classifier_confidence_rules(loaded_db):
    inv = {i.invoice_number: i for i in loaded_db.scalars(select(Invoice))}
    software = keyword_classify(inv["ALF-2026-0001"])
    assert software.category == "software" and software.confidence >= CONFIDENCE_THRESHOLD
    assert software.needs_human_review is False
    unknown = keyword_classify(inv["GHZ-2026-0001"])
    assert unknown.category == "outros" and unknown.confidence == 0.0 and unknown.needs_human_review


def test_ambiguous_values_in_sync_with_powerbi_views():
    sql = VIEWS_SQL_PATH.read_text(encoding="utf-8").lower()
    for value in AMBIGUOUS_CATEGORY_VALUES:
        assert f"'{value}'" in sql


def test_classify_endpoint_uses_fallback_without_key(client, sample_dir, manifest):
    for path in (sample_dir / "invoices.csv", sample_dir / manifest["ambiguous_csv_file"]):
        with path.open("rb") as fh:
            client.post("/upload", files={"file": (path.name, fh)}, data={"organization_id": "org_a"})

    resp = client.post("/classify", json={"organization_id": "org_a"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["candidates"] == 6
    assert body["resolved_by_sql_history"] == 1 and body["resolved_by_fallback"] == 5
    assert body["llm_calls"] == 0 and body["prompt_tokens"] == 0
    assert {r["fallback_reason"] for r in body["results"] if r["used_fallback"]} == {"no_api_key"}

    again = client.post("/classify", json={"organization_id": "org_a"}).json()
    assert again["candidates"] == 0


def test_anthropic_adapter_maps_usage_and_errors(monkeypatch):
    """Adaptador real sem rede: messages.create é substituído."""
    from types import SimpleNamespace

    import anthropic
    import httpx2

    from app.ai.classifier import AnthropicLLMClient

    client = AnthropicLLMClient(api_key="sk-test", model="claude-haiku-4-5-20251001", timeout_seconds=1)
    fake_msg = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=valid_json("telecom", 0.88))],
        usage=SimpleNamespace(input_tokens=210, output_tokens=55),
        model="claude-haiku-4-5-20251001",
    )
    monkeypatch.setattr(client._client.messages, "create", lambda **kw: fake_msg)
    resp = client.complete("sys", "user")
    assert (resp.prompt_tokens, resp.completion_tokens, resp.model) == (210, 55, "claude-haiku-4-5-20251001")
    assert parse_llm_output(resp.text).category == "telecom"

    def _timeout(**kw):
        raise anthropic.APITimeoutError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))

    monkeypatch.setattr(client._client.messages, "create", _timeout)
    with pytest.raises(LLMTimeoutError):
        client.complete("sys", "user")


def test_default_client_is_none_without_api_key():
    from app.ai.classifier import get_default_llm_client

    assert get_default_llm_client() is None  # conftest remove ANTHROPIC_API_KEY
