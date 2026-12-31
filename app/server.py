"""Panel de aprobación de posts de Instagram.

Flujo: Claude sube un borrador (POST /api/drafts) -> el usuario lo revisa en el panel y
lo aprueba (pasa a la cola) -> un aviso periódico (POST /api/cron/tick, desde GitHub
Actions) publica el post más antiguo de la cola en cada hueco de la programación (guardada en
la base de datos y editable desde el panel), sirviendo el servidor las imágenes, y después
BORRA los JPG. Solo se conserva el texto, el estado y el enlace del post. El acceso es por
usuarios (roles «admin» y «editor»); la cuenta integrada «admin» usa ADMIN_PASSWORD.
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

import accounts
import db
import guards
import instagram
import routine
import schedule
import schedule_store
import settings_store
import urls_store
import video
from schedule import KINDS

DEV = os.environ.get("APP_ENV") == "dev"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")  # contraseña de la cuenta integrada «admin»
API_KEY = os.environ.get("API_KEY", "")
MAX_CAPTION = 2200
MAX_SLIDES = 10
MAX_HASHTAGS = 30
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # límite de Instagram por imagen
MAX_VIDEO_BYTES = 40 * 1024 * 1024  # la base de datos es pequeña y el vídeo es temporal
VIDEO_SECONDS = (3.0, 30.5)         # un Reel: mínimo de Instagram y tope de esta app (30 s)
RATIO_TOL = 0.005
FEED_RATIO = (0.8, 1.91)      # ancho/alto admitido en el feed (4:5 a 1,91:1)
STORY_RATIO = (0.5, 0.6)      # historias: 9:16 (0,5625)
# reglas por tipo: nº de imágenes (mín, máx), rango de proporción y si lleva texto de publicación
KIND_RULES = {
    "carrusel": {"count": (2, MAX_SLIDES), "ratio": FEED_RATIO, "caption": True},
    "publicacion": {"count": (1, 1), "ratio": FEED_RATIO, "caption": True},
    "historia": {"count": (1, 1), "ratio": STORY_RATIO, "caption": False},
    "reel": {"count": (1, 1), "ratio": STORY_RATIO, "caption": True, "video": True},
}
TOKEN_REFRESH_DAYS = 20
STUCK_MINUTES = 10
MANUAL_BATCH_MINUTES = 30  # pausa mínima entre dos tandas lanzadas a mano
TICK_STALE_HOURS = 2  # sin avisos del programador durante más de esto -> se avisa en el panel

def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=60 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=not DEV,
    PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30),
)
db.init_db()


# ----------------------------------------------------------------- seguridad ----

def safe_eq(a: str, b: str) -> bool:
    """Comparación en tiempo constante (admite texto no ASCII)."""
    return hmac.compare_digest(a.encode(), b.encode())


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def check_csrf():
    sent = request.form.get("csrf", "")
    if not sent or not safe_eq(sent, session.get("csrf", "")):
        abort(400, "Formulario caducado. Recarga la página e inténtalo de nuevo.")


app.jinja_env.globals["csrf_token"] = csrf_token


@app.template_filter("fmt")
def fmt_date(value):
    return f"{value[:10]} {value[11:16]} UTC" if value else ""


def current_user(conn=None):
    """Usuario de la sesión, comprobado en cada petición: si se borra la cuenta, pierde el acceso
    al momento. None si no ha iniciado sesión."""
    if "user" not in g:
        uid, user = session.get("uid"), None
        if uid == accounts.ENV_ID:
            user = accounts.env_user() if ADMIN_PASSWORD else None
        elif uid:
            if conn is None:
                with db.connect() as own:
                    user = accounts.get(own, uid)
            else:
                user = accounts.get(conn, uid)
        g.user = user
    return g.user


app.jinja_env.globals["current_user"] = current_user


@app.context_processor
def inject_user():
    return {"user": current_user()}


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            session.pop("uid", None)
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if current_user()["role"] != "admin":
            abort(403, "Esta sección es solo para administradores.")
        return fn(*args, **kwargs)
    return wrapper


def api_key_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        sent = header[7:] if header.startswith("Bearer ") else ""
        if not API_KEY or not sent or not safe_eq(sent, API_KEY):
            return jsonify(error="no autorizado"), 401
        return fn(*args, **kwargs)
    return wrapper


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    if request.endpoint not in ("static", "media"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


_attempts: dict[str, list[float]] = {}


def _too_many_attempts(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _attempts.get(ip, []) if now - t < 900]
    _attempts[ip] = recent
    return len(recent) >= 5


# ------------------------------------------------------------------ utilidades --

def build_caption(caption: str, hashtags: list[str]) -> str:
    tags = " ".join("#" + h for h in hashtags)
    return caption.strip() + ("\n\n" + tags if tags else "")


def post_view(row: dict) -> dict:
    row["hashtags"] = json.loads(row["hashtags"])
    row["slides_text"] = json.loads(row["slides_text"])
    # las historias no llevan texto de publicación
    row["caption_full"] = "" if row.get("kind") == "historia" else build_caption(row["caption"], row["hashtags"])
    return row


def jpeg_size(data: bytes):
    """(ancho, alto) de un JPEG leyendo su cabecera, o None si no se puede."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def media_exts(conn, pid: str) -> list[str]:
    """Extensión de cada archivo del post («jpg» o «mp4»), por orden, leyendo solo su cabecera."""
    rows = db.query(conn, "SELECT substr(data, 5, 4) AS head FROM images WHERE post_id = %s ORDER BY position", (pid,))
    return ["mp4" if bytes(r["head"]) == b"ftyp" else "jpg" for r in rows]


