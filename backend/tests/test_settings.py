"""Shipped defaults are the best configuration that fits Render's 512 MB (ADR 0001, 0003)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from settings import Settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for field in Settings.model_fields.values():
        monkeypatch.delenv(field.validation_alias, raising=False)


def test_defaults_are_the_512mb_configuration():
    config = Settings().retrieval_config
    assert (config.name, config.chunker) == ("bm25_only", "ast")
    assert config.use_vector is False and config.rerank is False
    assert Settings().enable_index_jobs is False


def test_blank_counts_as_unset(monkeypatch):
    monkeypatch.setenv("REPOMIND_RETRIEVAL_CONFIG", "")
    assert Settings().retrieval_config_name == "bm25_only"


def test_local_override_is_respected(monkeypatch):
    monkeypatch.setenv("REPOMIND_RETRIEVAL_CONFIG", "hybrid")
    assert Settings().retrieval_config.use_vector is True


@pytest.mark.parametrize(
    "name, value",
    [
        ("REPOMIND_CHUNKER", "AST"),  # once silently meant legacy
        ("REPOMIND_RETRIEVAL_CONFIG", "hybird"),
        ("REPOMIND_EMBEDDING_PROVIDER", "openai"),
        ("REPOMIND_BUDGET_CHUNKS", "0"),
        ("REPOMIND_ENABLE_INDEX_JOBS", "maybe"),
    ],
)
def test_bad_values_fail_at_startup_and_name_the_variable(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=name):
        Settings()


def test_origins_are_split_on_commas(monkeypatch):
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://a.example, https://b.example")
    assert Settings().cors_origins == ["https://a.example", "https://b.example"]
