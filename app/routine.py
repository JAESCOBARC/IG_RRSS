"""Lanza a mano la rutina de Claude que genera la tanda (disparador «API» de la rutina).

La app no genera contenido: solo avisa a la rutina en la nube, que ejecuta lo mismo que los lunes y sube
los borradores. Configuración (solo en las variables de entorno de Render, nunca en el repo):
  ROUTINE_FIRE_URL  https://api.anthropic.com/v1/claude_code/routines/trig_.../fire
  ROUTINE_TOKEN     token de ese disparador (sk-ant-oat01-...)
"""
import os

import requests

PREFIX = "https://api.anthropic.com/v1/claude_code/routines/"  # el token solo se envía aquí


class RoutineError(Exception):
    """No se pudo lanzar la rutina. `maybe_started`: puede que sí haya arrancado."""

    def __init__(self, message: str, maybe_started: bool = False):
        super().__init__(message)
        self.maybe_started = maybe_started


def _config() -> tuple[str, str]:
    return os.environ.get("ROUTINE_FIRE_URL", "").strip(), os.environ.get("ROUTINE_TOKEN", "").strip()


def configured() -> bool:
    url, token = _config()
    return url.startswith(PREFIX) and url.endswith("/fire") and bool(token)


def fire() -> str:
    """Arranca una sesión de la rutina y devuelve su enlace. No espera a que termine."""
    if not configured():
        raise RoutineError("Faltan ROUTINE_FIRE_URL o ROUTINE_TOKEN en el servidor, o la URL no es válida.")
    url, token = _config()
    try:
        resp = requests.post(url, json={}, timeout=30, allow_redirects=False, headers={
            "Authorization": f"Bearer {token}",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "experimental-cc-routine-2026-04-01",
        })
    except requests.RequestException:
        raise RoutineError("No hubo respuesta de Claude. Puede que la tanda haya arrancado: míralo en "
                           "claude.ai/code/routines antes de repetir.", maybe_started=True) from None
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200:
        error = body.get("error") if isinstance(body, dict) else None
        detail = error.get("message", "") if isinstance(error, dict) else ""
        raise RoutineError(f"Claude respondió {resp.status_code}. {detail}".replace(token, "***")[:300])
    link = str(body.get("claude_code_session_url", ""))
    return link if link.startswith("https://claude.ai/") else ""