def is_stuck(post: dict) -> bool:
    if post["status"] != "publishing":
        return False
    updated = dt.datetime.fromisoformat(post["updated_at"])
    return dt.datetime.now(dt.timezone.utc) - updated > dt.timedelta(minutes=STUCK_MINUTES)


app.jinja_env.globals["is_stuck"] = is_stuck
app.jinja_env.globals["KIND"] = {"carrusel": "Carrusel", "publicacion": "Publicación", "historia": "Historia", "reel": "Reel"}
app.jinja_env.globals["STATUS"] = {
    "draft": "Por aprobar", "approved": "En cola", "publishing": "Publicando…",
    "failed": "Falló", "published": "Publicado", "rejected": "Rechazado",
}


def redact(text: str, hidden: list[str]) -> str:
    for value in hidden:
        if value:
            text = text.replace(value, "***")
    return text


# --------------------------------------------------------------------- token ----

def _fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def get_token(conn) -> str:
    """Token vigente: el renovado guardado en la base de datos, salvo que se haya
    cambiado el de la variable de entorno (entonces manda el nuevo)."""
    env_token = os.environ.get("IG_ACCESS_TOKEN", "")
    stored = db.kv_get(conn, "ig_token")
    if stored and db.kv_get(conn, "ig_token_env_fp") == _fp(env_token):
        return stored
    return env_token


def maybe_refresh_token(conn) -> None:
    """Renueva el token si hace más de TOKEN_REFRESH_DAYS. Nunca falla hacia fuera."""
    try:
        now = dt.datetime.now(dt.timezone.utc)
        for key, days in (("ig_token_refreshed_at", TOKEN_REFRESH_DAYS), ("ig_token_tried_at", 0.25)):
            last = db.kv_get(conn, key)
            if last and now - dt.datetime.fromisoformat(last) < dt.timedelta(days=days):
                return
        token = get_token(conn)
        if not token:
            return
        db.kv_set(conn, "ig_token_tried_at", db.now())
        new_token, _ = instagram.refresh(token)
        db.kv_set(conn, "ig_token", new_token)
        db.kv_set(conn, "ig_token_env_fp", _fp(os.environ.get("IG_ACCESS_TOKEN", "")))
        db.kv_set(conn, "ig_token_refreshed_at", db.now())
    except Exception:
        pass  # se reintenta en el próximo inicio de sesión o publicación


# --------------------------------------------------------------------- acceso ---

@app.get("/healthz")
def healthz():
    return "ok"


