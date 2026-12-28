"""Can this machine process a job right now? Checked before every claim, so a job is only taken when the
models it needs are reachable: a job claimed while LM Studio is down would only fail."""

import httpx

from worker.config import Settings

PROBE_TIMEOUT_S = 5


async def models_unready(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> str | None:
    """None when the model server answers and offers every model the worker uses, else a short reason."""
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S, transport=transport) as client:
            resp = await client.get(f"{settings.llm_url.rstrip('/')}/models")
            resp.raise_for_status()
        offered = {m["id"] for m in resp.json()["data"]}
    except httpx.HTTPError as exc:
        return f"model server unreachable ({type(exc).__name__})"
    except (ValueError, KeyError, TypeError) as exc:
        return f"model server gave an unreadable model list ({type(exc).__name__})"
    missing = sorted({settings.llm_model, settings.photo_model} - offered)
    if missing:
        return f"model server does not offer {', '.join(missing)}"
    return None
