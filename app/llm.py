"""One place for every Claude call: model choice, cost tracking, daily budget, fake mode."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timezone
from typing import Any, Callable, Optional, Type

from pydantic import BaseModel, ValidationError, field_validator
from sqlalchemy import func, select

from app import config, settings_store
from app.db import SessionLocal
from app.models import LlmCall

log = logging.getLogger(__name__)

# $ per million tokens: (input, output, cache read). Cache writes bill at 1.25x input.
PRICES = {
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
WEB_SEARCH_USD = 0.01  # per search
# Models that accept server-side refusal fallbacks ("default" routing).
FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class Lenient(BaseModel):
    """For answers parsed from free text (web search turns): a null field falls back to its
    default, or "" for a required text field."""

    @field_validator("*", mode="before")
    @classmethod
    def _null_to_default(cls, value, info):
        field = cls.model_fields.get(info.field_name)
        if field is None:
            return value
        if field.annotation is bool and isinstance(value, str):
            # Models sometimes answer a yes/no field with words ("closes Saturday") or "".
            text = value.strip().lower()
            if text in ("", "false", "no", "n", "none", "0", "not urgent"):
                return False
            return True
        if value is not None:
            return value
        if not field.is_required():
            return field.get_default(call_default_factory=True)
        return "" if field.annotation is str else value


class BudgetExceeded(Exception):
    pass


class LlmError(Exception):
    pass


@dataclass
class LlmResult:
    text: str
    parsed: Any = None
    model: str = ""
    cost_usd: float = 0.0
    raw: Any = field(default=None, repr=False)


_client = None


def client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.Anthropic(
            api_key=config.ANTHROPIC_API_KEY or None, max_retries=3, timeout=300.0
        )
    return _client


def et_day_start_utc(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(config.TZ)
    start_local = datetime.combine(local.date(), time.min, tzinfo=config.TZ)
    return start_local.astimezone(timezone.utc).replace(tzinfo=None)


def spent_today() -> float:
    with SessionLocal() as s:
        total = s.execute(
            select(func.coalesce(func.sum(LlmCall.cost_usd), 0.0)).where(
                LlmCall.ts >= et_day_start_utc()
            )
        ).scalar()
        return float(total or 0.0)


def daily_budget() -> float:
    with SessionLocal() as s:
        return float(settings_store.get(s, "daily_budget_usd") or 0)


def cost_of(model: str, usage: Any, searches: int = 0) -> float:
    p_in, p_out, p_cache = PRICES.get(model, PRICES["claude-opus-5-5"])
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    c_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    c_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (
        inp * p_in + out * p_out + c_read * p_cache + c_write * p_in * 1.25
    ) / 1_000_000 + searches * WEB_SEARCH_USD


def _record(purpose: str, model: str, usage: Any, searches: int, cost: float, ok=True, error=""):
    if config.LLM_FAKE and config.DATABASE_URL.startswith("sqlite"):
        return  # SQLite allows one writer; fake calls cost nothing anyway
    try:
        with SessionLocal() as s:
            s.add(
                LlmCall(
                    purpose=purpose,
                    model=model,
                    input_tokens=getattr(usage, "input_tokens", 0) or 0,
                    output_tokens=getattr(usage, "output_tokens", 0) or 0,
                    cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
                    cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
                    web_searches=searches,
                    cost_usd=cost,
                    ok=ok,
                    error=error[:2000],
                )
            )
            s.commit()
    except Exception:  # never let bookkeeping break a run
        log.exception("failed to record llm call")


def extract_json(text: str) -> Any:
    """Pull the last JSON object/array out of free text (used with web search)."""
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, re.S)
    candidates = list(reversed(fenced)) + [text]
    for cand in candidates:
        cand = cand.strip()
        for opener, closer in (("{", "}"), ("[", "]")):
            start, end = cand.find(opener), cand.rfind(closer)
            if start != -1 and end > start:
                try:
                    return json.loads(cand[start : end + 1])
                except json.JSONDecodeError:
                    continue
    raise LlmError("no JSON found in model output")


# Structured-output errors that mean "ask for plain JSON instead", not "this request is wrong".
STRUCTURED_FALLBACK_ERRORS = ("too complex", "grammar compilation")
# Reply formats the API turned down once ("Schema is too complex"). Later calls with the same format go straight to
# plain JSON instead of making a request that fails first. Keyed by the format's name and shape, so changing the
# format tries structured outputs again.
PLAIN_JSON_SETTING = "plain_json_schemas"


def _schema_key(schema: Type[BaseModel]) -> str:
    shape = json.dumps(schema.model_json_schema(), sort_keys=True, default=str)
    return f"{schema.__name__}:{hashlib.sha256(shape.encode()).hexdigest()[:12]}"


def _plain_json_only(schema: Type[BaseModel]) -> bool:
    try:
        with SessionLocal() as s:
            return _schema_key(schema) in (settings_store.get(s, PLAIN_JSON_SETTING) or [])
    except Exception:
        return False


def _remember_plain_json(schema: Type[BaseModel]) -> None:
    key = _schema_key(schema)
    try:
        with SessionLocal() as s:
            keys = [k for k in (settings_store.get(s, PLAIN_JSON_SETTING) or []) if not k.startswith(f"{schema.__name__}:")]
            settings_store.set(s, PLAIN_JSON_SETTING, keys + [key])  # an older shape of the same format is dropped
            s.commit()
    except Exception:
        log.exception("couldn't remember that %s needs plain JSON", schema.__name__)


def generate(
    *,
    purpose: str,
    role: str,
    system: str,
    user: str,
    max_tokens: int = 4000,
    effort: Optional[str] = None,
    schema: Optional[Type[BaseModel]] = None,
    web_search: bool = False,
    max_searches: int = 3,
    web_fetch: bool = False,
    max_fetches: int = 2,
    allowed_domains: Optional[list[str]] = None,
    critical: bool = False,
    fake: Optional[Callable[[], Any]] = None,
    model: Optional[str] = None,
    attachments: Optional[list[dict]] = None,
) -> LlmResult:
    """Call Claude.

    role picks the model from Settings (leader, fast, search, ...).
    critical=True ignores the daily budget (urgent checks and the Chief of Staff's emails must go out).
    schema returns a validated pydantic object in .parsed.
    attachments are content blocks (a PDF document, images) that go before the user text.
    """
    with SessionLocal() as s:
        # An explicit model (e.g. a source set to Haiku) wins over the role's model from Settings.
        model = model if model in PRICES else settings_store.model_for(s, role)

    if config.LLM_FAKE:
        value = fake() if fake else "(fake model output)"
        _record(purpose, f"fake:{model}", None, 0, 0.0)
        if isinstance(value, BaseModel):
            return LlmResult(text=value.model_dump_json(), parsed=value, model="fake")
        return LlmResult(text=str(value), model="fake")

    if not critical:
        budget = daily_budget()
        if budget and spent_today() >= budget:
            raise BudgetExceeded(f"daily budget ${budget:.2f} reached")

    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": (list(attachments) + [{"type": "text", "text": user}]) if attachments else user}],
    }
    if effort:
        kwargs["output_config"] = {"effort": effort}
    if model in FALLBACK_MODELS:
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = "default"
    tools = []
    if web_search:
        tool_type = "web_search_20250305" if "haiku" in model else "web_search_20260209"
        tool = {"type": tool_type, "name": "web_search", "max_uses": max_searches}
        if allowed_domains:
            tool["allowed_domains"] = allowed_domains
        tools.append(tool)
    if web_fetch:
        # Fetches only URLs already in the conversation, from Anthropic's servers.
        tool_type = "web_fetch_20250910" if "haiku" in model else "web_fetch_20260209"
        tools.append({"type": tool_type, "name": "web_fetch", "max_uses": max_fetches})
    if tools:
        kwargs["tools"] = tools

    messages_api = client().beta.messages
    try:
        if schema is not None and not tools and not _plain_json_only(schema):
            try:
                resp = messages_api.parse(output_format=schema, **kwargs)
                total_cost = cost_of(model, resp.usage)
                _record(purpose, model, resp.usage, 0, total_cost)
            except Exception as e:
                # Structured outputs reject some nested schemas ("Schema is too complex") and sometimes give up
                # compiling one ("Grammar compilation timed out"). Ask for plain JSON instead; the prompts describe
                # the shape, and the parsing below (with a repair pass) handles it.
                if not any(m in str(e).lower() for m in STRUCTURED_FALLBACK_ERRORS):
                    raise
                log.warning("%s: structured outputs failed (%s); asking for plain JSON from now on", purpose, str(e)[:160])
                _remember_plain_json(schema)
                resp, total_cost = _create_with_pause_handling(messages_api, kwargs, purpose, model)
        else:
            resp, total_cost = _create_with_pause_handling(messages_api, kwargs, purpose, model)
    except Exception as e:
        _record(purpose, model, None, 0, 0.0, ok=False, error=repr(e))
        raise

    if resp.stop_reason == "refusal":
        raise LlmError(f"model declined ({purpose})")

    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    parsed = None
    if schema is not None:
        parsed = getattr(resp, "parsed_output", None)
        if parsed is None:
            try:
                parsed = schema.model_validate(extract_json(text))
            except (ValidationError, LlmError) as e:
                # Web-search answers aren't schema-constrained. Rather than lose a paid search,
                # have the fast model reshape the answer into the schema.
                log.warning("reshaping %s output after parse failure: %s", purpose, str(e)[:300])
                try:
                    parsed = generate(
                        purpose=f"{purpose}_repair", role="fast",
                        system="Convert the text into the required JSON structure. Keep every fact, name and URL "
                               "exactly as given; don't add anything.",
                        user=text[:60000], max_tokens=max_tokens, effort="low", schema=schema, critical=True,
                        fake=fake,
                    ).parsed
                except Exception as e2:
                    raise LlmError(f"could not parse {purpose} output: {e}") from e2
    return LlmResult(text=text, parsed=parsed, model=model, cost_usd=total_cost, raw=resp)


def _create_with_pause_handling(messages_api, kwargs, purpose, model):
    """Web search turns can pause; resend the partial turn to let it continue.

    Records every request's usage. Returns (final response, total cost).
    """
    messages = list(kwargs["messages"])
    total = 0.0
    resp = None
    for _ in range(4):
        resp = messages_api.create(**{**kwargs, "messages": messages})
        stu = getattr(resp.usage, "server_tool_use", None)
        searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
        cost = cost_of(model, resp.usage, searches)
        _record(purpose, model, resp.usage, searches, cost)
        total += cost
        if resp.stop_reason != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": resp.content}]
    return resp, total
