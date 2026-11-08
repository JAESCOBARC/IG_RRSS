"""Ajustes generales guardados en la base de datos (se editan desde el panel → Ajustes).

- Tamaño de la tanda: cuántos borradores de cada tipo genera la rutina semanal.
- Hashtags fijos: se añaden a todas las publicaciones con texto (carrusel, publicación y reel).
"""
import json
import re

import db
from schedule import KINDS

KEY_BATCH, KEY_TAGS = "settings_batch", "settings_fixed_hashtags"
DEFAULT_BATCH = {k: 1 for k in KINDS}
MAX_PER_KIND = 10
MAX_FIXED_TAGS = 15  # el tope de Instagram es 30; deja sitio a los 3-6 propios de cada post


class SettingsError(Exception):
    """Ajuste no válido."""


def get_batch(conn) -> dict[str, int]:
    raw = db.kv_get(conn, KEY_BATCH)
    batch = dict(DEFAULT_BATCH)
    if raw:
        try:
            batch.update({k: int(v) for k, v in json.loads(raw).items() if k in KINDS})
        except (ValueError, TypeError, AttributeError):
            pass
    return batch


def get_hashtags(conn) -> list[str]:
    raw = db.kv_get(conn, KEY_TAGS)
    try:
        tags = json.loads(raw) if raw else []
    except ValueError:
        tags = []
    return [t for t in tags if isinstance(t, str)]


def parse_hashtags(text: str) -> list[str]:
    """Hashtags separados por espacios, comas o saltos de línea; con o sin #. Sin repetidos."""
    tags: list[str] = []
    for raw in re.split(r"[\s,;]+", text or ""):
        tag = raw.strip().lstrip("#")
        if not tag:
            continue
        if not re.fullmatch(r"\w+", tag):
            raise SettingsError(f"Hashtag no válido: «{raw}». Solo letras, números y guion bajo, sin espacios.")
        if tag.lower() not in [t.lower() for t in tags]:
            tags.append(tag)
    if len(tags) > MAX_FIXED_TAGS:
        raise SettingsError(f"Demasiados hashtags fijos ({len(tags)}); el máximo es {MAX_FIXED_TAGS}.")
    return tags


def save_batch(conn, values: dict) -> None:
    batch = {}
    for kind in KINDS:
        try:
            n = int(str(values.get(kind, "")).strip())
        except ValueError:
            raise SettingsError("Las cantidades deben ser números enteros.") from None
        if not 0 <= n <= MAX_PER_KIND:
            raise SettingsError(f"La cantidad de cada tipo va de 0 a {MAX_PER_KIND}.")
        batch[kind] = n
    db.kv_set(conn, KEY_BATCH, json.dumps(batch))


def save_hashtags(conn, text: str) -> list[str]:
    tags = parse_hashtags(text)
    db.kv_set(conn, KEY_TAGS, json.dumps(tags, ensure_ascii=False))
    return tags


def merge_hashtags(own: list[str], fixed: list[str]) -> list[str]:
    """Los del post primero y, detrás, los fijos que falten (sin repetir, ignorando mayúsculas)."""
    out = list(own)
    for tag in fixed:
        if tag.lower() not in [t.lower() for t in out]:
            out.append(tag)
    return out
