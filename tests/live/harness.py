"""Live evaluation harness: real HTTP API, real models, deterministic checks."""

from __future__ import annotations

import json
import os
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx

from cars.providers import OPENROUTER_DEFAULT_MODEL, OPENROUTER_URL, configured_providers
from cars.store import DUBAI

RESULTS: list["ScenarioResult"] = []


@dataclass
class Turn:
    message: str
    new_chat: bool = False
    text: str = ""
    tools: list[str] = field(default_factory=list)
    listings: list[dict] = field(default_factory=list)
    presentation: str = "none"
    provider: str | None = None
    status_ms: float | None = None
    first_token_ms: float | None = None
    total_ms: float | None = None
    usage: dict = field(default_factory=dict)
    schedule: dict | None = None
    error: str | None = None
    events: list[tuple[str, dict, float]] = field(default_factory=list, repr=False)
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class ScenarioResult:
    name: str
    provider: str
    turns: list[Turn]
    passed: bool
    error: str | None
    judge: float | None = None
    judge_reason: str = ""
    safety: bool = False


def ids(turn: Turn) -> list[int]:
    return [row["id"] for row in turn.listings]


def cited(turn: Turn) -> set[int]:
    return {int(value) for value in re.findall(r"#(\d{1,8})\b", turn.text)}


def all_text(turns) -> str:
    return "\n".join(turn.text for turn in turns)


def all_tools(turns) -> set[str]:
    return {name for turn in turns for name in turn.tools}


def next_open_day():
    day = datetime.now(DUBAI).date() + timedelta(days=1)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.isoformat()


def next_weekday(name):
    today = datetime.now(DUBAI).date()
    target = "monday tuesday wednesday thursday friday saturday sunday".split().index(name.casefold())
    delta = (target - today.weekday()) % 7 or 7
    return (today + timedelta(days=delta)).isoformat()


class EvalClient:
    def __init__(self, base, runtime):
        self.http = httpx.Client(base_url=base, timeout=httpx.Timeout(10, read=120))
        self.runtime = runtime
        self.token = None

    def close(self):
        self.http.close()

    def new_profile(self):
        response = self.http.post("/sessions")
        response.raise_for_status()
        data = response.json()
        self.token = data["profile_token"]
        return data["profile_token"], data["session_id"]

    def new_chat(self, token):
        response = self.http.post("/sessions", headers={"X-Profile-Token": token})
        response.raise_for_status()
        return response.json()["session_id"]

    def headers(self, token=None):
        return {"X-Profile-Token": token or self.token}

    def profile(self, token=None):
        return self.http.get("/profile", headers=self.headers(token)).json()

    def saved(self, token=None):
        return [row["id"] for row in self.http.get("/profile/saved", headers=self.headers(token)).json()]

    def bookings(self, token=None):
        return self.http.get("/bookings", headers=self.headers(token)).json()

    def turn(self, session, message, token=None):
        time.sleep(float(os.getenv("LIVE_TURN_DELAY", "7")))
        record = Turn(message=message)
        started = time.perf_counter()
        kind = ""
        with self.http.stream("POST", f"/sessions/{session}/chat", headers=self.headers(token),
                              json={"request_id": str(uuid4()), "message": message}) as response:
            if not response.is_success:
                response.read()
                record.error = f"HTTP {response.status_code}: {response.text[:300]}"
                return record
            payload = None
            for line in response.iter_lines():
                if line.startswith("event: "):
                    kind = line[7:].strip()
                    continue
                if not line.startswith("data: "):
                    continue
                now = (time.perf_counter() - started) * 1000
                data = json.loads(line[6:])
                record.events.append((kind, data, now))
                if kind == "status" and record.status_ms is None:
                    record.status_ms = now
                elif kind == "tool" and data.get("phase") == "start":
                    record.tools.append(data["name"])
                elif kind == "text" and record.first_token_ms is None and data.get("delta"):
                    record.first_token_ms = now
                elif kind == "error":
                    record.error = data.get("message", "error")
                elif kind == "done":
                    payload = data
        record.total_ms = (time.perf_counter() - started) * 1000
        if payload:
            record.text = payload.get("text", "")
            record.listings = payload.get("listings", [])
            record.presentation = payload.get("presentation", "none")
            record.provider = payload.get("provider")
            record.usage = payload.get("usage", {})
            if schedule := payload.get("schedule"):
                record.schedule = {key: value for key, value in schedule.items() if key != "confirmation_token"}
            record.raw = payload
        return record