@app.route("/login", methods=["GET", "POST"])
def login():
    if not ADMIN_PASSWORD:
        return "Servidor sin ADMIN_PASSWORD configurada.", 503
    if request.method == "POST":
        check_csrf()
        ip = request.remote_addr or "?"
        user = None
        if _too_many_attempts(ip):
            flash("Demasiados intentos. Espera 15 minutos.", "error")
        else:
            with db.connect() as conn:
                user = accounts.authenticate(conn, request.form.get("username", ""),
                                             request.form.get("password", ""), ADMIN_PASSWORD, safe_eq)
                if user:
                    maybe_refresh_token(conn)
            if user:
                session.clear()
                session["uid"] = user["id"]
                session.permanent = True
                target = request.args.get("next", "")
                return redirect(target if target.startswith("/") and not target.startswith("//") else url_for("index"))
            _attempts.setdefault(ip, []).append(time.time())
            flash("Usuario o contraseña incorrectos.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------- panel ---

def _queue_context(conn) -> dict:
    """Programación, hora prevista de cada post aprobado y salud del programador."""
    approved = db.query(conn, "SELECT id, kind FROM posts WHERE status = 'approved' ORDER BY approved_at ASC")
    last_tick = db.kv_get(conn, "last_tick_at")
    ctx = {"eta": {}, "schedule_text": "", "schedule_error": None, "last_tick": last_tick, "no_slot": [],
           "tick_stale": (not last_tick) or utcnow() - dt.datetime.fromisoformat(last_tick)
           > dt.timedelta(hours=TICK_STALE_HOURS)}
    try:
        cfg = schedule_store.load(conn)
        for kind in KINDS:
            ids = [r["id"] for r in approved if r["kind"] == kind]
            if not ids:
                continue
            if kind not in cfg.kinds():
                ctx["no_slot"].append(kind)
                continue
            last = db.kv_get(conn, f"last_slot:{kind}")
            used = dt.datetime.fromisoformat(last) if last else None
            for pid, slot in zip(ids, cfg.upcoming(utcnow(), used, len(ids), kind)):
                ctx["eta"][pid] = cfg.label(slot)
        ctx["schedule_text"] = f"{cfg.describe()} · hora de {cfg.tz_name}"
    except schedule.ScheduleError as exc:
        ctx["schedule_error"] = str(exc)
    return ctx


@app.get("/")
@login_required
def index():
    with db.connect() as conn:
        rows = db.query(conn, (
            "SELECT p.id, p.title, p.status, p.kind, p.created_at, p.approved_at, p.published_at, p.permalink, p.updated_at, "
            "(SELECT COUNT(*) FROM images i WHERE i.post_id = p.id) AS n_images, "
            "(SELECT substr(i.data, 5, 4) FROM images i WHERE i.post_id = p.id AND i.position = 0) AS head "
            "FROM posts p ORDER BY p.created_at DESC LIMIT 100"))
        refreshed = db.kv_get(conn, "ig_token_refreshed_at")
        queue = _queue_context(conn)
        batch = None
        if current_user()["role"] == "admin":
            batch = {"configured": routine.configured(), "at": db.kv_get(conn, "manual_batch_at"),
                     "url": db.kv_get(conn, "manual_batch_url"), "total": sum(settings_store.get_batch(conn).values())}
    for r in rows:
        head = r.pop("head")
        r["is_video"] = head is not None and bytes(head) == b"ftyp"
    groups = {s: [r for r in rows if r["status"] == s]
              for s in ("draft", "approved", "publishing", "failed", "published", "rejected")}
    groups["approved"].sort(key=lambda r: r["approved_at"] or "")
    return render_template("index.html", groups=groups, refreshed=refreshed, queue=queue, batch=batch)


@app.post("/admin/batch/generate")
@admin_required
def batch_generate():
    """Lanza ya la rutina que genera la tanda. Solo crea borradores: nada se publica sin aprobarlo."""
    check_csrf()
    if request.form.get("confirm") != "on":
        flash("Marca la casilla de confirmación para generar la tanda.", "error")
        return redirect(url_for("index"))
    if not routine.configured():
        flash("El botón aún no está configurado en el servidor.", "error")
        return redirect(url_for("index"))
    stamp = utcnow().isoformat(timespec="seconds")
    limit = (utcnow() - dt.timedelta(minutes=MANUAL_BATCH_MINUTES)).isoformat(timespec="seconds")
    with db.connect() as conn:
        db.execute(conn, ("INSERT INTO kv (key, value, updated_at) VALUES ('manual_batch_at', '', %s) "
                          "ON CONFLICT (key) DO NOTHING"), (db.now(),))
        claimed = db.query(conn, ("UPDATE kv SET value = %s, updated_at = %s "
                                  "WHERE key = 'manual_batch_at' AND value < %s RETURNING key"),
                           (stamp, db.now(), limit))
    if not claimed:
        flash(f"Ya lanzaste una tanda hace menos de {MANUAL_BATCH_MINUTES} minutos. Espera a que lleguen "
              "los borradores.", "error")
        return redirect(url_for("index"))
    try:
        link = routine.fire()
    except routine.RoutineError as exc:
        if not exc.maybe_started:  # seguro que no arrancó: se puede reintentar ya
            with db.connect() as conn:
                db.kv_set(conn, "manual_batch_at", "")
        flash(str(exc), "error")
    else:
        with db.connect() as conn:
            db.kv_set(conn, "manual_batch_url", link)
        flash("Tanda en marcha. Los borradores irán apareciendo aquí en unos minutos.", "ok")
    return redirect(url_for("index"))


def _load_post(conn, pid: str) -> dict:
    row = db.one(conn, "SELECT * FROM posts WHERE id = %s", (pid,))
    if not row:
        abort(404)
    return post_view(row)


@app.get("/post/<pid>")
@login_required
def post_page(pid):
    with db.connect() as conn:
        post = _load_post(conn, pid)
        exts = media_exts(conn, pid)
        queue = _queue_context(conn)
    violations = guards.check(post["caption_full"], *post["slides_text"])
    return render_template("post.html", post=post, exts=exts, n_images=len(exts), violations=violations, queue=queue,
                           refresh=post["status"] == "publishing" and not is_stuck(post))


@app.get("/media/<pid>/<int:n>.mp4", endpoint="media_video")
@app.get("/media/<pid>/<int:n>.jpg")
def media(pid, n):
    """Imagen o vídeo (Reel o carrusel con música) de un borrador. Pública SOLO mientras se publica (Instagram las descarga);
    fuera de esa ventana solo la ve quien ha iniciado sesión."""
    with db.connect() as conn:
        row = db.one(conn, (
            "SELECT p.status, i.data FROM images i JOIN posts p ON p.id = i.post_id "
            "WHERE i.post_id = %s AND i.position = %s"), (pid, n))
        logged_in = bool(row) and row["status"] != "publishing" and bool(current_user(conn))
    if not row or (row["status"] != "publishing" and not logged_in):
        abort(404)
    data = bytes(row["data"])
    is_video = data[4:8] == b"ftyp"
    if is_video != request.path.endswith(".mp4"):
        abort(404)
    resp = Response(data, mimetype="video/mp4" if is_video else "image/jpeg",
                    headers={"Cache-Control": "private, no-store", "Accept-Ranges": "none"})
    if is_video and row["status"] != "publishing":   # el panel (Safari/iOS) pide el vídeo por tramos
        resp.headers.pop("Accept-Ranges")
        resp.make_conditional(request, accept_ranges=True, complete_length=len(data))
    return resp


def _set_status(conn, pid: str, allowed_from: tuple[str, ...], status: str, error=None) -> bool:
    marks = ", ".join("%s" for _ in allowed_from)
    rows = db.query(conn, (
        f"UPDATE posts SET status = %s, updated_at = %s, error = %s "
        f"WHERE id = %s AND status IN ({marks}) RETURNING id"),
        (status, db.now(), error, pid, *allowed_from))
    return bool(rows)


def _publish_blocker(conn, pid: str, post: dict) -> str | None:
    """Motivo por el que el post no puede publicarse (None si todo está en orden)."""
    if guards.check(post["caption_full"], *post["slides_text"]):
        return "El contenido incumple la restricción de CTA. No se puede publicar."
    if not db.one(conn, "SELECT COUNT(*) AS n FROM images WHERE post_id = %s", (pid,))["n"]:
        return "Este borrador no tiene imágenes."
    if not (os.environ.get("IG_USER_ID") and get_token(conn)):
        return "Faltan IG_USER_ID / IG_ACCESS_TOKEN en el servidor."
    return None


@app.post("/post/<pid>/approve")
@login_required
def approve(pid):
    """Autoriza el post: pasa a la cola. Se publica en el próximo hueco libre de la programación."""
    check_csrf()
    if request.form.get("confirm") != "on":
        flash("Marca la casilla de confirmación para autorizar la publicación.", "error")
        return redirect(url_for("post_page", pid=pid))
    with db.connect() as conn:
        post = _load_post(conn, pid)
        blocker = _publish_blocker(conn, pid, post)
        if blocker:
            flash(blocker, "error")
            return redirect(url_for("post_page", pid=pid))
        rows = db.query(conn, (
            "UPDATE posts SET status = 'approved', approved_at = %s, approved_by = %s, updated_at = %s "
            "WHERE id = %s AND status = 'draft' RETURNING id"),
            (db.now_precise(), current_user()["username"], db.now(), pid))
        if not rows:
            flash("Este post ya no está en borrador.", "error")
        else:
            flash("Autorizado. Está en la cola y se publicará en el próximo hueco libre.", "ok")
    return redirect(url_for("post_page", pid=pid))


@app.post("/post/<pid>/publish-now")
@login_required
def publish_now(pid):
    """Publicación inmediata, sin esperar al hueco: la autoriza el usuario en el panel. No gasta
    ningún hueco de la programación. Vale para un borrador o un post en cola."""
    check_csrf()
    if request.form.get("confirm") != "on":
        flash("Marca la casilla de confirmación para publicar ahora.", "error")
        return redirect(url_for("post_page", pid=pid))
    with db.connect() as conn:
        post = _load_post(conn, pid)
        blocker = _publish_blocker(conn, pid, post)
        if blocker:
            flash(blocker, "error")
            return redirect(url_for("post_page", pid=pid))
        rows = db.query(conn, (
            "UPDATE posts SET status = 'publishing', updated_at = %s, error = NULL, "
            "approved_at = COALESCE(approved_at, %s), approved_by = COALESCE(approved_by, %s) "
            "WHERE id = %s AND status IN ('draft', 'approved') RETURNING id"),
            (db.now(), db.now_precise(), current_user()["username"], pid))
    if not rows:
        flash("Este post ya no se puede publicar desde su estado actual.", "error")
    else:
        base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/") or request.url_root.rstrip("/")
        _start_publish([pid], base)
        flash("Publicando ahora en Instagram…", "ok")
    return redirect(url_for("post_page", pid=pid))


@app.post("/post/<pid>/unqueue")
@login_required
def unqueue(pid):
    """Saca un post de la cola (vuelve a borrador) antes de que llegue su turno."""
    check_csrf()
    with db.connect() as conn:
        rows = db.query(conn, (
            "UPDATE posts SET status = 'draft', approved_at = NULL, approved_by = NULL, updated_at = %s "
            "WHERE id = %s AND status = 'approved' RETURNING id"), (db.now(), pid))
    flash("Sacado de la cola." if rows else "Este post ya no está en la cola.", "ok" if rows else "error")
    return redirect(url_for("post_page", pid=pid))


def _start_publish(pids: list[str], base_url: str) -> None:
    """Publica en orden, en un solo hilo, los posts indicados."""
    def run():
        for pid in pids:
            _publish_worker(pid, base_url)
    threading.Thread(target=run, daemon=False).start()


def _claim_slot(conn, kind: str, slot_iso: str) -> bool:
    """Marca el hueco de ese tipo como usado. Atómico: solo un aviso del programador lo consigue."""
    key = f"last_slot:{kind}"
    db.execute(conn, ("INSERT INTO kv (key, value, updated_at) VALUES (%s, '', %s) "
                      "ON CONFLICT (key) DO NOTHING"), (key, db.now()))
    return bool(db.query(conn, (
        "UPDATE kv SET value = %s, updated_at = %s WHERE key = %s AND value < %s RETURNING key"),
        (slot_iso, db.now(), key, slot_iso)))


def _take_oldest(conn, kind):
    """Pasa a «publicando» el post aprobado más antiguo (del tipo dado, o de cualquiera)."""
    where, params = ("AND kind = %s ", (kind,)) if kind else ("", ())
    rows = db.query(conn, (
        "UPDATE posts SET status = 'publishing', updated_at = %s, error = NULL "
        f"WHERE id = (SELECT id FROM posts WHERE status = 'approved' {where}ORDER BY approved_at ASC LIMIT 1) "
        "AND status = 'approved' RETURNING id, kind"), (db.now(), *params))
    return rows[0] if rows else None


@app.post("/api/cron/tick")
@api_key_required
def api_tick():
    """Aviso del programador (GitHub Actions, cada ~30 min). Por cada tipo con un hueco de
    schedule.txt vigente y sin usar, publica el post más antiguo de la cola de ese tipo (o deja
    el hueco vacío). `?force=1[&kind=historia]` publica ya el más antiguo, sin gastar hueco:
    solo para pruebas manuales."""
    force = request.args.get("force") == "1"
    only_kind = request.args.get("kind") or None
    if only_kind and only_kind not in KINDS:
        return _bad(f"kind debe ser uno de: {', '.join(KINDS)}", 400)
    targets: list[tuple[str | None, str | None]] = []  # (tipo, hueco)
    used_slots: list[str] = []
    with db.connect() as conn:
        db.kv_set(conn, "last_tick_at", utcnow().isoformat(timespec="seconds"))
        if force:
            targets = [(only_kind, None)]
        else:
            try:
                due = schedule_store.load(conn).due_slots(utcnow())
            except schedule.ScheduleError as exc:
                return jsonify(error=str(exc)), 500
            if not due:
                return jsonify(action="idle")
            for kind, slot in due.items():
                slot_iso = slot.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
                if _claim_slot(conn, kind, slot_iso):
                    targets.append((kind, slot_iso))
                else:
                    used_slots.append(f"{kind}@{slot_iso}")
            if not targets:
                return jsonify(action="slot-used", slots=used_slots)
        picked = []
        for kind, slot_iso in targets:
            row = _take_oldest(conn, kind)
            if row:
                picked.append({"post_id": row["id"], "kind": row["kind"], "slot": slot_iso})
    if not picked:
        return jsonify(action="empty-queue", slots=[t[1] for t in targets])
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/") or request.url_root.rstrip("/")
    _start_publish([p["post_id"] for p in picked], base)
    return jsonify(action="publishing", post_id=picked[0]["post_id"],
                   post_ids=[p["post_id"] for p in picked], posts=picked)


def _publish_worker(pid: str, base_url: str) -> None:
    hidden: list[str] = []
    try:
        with db.connect() as conn:
            maybe_refresh_token(conn)
            post = _load_post(conn, pid)
            exts = media_exts(conn, pid)
            token = get_token(conn)
        if guards.check(post["caption_full"], *post["slides_text"]):
            raise ValueError("el contenido incumple la restricción de CTA")
        if not exts:
            raise ValueError("el post no tiene imágenes")
        user_id = os.environ.get("IG_USER_ID", "")
        hidden = [token, user_id]
        urls = [f"{base_url}/media/{pid}/{i}.{ext}" for i, ext in enumerate(exts)]
        result = instagram.publish(urls, post["caption_full"], user_id, token, kind=post["kind"])
    except Exception as exc:  # noqa: BLE001 - cualquier fallo deja el post en "failed"
        with db.connect() as conn:
            _set_status(conn, pid, ("publishing",), "failed", redact(str(exc), hidden)[:500])
        return
    with db.connect() as conn:
        db.execute(conn, (
            "UPDATE posts SET status = 'published', updated_at = %s, published_at = %s, "
            "media_id = %s, permalink = %s, error = NULL WHERE id = %s"),
            (db.now(), db.now(), result["media_id"], result["permalink"], pid))
        db.execute(conn, "DELETE FROM images WHERE post_id = %s", (pid,))  # no se guarda nada


@app.post("/post/<pid>/reject")
@login_required
def reject(pid):
    check_csrf()
    with db.connect() as conn:
        if _set_status(conn, pid, ("draft", "approved", "failed"), "rejected"):
            db.execute(conn, "DELETE FROM images WHERE post_id = %s", (pid,))
            flash("Post rechazado. Las imágenes se han borrado.", "ok")
        else:
            flash("Este post no se puede rechazar en su estado actual.", "error")
    return redirect(url_for("index"))


@app.post("/post/<pid>/reopen")
@login_required
def reopen(pid):
    """Un post fallido vuelve a borrador (conserva las imágenes) para revisarlo de nuevo."""
    check_csrf()
    with db.connect() as conn:
        if not _set_status(conn, pid, ("failed",), "draft"):
            flash("Solo se pueden reabrir posts fallidos.", "error")
    return redirect(url_for("post_page", pid=pid))


@app.post("/post/<pid>/unstick")
@login_required
def unstick(pid):
    check_csrf()
    with db.connect() as conn:
        post = _load_post(conn, pid)
        if is_stuck(post):
            _set_status(conn, pid, ("publishing",), "failed",
                        "Interrumpido. Comprueba en Instagram si llegó a publicarse antes de reintentar.")
        else:
            flash("El post sigue publicándose; espera un poco.", "error")
    return redirect(url_for("post_page", pid=pid))


@app.post("/post/<pid>/delete")
@login_required
def delete(pid):
    check_csrf()
    with db.connect() as conn:
        rows = db.query(conn, "DELETE FROM posts WHERE id = %s AND status <> 'publishing' RETURNING id", (pid,))
    flash("Post eliminado." if rows else "No se puede eliminar un post que se está publicando.", "ok" if rows else "error")
    return redirect(url_for("index"))


# ------------------------------------------------------------ cuenta y usuarios ---

@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    """Cada usuario cambia su propia contraseña (la de «admin» es la variable ADMIN_PASSWORD de Render)."""
    user = current_user()
    if request.method == "POST" and not user.get("builtin"):
        check_csrf()
        new, again = request.form.get("new_password", ""), request.form.get("again", "")
        with db.connect() as conn:
            if not accounts.verify_password(conn, user["id"], request.form.get("current_password", "")):
                flash("La contraseña actual no es correcta.", "error")
            elif new != again:
                flash("Las contraseñas nuevas no coinciden.", "error")
            else:
                try:
                    accounts.set_password(conn, user["id"], new)
                    flash("Contraseña cambiada.", "ok")
                except accounts.AccountError as exc:
                    flash(str(exc), "error")
        return redirect(url_for("account"))
    return render_template("account.html", roles=accounts.ROLES, min_password=accounts.MIN_PASSWORD)


@app.get("/admin/users")
@admin_required
def users_page():
    with db.connect() as conn:
        users = accounts.list_all(conn)
    return render_template("users.html", users=users, roles=accounts.ROLES, min_password=accounts.MIN_PASSWORD)


@app.post("/admin/users")
@admin_required
def users_create():
    check_csrf()
    with db.connect() as conn:
        try:
            created = accounts.create(conn, request.form.get("username", ""), request.form.get("password", ""),
                                      request.form.get("role", ""), current_user()["username"])
            flash(f"Usuario «{created['username']}» creado. Pásale su contraseña por un canal privado.", "ok")
        except accounts.AccountError as exc:
            flash(str(exc), "error")
    return redirect(url_for("users_page"))


@app.post("/admin/users/<uid>/delete")
@admin_required
def users_delete(uid):
    check_csrf()
    if uid == current_user()["id"]:
        flash("No puedes eliminar tu propia cuenta.", "error")
    else:
        with db.connect() as conn:
            gone = accounts.get(conn, uid)
            if gone and accounts.delete(conn, uid):
                flash(f"Usuario «{gone['username']}» eliminado: ya no puede entrar.", "ok")
            else:
                flash("Ese usuario ya no existe.", "error")
    return redirect(url_for("users_page"))


# ------------------------------------------------------------------ programación ---

@app.get("/admin/schedule")
@admin_required
def schedule_page():
    with db.connect() as conn:
        error, slots, cfg = None, [], None
        try:
            cfg = schedule_store.load(conn)
            slots = schedule_store.list_slots(conn)
        except schedule.ScheduleError as exc:
            error = str(exc)
    return render_template("schedule.html", slots=slots, cfg=cfg, error=error, days=schedule.DAY_NAMES,
                           kinds=[(k, schedule.KIND_LABELS[k].capitalize()) for k in KINDS],
                           tolerance_range=(schedule.MIN_TOLERANCE, schedule.MAX_TOLERANCE))


@app.post("/admin/schedule/slots")
@admin_required
def schedule_add():
    check_csrf()
    with db.connect() as conn:
        try:
            schedule_store.add_slot(conn, request.form.get("day", ""), request.form.get("time", ""),
                                    request.form.get("kind", ""))
            flash("Hueco añadido. Solo cuenta a partir de ahora: no publica una hora que ya pasó hoy.", "ok")
        except schedule.ScheduleError as exc:
            flash(str(exc), "error")
    return redirect(url_for("schedule_page"))


@app.post("/admin/schedule/slots/<sid>/delete")
@admin_required
def schedule_delete(sid):
    check_csrf()
    with db.connect() as conn:
        removed = schedule_store.delete_slot(conn, sid)
    flash("Hueco eliminado." if removed else "Ese hueco ya no existe.", "ok" if removed else "error")
    return redirect(url_for("schedule_page"))


@app.post("/admin/schedule/settings")
@admin_required
def schedule_settings():
    check_csrf()
    with db.connect() as conn:
        try:
            schedule_store.save_settings(conn, request.form.get("tz", ""), request.form.get("tolerance", ""))
            flash("Ajustes guardados.", "ok")
        except schedule.ScheduleError as exc:
            flash(str(exc), "error")
    return redirect(url_for("schedule_page"))


# ----------------------------------------------------------------------- ajustes ---

@app.get("/admin/settings")
@admin_required
def settings_page():
    with db.connect() as conn:
        batch, tags = settings_store.get_batch(conn), settings_store.get_hashtags(conn)
    return render_template("settings.html", batch=batch, tags=tags, max_per_kind=settings_store.MAX_PER_KIND,
                           max_tags=settings_store.MAX_FIXED_TAGS,
                           kinds=[(k, schedule.KIND_LABELS[k].capitalize()) for k in KINDS])


@app.post("/admin/settings/batch")
@admin_required
def settings_batch():
    check_csrf()
    with db.connect() as conn:
        try:
            settings_store.save_batch(conn, request.form)
            flash("Tamaño de la tanda guardado. Se aplica a partir de la próxima tanda.", "ok")
        except settings_store.SettingsError as exc:
            flash(str(exc), "error")
    return redirect(url_for("settings_page"))


@app.post("/admin/settings/hashtags")
@admin_required
def settings_hashtags():
    check_csrf()
    with db.connect() as conn:
        try:
            settings_store.save_hashtags(conn, request.form.get("hashtags", ""))
            flash("Hashtags fijos guardados. Se añaden a los borradores nuevos (los que ya existen no cambian).", "ok")
        except settings_store.SettingsError as exc:
            flash(str(exc), "error")
    return redirect(url_for("settings_page"))


# ------------------------------------------------------------------------ URLs ---

@app.get("/admin/urls")
@admin_required
def urls_page():
    with db.connect() as conn:
        urls = urls_store.list_urls(conn)
    return render_template("urls.html", urls=urls)


@app.post("/admin/urls")
@admin_required
def urls_add():
    check_csrf()
    with db.connect() as conn:
        try:
            urls_store.add(conn, request.form.get("url", ""), current_user()["username"])
            flash("URL añadida.", "ok")
        except urls_store.UrlError as exc:
            flash(str(exc), "error")
    return redirect(url_for("urls_page"))


@app.post("/admin/urls/<uid>/update")
@admin_required
def urls_update(uid):
    check_csrf()
    with db.connect() as conn:
        try:
            urls_store.update(conn, uid, request.form.get("url", ""))
            flash("URL actualizada.", "ok")
        except urls_store.UrlError as exc:
            flash(str(exc), "error")
    return redirect(url_for("urls_page"))


@app.post("/admin/urls/<uid>/delete")
@admin_required
def urls_delete(uid):
    check_csrf()
    with db.connect() as conn:
        removed = urls_store.delete(conn, uid)
    flash("URL eliminada." if removed else "Esa URL ya no existe.", "ok" if removed else "error")
    return redirect(url_for("urls_page"))


# ------------------------------------------------------------------------ API ---

def _bad(message: str, code: int = 422):
    return jsonify(error=message), code


def _check_video(name: str, data: bytes, kind: str = "reel") -> str | None:
    """Motivo por el que el MP4 no vale para un Reel o una slide de carrusel (None si está bien)."""
    if len(data) > MAX_VIDEO_BYTES:
        return f"{name}: supera los {MAX_VIDEO_BYTES // 2**20} MB"
    info = video.mp4_info(data)
    if not info:
        return f"{name}: no es un MP4 válido (con la cabecera «moov»)"
    if not info["h264"]:
        return f"{name}: el vídeo debe ir en H.264"
    lo, hi = VIDEO_SECONDS
    if not lo <= info["seconds"] <= hi:
        return f"{name}: dura {info['seconds']:.1f} s; debe durar entre {lo:g} y 30 s"
    rmin, rmax = KIND_RULES[kind]["ratio"]
    ratio = info["width"] / info["height"]
    if not rmin - RATIO_TOL <= ratio <= rmax + RATIO_TOL:
        expected = "9:16 (1080x1920)" if kind == "reel" else "entre 4:5 y 1,91:1 (por ejemplo 1080x1350)"
        return f"{name}: proporción {info['width']}x{info['height']} no válida para {kind}; debe ser {expected}"
    return None


@app.post("/api/drafts")
@api_key_required
def api_create_draft():
    title = (request.form.get("title") or "").strip()
    caption = (request.form.get("caption") or "").strip()
    source_url = (request.form.get("source_url") or "").strip()[:300]
    kind = (request.form.get("kind") or "carrusel").strip()
    if kind not in KIND_RULES:
        return _bad(f"kind debe ser uno de: {', '.join(KINDS)}")
    rules = KIND_RULES[kind]
    try:
        hashtags = json.loads(request.form.get("hashtags") or "[]")
        slides_text = json.loads(request.form.get("slides_text") or "[]")
    except ValueError:
        return _bad("hashtags y slides_text deben ser JSON")
    if not isinstance(hashtags, list) or not isinstance(slides_text, list):
        return _bad("hashtags y slides_text deben ser listas")
    if not title or len(title) > 120:
        return _bad("title es obligatorio (máx. 120 caracteres)")
    if rules["caption"] and not caption:
        return _bad("caption es obligatorio")
    if not rules["caption"]:
        caption, hashtags = "", []  # las historias no llevan texto de publicación

    tags = []
    for h in hashtags:
        h = str(h).strip().lstrip("#")
        if not re.fullmatch(r"\w+", h):
            return _bad(f"hashtag no válido: {h!r}")
        if h.lower() not in [t.lower() for t in tags]:
            tags.append(h)
    if len(tags) > MAX_HASHTAGS:
        return _bad(f"demasiados hashtags ({len(tags)}); el máximo es {MAX_HASHTAGS}")
    if rules["caption"]:
        with db.connect() as conn:
            tags = settings_store.merge_hashtags(tags, settings_store.get_hashtags(conn))  # hashtags fijos
        if len(tags) > MAX_HASHTAGS:
            return _bad(f"demasiados hashtags con los fijos ({len(tags)}); el máximo es {MAX_HASHTAGS}")
    full = "" if kind == "historia" else build_caption(caption, tags)
    if len(full) > MAX_CAPTION:
        return _bad(f"caption demasiado largo ({len(full)} > {MAX_CAPTION})")

    files = request.files.getlist("slides")
    lo, hi = rules["count"]
    if not lo <= len(files) <= hi:
        what = "vídeo" if rules.get("video") else "imagen"
        return _bad(f"un {kind} lleva " + (f"{lo} {what}" if lo == hi == 1 else f"entre {lo} y {hi} imágenes")
                    + f" (recibidas: {len(files)})")
    images = []
    blobs = [(f.filename, f.read()) for f in files]
    # un carrusel puede llevar música: entonces todas sus slides son vídeos
    music = kind == "carrusel" and any(d[4:8] == b"ftyp" for _, d in blobs)
    if music and sum(len(d) for _, d in blobs) > MAX_VIDEO_BYTES:
        return _bad(f"los vídeos del carrusel suman más de {MAX_VIDEO_BYTES // 2**20} MB")
    for name, data in blobs:
        if rules.get("video") or music:
            problem = _check_video(name, data, kind)
            if problem:
                return _bad(problem)
            images.append(data)
            continue
        if not data.startswith(b"\xff\xd8\xff"):
            return _bad(f"{name}: no es un JPEG (Instagram solo acepta JPEG)")
        if len(data) > MAX_IMAGE_BYTES:
            return _bad(f"{name}: supera los 8 MB de Instagram")
        size = jpeg_size(data)
        if not size:
            return _bad(f"{name}: no se pudo leer el tamaño de la imagen")
        ratio, (rmin, rmax) = size[0] / size[1], rules["ratio"]
        if not rmin - RATIO_TOL <= ratio <= rmax + RATIO_TOL:
            expected = "9:16 (1080x1920)" if kind == "historia" else "entre 4:5 y 1,91:1 (por ejemplo 1080x1350)"
            return _bad(f"{name}: proporción {size[0]}x{size[1]} no válida para {kind}; debe ser {expected}")
        images.append(data)

    violations = guards.check(full, *[str(t) for t in slides_text])
    if violations:
        return _bad("contenido no permitido (CTA con enlace): " + "; ".join(violations))

    pid = uuid.uuid4().hex
    stamp = db.now()
    with db.connect() as conn:
        db.execute(conn, (
            "INSERT INTO posts (id, title, status, kind, caption, hashtags, slides_text, source_url, created_at, updated_at) "
            "VALUES (%s, %s, 'draft', %s, %s, %s, %s, %s, %s, %s)"),
            (pid, title, kind, caption, json.dumps(tags, ensure_ascii=False),
             json.dumps([str(t) for t in slides_text], ensure_ascii=False), source_url or None, stamp, stamp))
        try:
            for i, data in enumerate(images):
                db.execute(conn, "INSERT INTO images (post_id, position, data) VALUES (%s, %s, %s)", (pid, i, data))
        except Exception:
            db.execute(conn, "DELETE FROM posts WHERE id = %s", (pid,))
            raise
    return jsonify(id=pid, url=url_for("post_page", pid=pid, _external=True)), 201


@app.get("/api/posts")
@api_key_required
def api_list_posts():
    """Posts recientes (sin imágenes ni texto): sirve para no repetir temas al generar."""
    try:
        limit = max(1, min(int(request.args.get("limit", 30)), 100))
    except ValueError:
        return _bad("limit debe ser un número", 400)
    with db.connect() as conn:
        rows = db.query(conn, (
            "SELECT id, title, status, kind, source_url, created_at, published_at FROM posts "
            "ORDER BY created_at DESC LIMIT %s"), (limit,))
    return jsonify(rows)


@app.get("/api/urls")
@api_key_required
def api_urls():
    """URLs a promocionar (las del panel): de aquí las sortea la tanda semanal."""
    with db.connect() as conn:
        return jsonify([r["url"] for r in urls_store.list_urls(conn)])


@app.get("/api/settings")
@api_key_required
def api_settings():
    """Ajustes para la tanda semanal: borradores por tipo y hashtags fijos (el servidor los añade solo)."""
    with db.connect() as conn:
        return jsonify(batch=settings_store.get_batch(conn), hashtags=settings_store.get_hashtags(conn))


@app.get("/api/posts/<pid>")
@api_key_required
def api_post_status(pid):
    with db.connect() as conn:
        row = db.one(conn, "SELECT id, status, kind, permalink, error, approved_at, published_at FROM posts WHERE id = %s", (pid,))
    return (jsonify(row), 200) if row else (jsonify(error="no existe"), 404)


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=int(os.environ.get("PORT", 5000)))
