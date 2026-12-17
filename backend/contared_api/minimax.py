"""Server-only MiniMax client. Never logs credentials, prompts or provider bodies."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings


class MiniMaxError(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def configured():
    return bool(getattr(settings, "MINIMAX_API_KEY", "").strip())


def complete(messages, *, timeout=60):
    key = getattr(settings, "MINIMAX_API_KEY", "").strip()
    if not key:
        raise MiniMaxError("MiniMax no está configurado en el servidor.")
    # Empty optional environment variables must use the default too. Some hosts
    # preserve copied quotes/whitespace around values entered through their UI.
    model = (getattr(settings, "MINIMAX_MODEL", "") or "").strip()
    if len(model) >= 2 and model[0] == model[-1] and model[0] in ("'", '\"'):
        model = model[1:-1].strip()
    model = model or "MiniMax-M3.1-Flash"
    if model not in {"MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"}:
        raise MiniMaxError("El modelo de MiniMax configurado no está habilitado.")
    payload = {"model": model, "messages": messages, "max_completion_tokens": 4096}
    if model != "MiniMax-M3":
        payload["reasoning_effort"] = "low"
    request = Request(
        "https://api.minimax.io/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        # Refuse redirects so the Authorization header cannot reach another host.
        with build_opener(_NoRedirect()).open(request, timeout=min(max(timeout, 1), 60)) as response:
            raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise MiniMaxError("MiniMax devolvió una respuesta demasiado extensa.")
            data = json.loads(raw)
    except HTTPError as exc:
        messages_by_status = {
            401: "MiniMax rechazó la clave. Revisá la clave de M Plan del servidor.",
            402: "MiniMax no tiene cuota o recursos disponibles para esta consulta. Revisá Plan Usage y la clave de M Plan.",
            429: "MiniMax alcanzó su límite temporal. Esperá un momento antes de reintentar.",
        }
        raise MiniMaxError(messages_by_status.get(exc.code, "MiniMax no pudo atender la consulta. Intentá de nuevo más tarde.")) from None
    except (URLError, TimeoutError, OSError):
        raise MiniMaxError("No se pudo conectar con MiniMax. Intentá de nuevo más tarde.") from None
    except (ValueError, UnicodeError):
        raise MiniMaxError("MiniMax devolvió una respuesta que no se pudo interpretar.") from None
    if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("base_resp", {}), dict) or (data.get("base_resp") or {}).get("status_code"):
        raise MiniMaxError("MiniMax rechazó la consulta. Revisá la disponibilidad de tu plan.")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise MiniMaxError("MiniMax no devolvió una respuesta de texto válida.")
    choice = choices[0]
    message = choice.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if choice.get("finish_reason") == "length":
        raise MiniMaxError("MiniMax no terminó la respuesta. Intentá nuevamente.")
    if not isinstance(content, str) or not content.strip() or len(content) > 16000 or message.get("tool_calls"):
        raise MiniMaxError("MiniMax no devolvió una respuesta de texto válida.")
    return content.strip()