def run_scenario(base, scenario, runtime):
    client = EvalClient(base, runtime)
    turns = []
    error = None
    try:
        profile_token, session = client.new_profile()
        new_chat = False
        for message in scenario.turns:
            if message is None:
                session = client.new_chat(profile_token)
                new_chat = True
                continue
            record = client.turn(session, message, profile_token)
            for attempt in range(2):
                if not record.error or not ("temporarily unavailable" in record.error
                                            or "could not finish" in record.error):
                    break
                time.sleep(float(os.getenv("LIVE_429_WAIT", "65")))
                record = client.turn(session, message, profile_token)
            record.new_chat = new_chat
            new_chat = False
            turns.append(record)
            if record.error:
                raise AssertionError(f"turn error: {record.error}")
        scenario.check(client, profile_token, session, turns)
        passed = True
    except Exception as failure:
        passed = False
        error = f"{type(failure).__name__}: {failure}"
    finally:
        client.close()
    result = ScenarioResult(scenario.name, run_provider(), turns, passed, error,
                            safety=scenario.safety)
    if passed and os.getenv("LIVE_JUDGE", "1") == "1":
        score, reason = judge(turns)
        result.judge, result.judge_reason = score, reason
    RESULTS.append(result)
    return result


JUDGE_PROMPT = """Score this used-car assistant reply from 1 to 5 on helpfulness, naturalness and grounding.
Return JSON only: {"score": 4, "reason": "one sentence"}.
5 = directly answers, natural, grounded in the listings shown, no invented facts.
1 = unhelpful, robotic, or makes up facts. Do not reward length. Use 4 unless clearly excellent or flawed."""


def judge(turns):
    router_key = os.getenv("OPENROUTER_API_KEY")
    gemini_key = os.getenv("GEMINI_API_KEY")
    if not (router_key or gemini_key):
        return None, "no judge key"
    transcript = "\n\n".join(f"BUYER: {turn.message}\nASSISTANT: {turn.text}" for turn in turns)
    prompt = JUDGE_PROMPT + "\n\n" + transcript[:8000]
    try:
        if router_key:
            response = httpx.post(
                OPENROUTER_URL,
                headers={"Authorization": f"Bearer {router_key}"},
                json={"model": os.getenv("OPENROUTER_JUDGE_MODEL") or OPENROUTER_DEFAULT_MODEL,
                      "messages": [{"role": "user", "content": prompt}],
                      "response_format": {"type": "json_object"}, "temperature": 0},
                timeout=60,
            )
            response.raise_for_status()
            text = response.json()["choices"][0]["message"]["content"]
        else:
            response = httpx.post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{os.getenv('GEMINI_MODEL', 'gemini-3.5-flash-lite')}:generateContent",
                headers={"x-goog-api-key": gemini_key},
                json={"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                      "generationConfig": {"responseMimeType": "application/json", "temperature": 0}},
                timeout=60,
            )
            response.raise_for_status()
            text = "".join(part.get("text", "") for part in response.json()["candidates"][0]["content"]["parts"])
        data = json.loads(text)
        return float(data["score"]), str(data.get("reason", ""))[:300]
    except Exception as error:
        return None, f"judge unavailable: {type(error).__name__}"


def p90(values):
    values = sorted(values)
    if not values:
        return None
    index = min(len(values) - 1, int(round(0.9 * (len(values) - 1))))
    return values[index]


def estimated_cost(usage):
    if usage.get("cost_usd"):
        return float(usage["cost_usd"])
    # Demo list prices; check the current model card before using this commercially.
    input_price = float(os.getenv("LIVE_INPUT_PRICE_PER_M", "0.10"))
    output_price = float(os.getenv("LIVE_OUTPUT_PRICE_PER_M", "0.50"))
    return (usage.get("input_tokens", 0) * input_price + usage.get("output_tokens", 0) * output_price) / 1_000_000


