"""A small, capped load check — not a full load-testing suite.

Replays a handful of GET/POST requests the agent already observed during
a normal run, at a bounded concurrency, and reports latency and error
rate. Defaults are intentionally conservative: this is meant to catch
"falls over under 20 users" problems on a small team's own staging site,
not to be a Locust/k6 replacement, and never to be pointed at a site the
caller doesn't control.
"""
from __future__ import annotations

import asyncio
import statistics
import time
from dataclasses import dataclass, field

import httpx

HARD_CONCURRENCY_CAP = 50     # refuses to go higher even if asked
HARD_DURATION_CAP_S = 60


@dataclass
class RequestSpec:
    method: str = "GET"
    url: str = ""
    json_body: dict | None = None
    headers: dict | None = None


@dataclass
class LoadTestResult:
    url: str
    concurrency: int
    duration_s: int
    total_requests: int = 0
    failed_requests: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    status_counts: dict[int, int] = field(default_factory=dict)
    per_endpoint: dict[str, int] = field(default_factory=dict)
    note: str = ("Capped, best-effort load check against your own site. Not a substitute "
                "for a dedicated load-testing tool (k6, Locust, Gatling) for real capacity planning.")

    @property
    def error_rate(self) -> float:
        return self.failed_requests / self.total_requests if self.total_requests else 0.0

    def percentile(self, p: float) -> float:
        if not self.latencies_ms:
            return 0.0
        s = sorted(self.latencies_ms)
        return s[min(int(len(s) * p), len(s) - 1)]

    def summary(self) -> dict:
        return {
            "url": self.url, "concurrency": self.concurrency, "duration_s": self.duration_s,
            "total_requests": self.total_requests, "failed_requests": self.failed_requests,
            "error_rate": round(self.error_rate, 4),
            "p50_ms": round(self.percentile(0.5), 1), "p95_ms": round(self.percentile(0.95), 1),
            "p99_ms": round(self.percentile(0.99), 1),
            "avg_ms": round(statistics.fmean(self.latencies_ms), 1) if self.latencies_ms else 0.0,
            "status_counts": self.status_counts, "per_endpoint": self.per_endpoint, "note": self.note,
        }


async def run_load_check(spec: RequestSpec, concurrency: int, duration_s: int) -> LoadTestResult:
    """Single-endpoint load check (kept for backwards compatibility)."""
    result = await run_multi_load_check([spec], concurrency, duration_s)
    result.url = spec.url
    return result


async def run_multi_load_check(specs: list[RequestSpec], concurrency: int, duration_s: int) -> LoadTestResult:
    """Spreads the capped concurrency across several real endpoints (e.g. the
    login, add-to-cart and checkout calls a UAT run actually saw), round-
    robining one spec per request rather than hammering a single URL — a
    closer approximation of real traffic than one endpoint alone."""
    if not specs:
        raise ValueError("No endpoints given to load-test.")
    concurrency = max(1, min(concurrency, HARD_CONCURRENCY_CAP))
    duration_s = max(1, min(duration_s, HARD_DURATION_CAP_S))
    result = LoadTestResult(url=f"{len(specs)} endpoint(s)", concurrency=concurrency, duration_s=duration_s)
    result.per_endpoint = {f"{s.method} {s.url}": 0 for s in specs}
    stop_at = time.monotonic() + duration_s
    lock = asyncio.Lock()

    async def worker(client: httpx.AsyncClient, worker_idx: int):
        i = worker_idx
        while time.monotonic() < stop_at:
            spec = specs[i % len(specs)]
            i += 1
            t0 = time.monotonic()
            key = f"{spec.method} {spec.url}"
            try:
                r = await client.request(spec.method, spec.url, json=spec.json_body,
                                         headers=spec.headers, timeout=10.0)
                ms = (time.monotonic() - t0) * 1000
                async with lock:
                    result.total_requests += 1
                    result.latencies_ms.append(ms)
                    result.status_counts[r.status_code] = result.status_counts.get(r.status_code, 0) + 1
                    result.per_endpoint[key] = result.per_endpoint.get(key, 0) + 1
                    if r.status_code >= 500:
                        result.failed_requests += 1
            except Exception:
                async with lock:
                    result.total_requests += 1
                    result.failed_requests += 1
                    result.per_endpoint[key] = result.per_endpoint.get(key, 0) + 1

    async with httpx.AsyncClient(follow_redirects=True) as client:
        await asyncio.gather(*(worker(client, w) for w in range(concurrency)))
    return result
