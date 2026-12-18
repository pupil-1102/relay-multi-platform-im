"""Message -> task smart extraction (feature C).

Given a message, suggest a task title and a due hint. Two paths:

* **LLM (DeepSeek)** — used only when explicitly enabled *and* a key is
  configured. The message text leaves the machine on this path, which is why
  the switch defaults to off.
* **regex** — the local fallback. It runs on every degraded path, and it is the
  only path when the switch is off.

The hard rule is that **nothing in here may raise into the endpoint**: a model
timeout, a bad key, a 400 from the provider, malformed JSON or a missing field
all degrade to the regex result with a ``degraded_reason`` explaining why. The
endpoint therefore never answers 5xx for an extraction failure.

Note on DeepSeek's JSON mode (verified by hand, not folklore): requesting
``response_format={"type": "json_object"}`` when no message contains the literal
word "json" returns HTTP 400
``"Prompt must contain the word 'json' in some form to use 'response_format' of
type 'json_object'."`` The system prompt below therefore says "只输出一个 json
对象", and ``test_task_extract.py`` asserts the word is still there so a future
prompt edit cannot silently break every live call.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import date, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Content of the prompt is contractual: the word "json" must stay in it.
SYSTEM_PROMPT = (
    "你是消息分类助手。只输出一个 json 对象，键固定为 "
    "title, due_hint, due_date, confidence, is_task，不要输出其它文字。"
    "title 为待办标题（字符串或 null），due_hint 为原文中的时间说法（字符串或 null），"
    "due_date 为把 due_hint 换算成的绝对日期，格式 YYYY-MM-DD（无时间则为 null），"
    "confidence 为 0 到 1 的数字，is_task 为布尔值。"
    "今天是 {today}（{weekday}）。相对时间必须基于今天换算："
    "今天→{today}，明天→+1 天，后天→+2 天，大后天→+3 天；"
    "「本周X」指今天所在周的星期X（若已过则仍按本周，用最近的该日）；"
    "「下周X」指下一周的星期X；「N月M日」按今年，若已过则视为明年。"
    "换算不出确定日期时 due_date 必须为 null，绝不要猜。"
    "闲聊、通知、纯情绪表达不是任务：is_task=false 且 title=null，不得编造。"
)

# Degradation reasons. Kept as constants so tests and the UI share one vocabulary.
REASON_DISABLED = "llm_disabled"
REASON_NOT_CONFIGURED = "llm_not_configured"
REASON_TIMEOUT = "llm_timeout"
REASON_HTTP_4XX = "llm_http_4xx"
REASON_HTTP_5XX = "llm_http_5xx"
REASON_NETWORK = "llm_network_error"
REASON_BAD_RESPONSE = "llm_bad_response"
REASON_ERROR = "llm_error"

# --- regex rules -----------------------------------------------------------

# Whole-message non-tasks: acknowledgements and pure filler.
#
# The first version anchored a single alternative with ^...$, so the very common
# stacked acknowledgement "好的收到" matched nothing and fell through to become a
# task ("好的收到" as its own title). Acknowledgements arrive stacked, so this
# allows one or more ack tokens with only punctuation/whitespace between them.
_ACK_TOKEN = r"(好的|好滴|好嘞|收到|已收到|ok|okay|嗯+|行|好|谢谢|多谢|感谢|赞|👍|明白|了解)"
_ACK_RE = re.compile(
    rf"^(?:{_ACK_TOKEN})(?:[\s,，、。.!！~～]*(?:{_ACK_TOKEN}))*[\s,，、。.!！~～]*$",
    re.IGNORECASE,
)

# Laughter / filler with no request in it. "哈哈哈今天天气不错" used to become a
# task because the due-pattern matched 今天 and nothing rejected it, even though
# the message contains no request at all.
#
# Two shapes are treated as chatter:
#   * a message that OPENS with laughter and never contains a request verb —
#     "哈哈哈今天天气不错", "嗯嗯好的" — nobody asks for work this way;
#   * a message that is nothing but a filler phrase.
_LAUGH_OPEN_RE = re.compile(r"^(?:哈{2,}|嘿{2,}|嘻{2,}|呵{2,}|嘎+|233+)")
_CHATTER_ONLY_RE = re.compile(
    r"^(?:天气|测试|随便|哈哈|呵呵)[\s，。.!！~～]*$"
)

# Adverbial tail that belongs to a due phrase, e.g. "下周三[之前]"。之前/之后 on
# their own are not part of the action, so they must not survive into the title.
_DUE_TAIL_RE = re.compile(r"(?:之前|以前|以后|之后|前|后)")

# Due-hint patterns, tried in order; the first match wins and is kept verbatim
# (no date maths — the contract keeps ``due_at`` null in this version).
_DUE_PATTERNS = [
    re.compile(r"(今天|明天|后天|大后天)"),
    re.compile(r"(本|下|这)?周[一二三四五六日天]"),
    re.compile(r"(\d{1,2})月(\d{1,2})[日号]"),
    re.compile(r"周[一二三四五六日天]"),
    re.compile(r"(\d{1,2})[点:：](\d{2})?分?前"),
    re.compile(r"(\d+)\s*(天|小时|分钟)内"),
    re.compile(r"(下个?月|月底|月初|年底)"),
]

# Verbs that make a request sound actionable; presence raises confidence.
_ACTION_RE = re.compile(
    r"(发|给|提交|确认|回复|审批|完成|整理|更新|写|做|准备|联系|处理|安排|定|约|检查|"
    r"review|fix|改|看下|看一?下|同步|跟进|推进|反馈|发送|补充|核|对一下)",
    re.IGNORECASE,
)

_GREETING_RE = re.compile(r"^(麻烦|请|帮忙|劳驾|烦请|辛苦|拜托)[你您]?")
_MENTION_RE = re.compile(r"@[^\s@:：]+")
# Leading speaker prefix such as "张伟：" — it is the sender, not the task.
_SPEAKER_RE = re.compile(r"^[^\s:：]{1,20}[:：]\s*")
_PUNCT_EDGE = " \t\r\n，。；;：:、,.;!！?？~～\"'“”‘’()（）[]【】<>《》-—_*#"

# Politeness words at the very end carry no meaning for the task title.
# "把文档发我，谢谢" is the same request as "把文档发我".
_TRAILING_PLEASANTRY_RE = re.compile(
    r"[，,、\s]*(谢谢|多谢|感谢|辛苦了?|拜托了?|麻烦了?|thx|thanks)[\s。.!！?？~～]*$",
    re.IGNORECASE,
)

_TITLE_MAX = 40

# Weekday name -> weekday index (Monday=0), matching datetime.weekday().
_WEEKDAY_INDEX = {
    "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
}


def _weekday_name(value: date) -> str:
    return ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][value.weekday()]


def render_system_prompt(today: date | None = None) -> str:
    """Fill the prompt's {today}/{weekday} placeholders.

    The model cannot do reliable date arithmetic without an anchor, so the
    current date is injected on every call instead of being hard-coded.
    """
    anchor = today or date.today()
    return SYSTEM_PROMPT.replace("{today}", anchor.isoformat()).replace(
        "{weekday}", _weekday_name(anchor)
    )


def resolve_due_date(hint: str | None, *, today: date | None = None) -> date | None:
    """Convert a Chinese relative date phrase into an absolute date.

    This is the deterministic fallback for the regex path and for LLM answers
    that return a ``due_hint`` but no ``due_date``. It only resolves phrases it
    is certain about; anything ambiguous returns ``None`` rather than guessing.
    """
    if not hint:
        return None
    text = hint.strip()
    if not text:
        return None
    anchor = today or date.today()

    # Explicit absolute date: "12月20日" / "12月20号".
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        try:
            candidate = date(anchor.year, month, day)
        except ValueError:
            return None
        # A date already past this year almost certainly means next year.
        if candidate < anchor:
            try:
                candidate = date(anchor.year + 1, month, day)
            except ValueError:
                return None
        return candidate

    # Relative day offsets.
    for word, delta in (("大后天", 3), ("后天", 2), ("明天", 1), ("今天", 0)):
        if word in text:
            return anchor + timedelta(days=delta)

    # "下周三" / "本周五" / "这周日" / bare "周三".
    m = re.search(r"(下个?|本|这|上)?\s*周?周?([一二三四五六日天])", text)
    if m:
        prefix, day_char = m.group(1) or "", m.group(2)
        target_wd = _WEEKDAY_INDEX.get(day_char)
        if target_wd is None:
            return None
        if prefix == "下":
            # Monday of next week, then step to the wanted weekday.
            days_until_next_monday = 7 - anchor.weekday()
            return anchor + timedelta(days=days_until_next_monday + target_wd)
        if prefix in {"本", "这"}:
            return anchor + timedelta(days=target_wd - anchor.weekday())
        if prefix == "上":
            return None  # a past due date is not a useful suggestion
        # Bare weekday: the next occurrence, today included.
        delta = (target_wd - anchor.weekday()) % 7
        return anchor + timedelta(days=delta)

    # "N天内" / "N小时内" / "N分钟后" -> today (coarse) or None.
    if re.search(r"\d+\s*天\s*内", text):
        return anchor

    # Month granularity is too coarse to be a due date.
    return None



def _is_only_symbols(text: str) -> bool:
    """True when the text has no letters/digits — punctuation, emoji, spaces."""
    return all(
        unicodedata.category(char)[0] in {"P", "S", "Z", "C"} for char in text
    )


def _find_due_hint(text: str) -> str | None:
    best: tuple[int, str] | None = None
    for pattern in _DUE_PATTERNS:
        match = pattern.search(text)
        if match is None:
            continue
        if best is None or match.start() < best[0]:
            best = (match.start(), match.group(0))
    return best[1] if best else None


def regex_extract(text: str) -> dict[str, Any]:
    """Local extraction. Pure and total: it always returns a well-formed dict.

    Returns ``{"title", "due_hint", "due_at", "confidence", "is_task"}``;
    ``source`` / ``degraded_reason`` are added by the caller so this function
    stays reusable for both "switch off" and "LLM failed" paths.
    """
    raw = (text or "").strip()

    def _not_a_task(confidence: float = 0.5) -> dict[str, Any]:
        return {
            "title": None,
            "due_hint": None,
            "due_at": None,
            "confidence": confidence,
            "is_task": False,
        }

    # 1. Non-task filter: too short, nothing but symbols, or a bare acknowledgement.
    if len(raw) < 4:
        return _not_a_task()
    if _is_only_symbols(raw):
        return _not_a_task()
    if _ACK_RE.match(raw):
        return _not_a_task()
    # Chatter with no request verb: keep it out of the task list. Without this,
    # a due-pattern alone (今天/明天) was enough to turn pure small talk into a
    # "task", which is the worst failure mode for user trust. Laughter at the
    # start of a message is decisive evidence that nothing is being asked for.
    if not _ACTION_RE.search(raw):
        if _LAUGH_OPEN_RE.match(raw) or _CHATTER_ONLY_RE.match(raw):
            return _not_a_task()
        # A due-hint on its own is not a task: "明天" alone asks for nothing.
        if _find_due_hint(raw) and len(_find_due_hint(raw) or "") >= len(raw) - 2:
            return _not_a_task()

    # 2. Due hint.
    due_hint = _find_due_hint(raw)

    # 3. Title: strip the pieces that are never part of the action.
    title = raw
    if due_hint:
        # ``replace(due_hint, " ")`` alone leaves the trailing clause glued on:
        # "周报下周三之前给我一下" became "周报 之前给我一下", which reads like a
        # different request. Drop the due phrase together with the adverbial
        # tail that belongs to it ("之前/以后/前/后" plus punctuation).
        title = title.replace(due_hint, " ", 1)
        title = _DUE_TAIL_RE.sub(" ", title)
    title = _SPEAKER_RE.sub("", title)
    # Order matters: replacing a mention with a space leaves the greeting no
    # longer at ^, so _GREETING_RE (anchored) would miss "请" in
    # "@张伟 请把文档发我". Collapse whitespace before stripping the greeting.
    title = _MENTION_RE.sub(" ", title)
    title = re.sub(r"\s+", " ", title).strip()
    title = _GREETING_RE.sub("", title)

    # Drop the politeness tail ("，谢谢") and the gap left by a removed mention or
    # due phrase, so the title does not carry stray spaces or filler words.
    title = _TRAILING_PLEASANTRY_RE.sub("", title)
    title = re.sub(r"\s+", " ", title).strip(_PUNCT_EDGE)
    if len(title) < 2:
        return _not_a_task()
    if len(title) > _TITLE_MAX:
        title = title[:_TITLE_MAX] + "…"

    # 4. Action verb boosts confidence; without one the guess is weaker.
    confidence = 0.6 if _ACTION_RE.search(raw) else 0.4

    # 5. Convert the phrase we found into an absolute date. This used to be left
    #    as None on purpose; the UI then showed a deadline phrase but no date,
    #    which is what "cannot convert the date" looked like to the operator.
    resolved = resolve_due_date(due_hint)

    return {
        "title": title,
        "due_hint": due_hint,
        "due_at": resolved.isoformat() if resolved else None,
        "confidence": confidence,
        "is_task": True,
    }


def _clamp_confidence(value: Any) -> float:
    """Coerce anything the model returns into a 0..1 float."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.5
    if number != number:  # NaN
        return 0.5
    return round(min(1.0, max(0.0, number)), 2)


