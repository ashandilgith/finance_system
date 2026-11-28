"""Optional AI pre-fill of a request from a bill photo. One code path for every provider:
Gemini (cloud) and llama.cpp (local) both speak the OpenAI Chat Completions API.

The AI only suggests field values; the requester confirms them and rules decide everything else.
"""
import base64
import json
import logging

from django.conf import settings

log = logging.getLogger(__name__)
PROMPT = ("Read this bill or receipt. Return JSON with keys: vendor_name, document_number, document_date "
          "(YYYY-MM-DD or null), total_amount (number or null), currency, legibility (good|partial|poor), "
          "handwritten (true/false), notes. Do not guess figures you cannot read.")


def enabled():
    return settings.AI_ENABLED


def read_bill(raw: bytes, mime: str) -> dict:
    if not enabled():
        return {}
    from openai import OpenAI

    client = OpenAI(base_url=settings.AI_BASE_URL, api_key=settings.AI_API_KEY or "not-needed", timeout=60, max_retries=1)
    url = f"data:{mime};base64,{base64.b64encode(raw).decode()}"
    try:
        resp = client.chat.completions.create(
            model=settings.AI_MODEL, temperature=0, response_format={"type": "json_object"},
            messages=[{"role": "user", "content": [{"type": "text", "text": PROMPT},
                                                   {"type": "image_url", "image_url": {"url": url}}]}])
        return json.loads(resp.choices[0].message.content or "{}")
    except Exception as exc:  # noqa: BLE001 – AI is advisory; never block the form
        log.warning("AI read failed: %s", exc)
        return {"error": str(exc)[:200]}
