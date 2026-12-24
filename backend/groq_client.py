"""Optional LLM reranking on Groq, with the key each user supplies."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Dict, List, Optional

import httpx

from schemas import SearchResult

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_TIMEOUT_SECONDS = 45
RERANKED_RESULT_LIMIT = 8
MAX_CHUNK_CHARS = 1800
# Groq's free tier allows 8,000 tokens a minute on this model, prompt, reasoning and
# answer together. Sending 25 chunks at full length was about 15,700 tokens on fastapi,
# so a free key was refused every time. 16,000 characters is about 4,000-5,000 tokens.
MAX_CANDIDATES_CHARS = 16_000


def coerce_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def build_candidate_payload(candidates: List[Dict]) -> List[Dict]:
    """The candidates as sent to the model, with code trimmed to fit the token budget."""
    payload = [
        {
            "filePath": chunk["path"],
            "symbolName": chunk.get("symbol_name") or "",
            "symbolKind": chunk["symbol_kind"],
            "startLine": chunk["start_line"],
            "endLine": chunk["end_line"],
            "code": "",
        }
        for chunk in candidates
    ]
    if not payload:
        return payload
    left_for_code = max(0, MAX_CANDIDATES_CHARS - len(json.dumps(payload)))
    # Escaping newlines and quotes makes JSON longer than the source; measure it escaped.
    per_chunk = min(MAX_CHUNK_CHARS, left_for_code // len(payload))
    for item, chunk in zip(payload, candidates):
        code = chunk["content"][:per_chunk]
        while code and len(json.dumps(code)) - 2 > per_chunk:
            code = code[: int(len(code) * per_chunk / (len(json.dumps(code)) - 2))]
        item["code"] = code
    return payload


@dataclass
class GroqRankResult:
    results: List[SearchResult]
    ai_error: Optional[str] = None


def clamp_confidence(value: object) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        numeric = 0.0
    return max(0.0, min(1.0, numeric))


def find_candidate_match(ai_item: Dict, candidates: List[Dict]) -> Optional[Dict]:
    file_path = str(ai_item.get("filePath", "")).strip()
    symbol_name = str(ai_item.get("symbolName", "")).strip()
    start_line = coerce_int(ai_item.get("startLine", 0))
    end_line = coerce_int(ai_item.get("endLine", 0))

    exact_matches = [
        chunk
        for chunk in candidates
        if chunk["path"] == file_path
        and chunk["start_line"] == start_line
        and chunk["end_line"] == end_line
        and (chunk.get("symbol_name") or "") == symbol_name
    ]
    if exact_matches:
        return exact_matches[0]

    relaxed_matches = [
        chunk
        for chunk in candidates
        if chunk["path"] == file_path
        and chunk["start_line"] == start_line
        and chunk["end_line"] == end_line
    ]
    if relaxed_matches:
        return relaxed_matches[0]

    if file_path and symbol_name:
        for chunk in candidates:
            if chunk["path"] == file_path and (chunk.get("symbol_name") or "") == symbol_name:
                return chunk

    return None


def parse_groq_json_content(content: object) -> Optional[Dict]:
    if not isinstance(content, str):
        return None

    normalized = content.strip()
    if normalized.startswith("```"):
        normalized = re.sub(r"^```(?:json)?\s*", "", normalized, flags=re.IGNORECASE)
        normalized = re.sub(r"\s*```$", "", normalized)

    for candidate in (normalized, normalized[normalized.find("{") : normalized.rfind("}") + 1]):
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed

    return None


async def rerank_with_groq(
    query: str, groq_api_key: str, candidates: List[Dict], *, model: str
) -> GroqRankResult:
    system_prompt = (
        "You are an AI code search reranker. "
        "Pick only from the provided candidate code chunks. "
        "Return strict JSON only, no markdown, no prose. "
        "Use this exact schema: "
        "{\"results\":[{\"filePath\":\"\",\"symbolName\":\"\",\"startLine\":0,\"endLine\":0,\"confidence\":0,\"reason\":\"\"}]}. "
        "Each result must copy exact filePath, symbolName, startLine, and endLine values from the candidates. "
        "Return at most 8 results ordered best to worst. "
        "Confidence must be a number between 0 and 1. "
        "Reason must be short and concrete."
    )

    user_payload = {
        "query": query,
        "task": "Choose the code chunks that best answer the user's natural-language codebase question.",
        "candidates": build_candidate_payload(candidates),
    }

    request_payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload)},
        ],
    }

    headers = {
        "Authorization": f"Bearer {groq_api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=GROQ_TIMEOUT_SECONDS) as client:
            response = await client.post(
                GROQ_CHAT_COMPLETIONS_URL,
                headers=headers,
                json=request_payload,
            )
    except httpx.TimeoutException:
        return GroqRankResult(results=[], ai_error="Groq timed out. Showing local search results.")
    except httpx.HTTPError:
        return GroqRankResult(results=[], ai_error="Groq request failed. Showing local search results.")

    if response.status_code in {401, 403}:
        return GroqRankResult(
            results=[],
            ai_error="Please add a valid Groq API key to enable AI search. Showing local search results.",
        )
    if response.status_code == 429:
        return GroqRankResult(results=[], ai_error="Groq rate limit reached. Showing local search results.")
    if response.status_code >= 400:
        return GroqRankResult(results=[], ai_error="Groq could not rerank this query. Showing local search results.")

    try:
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
        return GroqRankResult(results=[], ai_error="Groq returned an invalid response. Showing local search results.")

    parsed = parse_groq_json_content(content)
    if not parsed:
        return GroqRankResult(results=[], ai_error="Groq returned malformed JSON. Showing local search results.")

    ai_results = parsed.get("results")
    if not isinstance(ai_results, list):
        return GroqRankResult(results=[], ai_error="Groq returned malformed JSON. Showing local search results.")

    reranked_results: List[SearchResult] = []
    seen_ids = set()

    for item in ai_results[:RERANKED_RESULT_LIMIT]:
        if not isinstance(item, dict):
            continue

        matched_chunk = find_candidate_match(item, candidates)
        if not matched_chunk or matched_chunk["id"] in seen_ids:
            continue

        seen_ids.add(matched_chunk["id"])
        confidence = clamp_confidence(item.get("confidence"))
        reason = str(item.get("reason", "")).strip() or "AI selected this chunk as a relevant semantic match."
        reranked_results.append(
            SearchResult(
                id=matched_chunk["id"],
                file_name=matched_chunk["file_name"],
                path=matched_chunk["path"],
                symbol_name=matched_chunk.get("symbol_name"),
                symbol_kind=matched_chunk["symbol_kind"],
                start_line=matched_chunk["start_line"],
                end_line=matched_chunk["end_line"],
                score=confidence,
                confidence=confidence,
                local_score=matched_chunk["local_score"],
                explanation=reason,
                preview=matched_chunk["preview"],
                code=matched_chunk["content"],
                language=matched_chunk["language"],
                source="groq",
            )
        )

    if not reranked_results:
        return GroqRankResult(results=[], ai_error="Groq could not confidently map results back to code. Showing local search results.")

    reranked_results.sort(key=lambda result: result.confidence, reverse=True)
    return GroqRankResult(results=reranked_results)