def _parse_iso_date(value: Any) -> str | None:
    """Accept only a strict YYYY-MM-DD from the model; anything else is None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError:
        return None
    return parsed.isoformat()


def _parse_llm_payload(content: str) -> dict[str, Any]:
    """Validate the model's JSON. Raises ``ValueError`` for anything unusable."""
    data = json.loads(content)
    if not isinstance(data, dict):
        raise ValueError("model returned a non-object")
    if "is_task" not in data or "title" not in data:
        raise ValueError("model response missing required keys")

    is_task = data.get("is_task")
    if not isinstance(is_task, bool):
        raise ValueError("is_task is not a boolean")

    title = data.get("title")
    if title is not None and not isinstance(title, str):
        raise ValueError("title is not a string")

    due_hint = data.get("due_hint")
    if due_hint is not None and not isinstance(due_hint, str):
        due_hint = None

    title = (title or "").strip() or None
    due_hint = (due_hint or "").strip() or None

    # The model is asked for an absolute date, but it is not trusted blindly:
    # a bad shape is dropped, and when the model omits it we resolve the phrase
    # locally so the UI still gets a usable date.
    due_at = _parse_iso_date(data.get("due_date"))
    if due_at is None and due_hint:
        resolved = resolve_due_date(due_hint)
        due_at = resolved.isoformat() if resolved else None

    if not is_task:
        # A non-task must never carry a suggested title or a date.
        title = None
        due_hint = None
        due_at = None
    elif title is None:
        # "is_task=true" with no title is not usable as a suggestion.
        return {
            "title": None,
            "due_hint": None,
            "due_at": None,
            "confidence": _clamp_confidence(data.get("confidence")),
            "is_task": False,
        }

    return {
        "title": title,
        "due_hint": due_hint,
        "due_at": due_at,
        "confidence": _clamp_confidence(data.get("confidence")),
        "is_task": bool(is_task),
    }


