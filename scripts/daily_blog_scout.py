#!/usr/bin/env python3
"""Daily, evidence-only Fast Follower research for Tistory topic candidates.

This job reads existing topic candidates, queries NAVER's official Blog Search and
DataLab APIs, then adds source references and relative search trend evidence.
It never drafts or publishes posts. A candidate stays blocked until a real +1
proof (calculation, direct capture, or deadline) is manually recorded and verified.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
DATALAB_URL = "https://naverapihub.apigw.ntruss.com/search-trend/v1/search"
BLOG_SEARCH_URL = "https://naverapihub.apigw.ntruss.com/search/v1/blog"
MAX_TOPICS_PER_DATALAB_REQUEST = 5
PLUS_ONE_KINDS = {"calculation", "direct_capture", "deadline"}
TREND_NOTE = (
    "NAVER DataLab 상대 검색 추이 지수(기간 내 최고점=100); 절대 검색량이 아니며 "
    "개별 주제 간 수치를 직접 비교하지 말 것."
)


def is_tistory_topic(topic: dict[str, Any]) -> bool:
    labels = " ".join(str(topic.get(k, "")) for k in ("blog", "channel", "target"))
    return "티스토리" in labels.lower() or "tistory" in labels.lower()


def topic_query(topic: dict[str, Any]) -> str:
    raw = topic.get("search_query") or topic.get("title") or topic.get("name") or ""
    query = re.sub(r"\s+", " ", str(raw)).strip()
    if not query:
        raise ValueError("A Tistory topic has no usable title or search_query")
    # Keep the user's topic intact when possible. The provider applies its own
    # query validation; do not silently replace it with a different phrase.
    return query[:100]


def _headers(client_id: str, client_secret: str, *, json_body: bool = False) -> dict[str, str]:
    headers = {
        "X-NCP-APIGW-API-KEY-ID": client_id,
        "X-NCP-APIGW-API-KEY": client_secret,
        "User-Agent": "blog-pipeline-daily-scout/1.0",
    }
    if json_body:
        headers["Content-Type"] = "application/json; charset=utf-8"
    return headers


def _request_json(url: str, headers: dict[str, str], body: bytes | None = None) -> dict[str, Any]:
    request = Request(url, data=body, headers=headers, method="POST" if body is not None else "GET")
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urlopen(request, timeout=25) as response:
                raw = response.read(4_000_000)
            decoded = json.loads(raw.decode("utf-8"))
            if not isinstance(decoded, dict):
                raise ValueError("NAVER API returned a non-object JSON response")
            return decoded
        except HTTPError as exc:
            # Do not print response bodies: provider errors may include request
            # context. Authentication values are never logged.
            last_error = RuntimeError(f"NAVER API HTTP {exc.code}")
            if exc.code not in (429, 500, 502, 503, 504) or attempt:
                break
        except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            last_error = RuntimeError(f"NAVER API request/response failed ({type(exc).__name__})")
            if attempt:
                break
        if attempt == 0:
            time.sleep(2)
    raise RuntimeError(str(last_error or "NAVER API request failed"))


def _normalised_naver_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    allowed = {"blog.naver.com", "m.blog.naver.com", "openapi.naver.com"}
    if host not in allowed or parsed.scheme.lower() not in {"http", "https"}:
        return None
    if parsed.username or parsed.password or (port is not None and port not in {80, 443}):
        return None
    if host == "openapi.naver.com" and not (parsed.path == "/l" or parsed.path.startswith("/l/")):
        return None
    return urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))


def _valid_blog_url(value: Any) -> bool:
    normalised = _normalised_naver_url(value)
    if not normalised:
        return False
    return (urlsplit(normalised).hostname or "") in {"blog.naver.com", "m.blog.naver.com"}


class _NaverOnlyRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_url = _normalised_naver_url(newurl)
        if not safe_url:
            raise RuntimeError("NAVER search result redirect left the Naver domain allowlist")
        return super().redirect_request(req, fp, code, msg, headers, safe_url)


def _resolve_benchmark_link(value: Any) -> str | None:
    safe_url = _normalised_naver_url(value)
    if not safe_url:
        return None
    parsed = urlsplit(safe_url)
    if parsed.hostname in {"blog.naver.com", "m.blog.naver.com"}:
        return safe_url
    request = Request(safe_url, headers={"User-Agent": "blog-pipeline-daily-scout/1.0", "Range": "bytes=0-0"})
    opener = build_opener(_NaverOnlyRedirect())
    try:
        with opener.open(request, timeout=15) as response:
            final_url = response.geturl()
    except Exception as exc:
        raise RuntimeError(f"NAVER benchmark URL could not be safely resolved ({type(exc).__name__})") from None
    return _normalised_naver_url(final_url) if _valid_blog_url(final_url) else None


def _blog_result(topic: dict[str, Any], query: str, headers: dict[str, str]) -> dict[str, Any] | None:
    params = urlencode({"query": query, "display": 10, "sort": "sim", "format": "json"})
    response = _request_json(f"{BLOG_SEARCH_URL}?{params}", headers)
    items = response.get("items") or []
    if not items:
        return None
    first = items[0]
    link = _resolve_benchmark_link(first.get("link"))
    if not link:
        return None
    return {
        "provider": "NAVER Blog Search API",
        "query": query,
        "rank": 1,
        "ranking_scope": "NAVER 블로그 검색 API의 sim 정렬 결과 중 1위. 네이버 통합검색 전체 1위라는 뜻은 아님.",
        "title": re.sub(r"<[^>]*>", "", str(first.get("title", ""))).strip(),
        "url": link,
        "published_at": first.get("postdate") or None,
    }


def _trend_keyword(query: str) -> str:
    # DataLab Search Trend rejects long full-sentence titles with punctuation (HTTP 400).
    cleaned = re.sub(r"[^0-9A-Za-z가-힣\s]", " ", query)
    words = [w for w in cleaned.split() if len(w) >= 2]
    short = " ".join(words[:2]).strip()
    return (short or query)[:20].strip()


def _datalab_batch(candidates: list[tuple[str, dict[str, Any], str]], headers: dict[str, str], start_date: str, end_date: str) -> dict[str, dict[str, Any]]:
    groups = [
        {"groupName": str(topic.get("id") or f"topic_{index_key}")[:40], "keywords": [_trend_keyword(query)]}
        for index_key, topic, query in candidates
    ]
    body = json.dumps({
        "startDate": start_date,
        "endDate": end_date,
        "timeUnit": "date",
        "keywordGroups": groups,
    }, ensure_ascii=False).encode("utf-8")
    try:
        response = _request_json(DATALAB_URL, _headers(
            headers["X-NCP-APIGW-API-KEY-ID"], headers["X-NCP-APIGW-API-KEY"], json_body=True
        ), body)
        by_group = {str(r.get("title")): r for r in response.get("results", []) if isinstance(r, dict)}
    except RuntimeError as exc:
        if "HTTP 400" in str(exc):
            by_group = {}
        else:
            raise
    out: dict[str, dict[str, Any]] = {}
    for (index_key, topic, query), group in zip(candidates, groups):
        result = by_group.get(group["groupName"], {})
        points = result.get("data") or []
        vals = []
        for point in points:
            try:
                vals.append({"period": str(point["period"]), "relative_index": float(point["ratio"])})
            except (KeyError, TypeError, ValueError):
                continue
        out[index_key] = {
            "provider": "NAVER DataLab Search Trend API",
            "query": group["keywords"][0],
            "period_start": start_date,
            "period_end": end_date,
            "time_unit": "date",
            "points": vals,
            "max_relative_index": max((v["relative_index"] for v in vals), default=None),
            "latest_relative_index": vals[-1]["relative_index"] if vals else None,
            "note": TREND_NOTE,
        }
    return out


def _plus_one_is_verified(topic: dict[str, Any]) -> bool:
    proof = topic.get("plus_one_proof")
    if not isinstance(proof, dict):
        return False
    kind = proof.get("kind")
    evidence_ref = proof.get("evidence_url") or proof.get("evidence_ref")
    return (
        proof.get("status") == "verified"
        and kind in PLUS_ONE_KINDS
        and bool(str(proof.get("claim", "")).strip())
        and isinstance(evidence_ref, str)
        and bool(evidence_ref.strip())
    )


def _gate_status(benchmark: dict[str, Any] | None, demand: dict[str, Any], topic: dict[str, Any]) -> str:
    if not _valid_blog_url(benchmark.get("url") if isinstance(benchmark, dict) else None):
        return "pending_benchmark"
    if demand.get("max_relative_index") is None:
        return "pending_demand_evidence"
    if not _plus_one_is_verified(topic):
        return "pending_plus_one_proof"
    return "ready"


def research(
    topics_path: Path,
    buffer_path: Path,
    client_id: str,
    client_secret: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not client_id or not client_secret:
        raise RuntimeError("Missing NAVER_CLIENT_ID or NAVER_CLIENT_SECRET repository secret")
    with topics_path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("data/topics.json must be an object")

    all_topics: list[dict[str, Any]] = []
    for bucket in ("items", "topics"):
        rows = data.get(bucket, [])
        if isinstance(rows, list):
            all_topics.extend(row for row in rows if isinstance(row, dict))
    candidates = [(str(i), t, topic_query(t)) for i, t in enumerate(all_topics) if is_tistory_topic(t)]
    if not candidates:
        raise RuntimeError("No Tistory topic candidates found; refusing to write an empty scout run")

    current = (now or datetime.now(KST)).astimezone(KST)
    end_date = current.date()
    start_date = end_date - timedelta(days=29)
    headers = _headers(client_id, client_secret)

    # Fetch all results before writing anything. An API outage cannot leave a
    # partly refreshed public data file.
    benchmarks: dict[str, dict[str, Any] | None] = {}
    for index_key, topic, query in candidates:
        benchmarks[index_key] = _blog_result(topic, query, headers)
    demand: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(candidates), MAX_TOPICS_PER_DATALAB_REQUEST):
        batch = candidates[offset:offset + MAX_TOPICS_PER_DATALAB_REQUEST]
        demand.update(_datalab_batch(batch, headers, start_date.isoformat(), end_date.isoformat()))

    stamp = current.isoformat(timespec="seconds")
    for index_key, topic, query in candidates:
        previous = topic.get("fast_follower_evidence")
        previous = previous if isinstance(previous, dict) else {}
        benchmark = benchmarks[index_key]
        if benchmark is None:
            benchmark_state: dict[str, Any] = {"status": "no_result", "query": query, "checked_at": stamp}
            if isinstance(previous.get("benchmark"), dict) and previous["benchmark"].get("url"):
                benchmark_state["last_known_benchmark"] = previous["benchmark"]
            topic["benchmark_url"] = None
        else:
            benchmark_state = {**benchmark, "status": "verified", "checked_at": stamp}
            topic["benchmark_url"] = benchmark["url"]
        topic["search_demand_evidence"] = demand[index_key]
        proof = topic.get("plus_one_proof")
        topic["plus_one_differentiator"] = {
            "status": "verified" if _plus_one_is_verified(topic) else "proof_required",
            "plan": topic.get("plus_one_plan") or None,
            "proof": proof if isinstance(proof, dict) else None,
            "required_proof_types": sorted(PLUS_ONE_KINDS),
        }
        topic["fast_follower_evidence"] = {
            "last_scout_at": stamp,
            "benchmark": benchmark_state,
            "demand": demand[index_key],
            "plus_one_status": "verified" if _plus_one_is_verified(topic) else "proof_required",
            "gate_status": _gate_status(benchmark, demand[index_key], topic),
        }

    data["total"] = len(all_topics)
    data["updated_at"] = stamp
    tistory_total = len(candidates)
    verified = sum(
        1 for _, topic, _ in candidates
        if topic.get("fast_follower_evidence", {}).get("gate_status") == "ready"
    )

    with buffer_path.open(encoding="utf-8") as stream:
        buffer = json.load(stream)
    buffer["updated_at"] = stamp
    buffer["topics_total"] = len(all_topics)
    buffer["fast_follower_total"] = tistory_total
    buffer["fast_follower_verified_count"] = verified
    buffer["last_scout_at"] = stamp
    buffer["last_scout_status"] = "success"
    buffer["scout_workflow"] = "daily_blog_scout.yml · 조사 결과만 갱신 · 글 발행 없음"

    _atomic_json_write(topics_path, data)
    _atomic_json_write(buffer_path, buffer)
    return {
        "topics_total": len(all_topics),
        "tistory_total": tistory_total,
        "fast_follower_verified_count": verified,
        "scouted_at": stamp,
    }


def _atomic_json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    try:
        result = research(
            root / "data/topics.json",
            root / "data/buffer.json",
            os.environ.get("NAVER_CLIENT_ID", ""),
            os.environ.get("NAVER_CLIENT_SECRET", ""),
        )
    except Exception as exc:
        print(f"Daily Blog Scout failed safely: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
