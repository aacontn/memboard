"""Official LongMemEval QA judge prompts and Anthropic Messages API helper."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from ..competitors import pricing

API_URL = "https://api.anthropic.com/v1/messages"
RETRY_CODES = (408, 409, 429, 500, 502, 503, 504, 529)

_COMMON = (
    "I will give you a question, a correct answer, and a response from a model. Please answer yes if the "
    "response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct "
    "answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If "
    "the response only contains a subset of the information required by the answer, answer no. "
)
_TAIL = "\n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
TEMPLATES = {
    "single-session-user": _COMMON + _TAIL,
    "single-session-assistant": _COMMON + _TAIL,
    "multi-session": _COMMON + _TAIL,
    "temporal-reasoning": _COMMON + (
        "In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number "
        "of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer "
        "is 18), the model's response is still correct. "
    ) + _TAIL,
    "knowledge-update": (
        "I will give you a question, a correct answer, and a response from a model. Please answer yes if the "
        "response contains the correct answer. Otherwise, answer no. If the response contains some previous "
        "information along with an updated answer, the response should be considered as correct as long as the "
        "updated answer is the required answer."
    ) + _TAIL,
    "single-session-preference": (
        "I will give you a question, a rubric for desired personalized response, and a response from a model. "
        "Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does not "
        "need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes "
        "the user's personal information correctly.\n\nQuestion: {}\n\nRubric: {}\n\nModel Response: {}\n\nIs the "
        "model response correct? Answer yes or no only."
    ),
}
ABSTENTION = (
    "I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if the "
    "model correctly identifies the question as unanswerable. The model could say that the information is "
    "incomplete, or some other information is given but the asked information is not.\n\nQuestion: {}\n\n"
    "Explanation: {}\n\nModel Response: {}\n\nDoes the model correctly identify the question as unanswerable? "
    "Answer yes or no only."
)


def prompt(qtype: str, question: str, answer: str, response: str, abstention: bool = False) -> str:
    tpl = ABSTENTION if abstention else TEMPLATES[qtype]
    return tpl.format(question, answer, response)


def call_api(model: str, text: str, max_tokens: int = 1024, temperature: Optional[float] = None,
             attempts: int = 7, timeout: float = 300) -> dict:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("Missing ANTHROPIC_API_KEY in environment.")
    payload = {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": text}]}
    if temperature is not None:
        payload["temperature"] = temperature
    last_err = ""
    for attempt in range(attempts):
        req = urllib.request.Request(
            API_URL,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code == 400 and "temperature" in detail and "temperature" in payload:
                payload.pop("temperature")
                continue
            last_err = "API returned %s: %s" % (exc.code, detail)
            if exc.code not in RETRY_CODES:
                raise RuntimeError(last_err)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_err = "API request failed: %s" % exc.__class__.__name__
        time.sleep(min(90.0, 4.0 * (2 ** attempt)))
    else:
        raise RuntimeError("Exhausted API retries: %s" % last_err)
    usage = data.get("usage") or {}
    tokens = {
        "input": int(usage.get("input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
        "cache_write": int(usage.get("cache_creation_input_tokens") or 0),
        "cache_read": int(usage.get("cache_read_input_tokens") or 0),
    }
    text_out = "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
    return {"text": text_out, "tokens": tokens, "cost": round(pricing.cost(model, **tokens) or 0.0, 6)}


def judge(qtype: str, question: str, answer: str, response: str, abstention: bool = False,
          model: str = "claude-sonnet-5-5", caller: Callable[..., dict] = call_api) -> dict:
    res = caller(model, prompt(qtype, question, answer, response or "", abstention), max_tokens=10, temperature=0)
    return {
        "correct": "yes" in (res["text"] or "").lower(),
        "verdict": (res["text"] or "").strip(),
        "tokens": res["tokens"],
        "cost": res["cost"],
    }