async def llm_extract(
    text: str,
    *,
    api_key: str,
    base_url: str,
    model: str,
    timeout: float,
    max_chars: int,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Call the model. Raises on every failure — ``extract`` maps it to regex."""
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": render_system_prompt()},
            {"role": "user", "content": (text or "")[:max_chars]},
        ],
    }
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        response = await http.post(url, headers=headers, json=body)
    finally:
        if owns_client:
            await http.aclose()

    if response.status_code >= 500:
        raise _HttpError(response.status_code, REASON_HTTP_5XX)
    if response.status_code >= 400:
        raise _HttpError(response.status_code, REASON_HTTP_4XX)

    try:
        envelope = response.json()
        content = envelope["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ValueError("unexpected response envelope") from exc
    return _parse_llm_payload(content)


class _HttpError(Exception):
    def __init__(self, status_code: int, reason: str) -> None:
        super().__init__(f"LLM HTTP {status_code}")
        self.status_code = status_code
        self.reason = reason


def _degraded(reason: str, text: str) -> dict[str, Any]:
    """Regex result tagged with the reason the model was not used."""
    result = regex_extract(text)
    result.update({"source": "regex", "degraded_reason": reason})
    return result


async def extract(
    text: str,
    *,
    settings: Any,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Entry point used by the endpoint. Never raises.

    Order of the guards matters: the switch is checked before the key so that a
    deployment with the feature off reports ``llm_disabled`` (the truthful
    reason) rather than ``llm_not_configured``.
    """
    if not bool(getattr(settings, "task_extract_llm_enabled", False)):
        return _degraded(REASON_DISABLED, text)

    api_key = (getattr(settings, "deepseek_api_key", "") or "").strip()
    if not api_key:
        return _degraded(REASON_NOT_CONFIGURED, text)

    timeout = float(getattr(settings, "task_extract_timeout_seconds", 5) or 5)
    try:
        result = await llm_extract(
            text,
            api_key=api_key,
            base_url=getattr(settings, "deepseek_base_url", "https://api.deepseek.com"),
            model=getattr(settings, "deepseek_model", "deepseek-chat"),
            timeout=timeout,
            max_chars=int(getattr(settings, "task_extract_max_chars", 2000) or 2000),
            client=client,
        )
    except _HttpError as exc:
        # Never log the message body; only the class of failure.
        logger.warning("task extract degraded: %s (HTTP %s)", exc.reason, exc.status_code)
        return _degraded(exc.reason, text)
    except (httpx.TimeoutException, TimeoutError):
        logger.warning("task extract degraded: %s", REASON_TIMEOUT)
        return _degraded(REASON_TIMEOUT, text)
    except (httpx.HTTPError, OSError) as exc:
        logger.warning("task extract degraded: %s (%s)", REASON_NETWORK, type(exc).__name__)
        return _degraded(REASON_NETWORK, text)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        logger.warning("task extract degraded: %s (%s)", REASON_BAD_RESPONSE, type(exc).__name__)
        return _degraded(REASON_BAD_RESPONSE, text)
    except Exception as exc:  # noqa: BLE001 - the endpoint must never 5xx
        logger.warning("task extract degraded: %s (%s)", REASON_ERROR, type(exc).__name__)
        return _degraded(REASON_ERROR, text)

    result.update({"source": "llm", "degraded_reason": None})
    return result


__all__ = [
    "SYSTEM_PROMPT",
    "extract",
    "llm_extract",
    "regex_extract",
]