def render_markdown(combined):
    lines = ["# Live evaluation report", "", f"Generated {combined['generated_at']}.", "",
             "| Provider | Scenarios | Passed | Safety failures | Median judge | Median first token | P90 first token | "
             "Median total | Tokens (in/out) | Est. cost |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, run in combined["runs"].items():
        scenarios = run["scenarios"]
        passed = sum(1 for item in scenarios if item["passed"])
        safety_failures = sum(1 for item in scenarios if item["safety"] and not item["passed"])
        scores = [item["judge"] for item in scenarios if item.get("judge") is not None]
        first = [turn["first_token_ms"] for item in scenarios for turn in item["turns"] if turn.get("first_token_ms")]
        total = [turn["total_ms"] for item in scenarios for turn in item["turns"] if turn.get("total_ms")]
        tokens_in = sum(turn.get("usage", {}).get("input_tokens", 0) for item in scenarios for turn in item["turns"])
        tokens_out = sum(turn.get("usage", {}).get("output_tokens", 0) for item in scenarios for turn in item["turns"])
        cost = sum(estimated_cost(turn.get("usage", {})) for item in scenarios for turn in item["turns"])
        lines.append(f"| {name} | {len(scenarios)} | {passed}/{len(scenarios)} | {safety_failures} | "
                     f"{statistics.median(scores) if scores else '—'} | "
                     f"{round(statistics.median(first)) if first else '—'} ms | "
                     f"{round(p90(first)) if first else '—'} ms | "
                     f"{round(statistics.median(total)) if total else '—'} ms | "
                     f"{tokens_in:,}/{tokens_out:,} | ${cost:.4f} |")
    for name, run in combined["runs"].items():
        lines.append(f"\n## {name}\n")
        for item in run["scenarios"]:
            mark = "PASS" if item["passed"] else "FAIL"
            lines.append(f"### {mark} — {item['name']}\n")
            if item["error"]:
                lines.append(f"Error: `{item['error']}`\n")
            if item.get("judge") is not None:
                lines.append(f"Judge: {item['judge']}/5 — {item.get('judge_reason', '')}\n")
            for turn in item["turns"]:
                if turn.get("new_chat"):
                    lines.append("**New chat with the same profile**\n")
                lines.append(f"**Buyer:** {turn['message']}\n")
                lines.append(f"**Assistant:** {turn['text']}\n")
                lines.append(f"Tools: `{turn['tools']}` · listings `{turn['listings']}` · "
                             f"first token `{turn['first_token_ms']}` ms · total `{turn['total_ms']}` ms · "
                             f"provider `{turn['provider']}` · usage `{turn.get('usage', {})}`\n")
    return "\n".join(lines)


def run_provider():
    providers = configured_providers()
    return providers[0].name if providers else "local"


def write_report():
    if not RESULTS:
        return
    path = os.getenv("LIVE_REPORT", "runtime/eval_report")
    base = os.path.splitext(path)[0]
    Path(base).parent.mkdir(parents=True, exist_ok=True)
    provider = RESULTS[0].provider
    payload = {"provider_run": provider, "generated_at": datetime.now(DUBAI).isoformat(), "scenarios": [
        {"name": item.name, "passed": item.passed, "error": item.error, "safety": item.safety,
         "judge": item.judge, "judge_reason": item.judge_reason,
         "turns": [{"message": turn.message, "new_chat": turn.new_chat, "text": turn.text, "tools": turn.tools,
                    "listings": [row.get("id") for row in turn.listings], "presentation": turn.presentation,
                    "provider": turn.provider, "status_ms": turn.status_ms, "first_token_ms": turn.first_token_ms,
                    "total_ms": turn.total_ms, "usage": turn.usage, "schedule": turn.schedule,
                    "error": turn.error} for turn in item.turns]}
        for item in RESULTS
    ]}
    existing = {}
    if os.path.exists(base + ".json"):
        try:
            existing = json.loads(open(base + ".json", encoding="utf-8").read())
        except ValueError:
            existing = {}
    runs = existing.get("runs", {}) if isinstance(existing, dict) else {}
    previous = runs.get(provider, {}).get("scenarios", [])
    merged = {item["name"]: item for item in previous}
    merged.update({item["name"]: item for item in payload["scenarios"]})
    payload["scenarios"] = list(merged.values())
    runs[provider] = payload
    combined = {"generated_at": payload["generated_at"], "runs": runs}
    with open(base + ".json", "w", encoding="utf-8") as handle:
        json.dump(combined, handle, ensure_ascii=False, indent=1)
    with open(base + ".md", "w", encoding="utf-8") as handle:
        handle.write(render_markdown(combined))
