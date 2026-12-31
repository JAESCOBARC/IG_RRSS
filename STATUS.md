# STATUS — bitácora de la versión actual

**Versión:** 2 (aprobación + cola + tres tipos de contenido) · **Fecha:** 2026-09-20 · **Último commit:** `4ce02c3`
**Cuenta:** @trabajoenexcel · **Repo:** `JAESCOBARC/IG_RRSS` (público) · **App:** https://ig-rrss.onrender.com

Este archivo es el registro de lo que hay, lo que se ha comprobado de verdad y lo que no. Distingue
**verificado** (probado con evidencia) de **no verificado**. Para reglas de trabajo, ver [`CLAUDE.md`](CLAUDE.md);
para desplegar y operar, [`app/README.md`](app/README.md). No contiene secretos ni claves.

---

## 1. Qué es
Sistema que genera contenido de Instagram cada semana, lo deja como borrador en un panel web para que
lo apruebes tú, y lo publica solo en los huecos que definas. **Las imágenes no se guardan**: se borran
del servidor al publicar (o al rechazar) y del equipo al subirlas.

## 2. Piezas
| Pieza | Dónde vive | Notas |
|---|---|---|
| App de aprobación y publicación (Flask) | Render, plan gratuito (`app/`, `render.yaml`) | Un solo worker; despliegue **manual** (ver §7) |
| Base de datos (borradores, imágenes temporales, token renovado) | Neon (Postgres) | Tablas `posts`, `images`, `kv`, `users`, `schedule_slots`; las migraciones (`kind`, `approved_by`) se aplican al arrancar |
| Programador (fiable) | cron externo (cron-job.org, cada 10 min) → `/api/cron/tick` directo | El cron de GitHub Actions se retrasaba horas (ver §7 histórico); esta es la vía primaria desde el 22 sep. Cuenta y job del usuario, fuera del repo |
| Programador (respaldo + pruebas) | GitHub Actions, `.github/workflows/tick.yml` (cron desplazado a `:12`/`:42`) | Secrets `APP_URL` y `APP_API_KEY`; sigue siendo el que usa el usuario para «forzar» y el que avisa por correo si falla una publicación |
| Generación semanal | Rutina de Claude en la nube (lunes 08:02 Madrid) | Sin conectores; entorno «Default» con `IG_APP_URL` + credencial de API |
| Generador de imágenes y reglas de copy | `.claude/skills/carruseles-app/` | Pillow, fuente Inter Tight incluida; estilo «dark editorial» (negro, verde tinta y lima; ver `references/style-guide.md`) |
| Subida de borradores desde Claude | `scripts/upload_draft.py`, `scripts/pick_urls.py` | Se ejecutan desde local o desde la rutina |
| URLs a promocionar | Panel → URLs (base de datos, tabla `source_urls`) | Se siembran de `app/url.txt` la primera vez; Claude las lee por `GET /api/urls` (`scripts/pick_urls.py`, con respaldo en `app/url.txt`) |
| Horarios | Panel → Programación (base de datos) | `app/schedule.txt` solo es la programación inicial (se copia una vez) |
| Publicación inmediata | Botón «Publicar ahora» en cada post en borrador o en cola | Con casilla de confirmación; no gasta hueco; un fallido no se puede publicar así |
| Usuarios | Panel → Usuarios (base de datos) | Roles `admin` y `editor`; cuenta integrada `admin` = `ADMIN_PASSWORD` |

## 3. Tipos de contenido
| Tipo | Imágenes | Proporción | Texto de publicación | Contenido |
|---|---|---|---|---|
| `carrusel` | 2–10 (skill: 3–5) | 4:5 a 1,91:1 (1080×1350) | caption + hashtags | Servicios, sobre una URL de la lista del panel |
| `publicacion` | 1 | 4:5 a 1,91:1 (1080×1350) | caption + hashtags | Truco o dato útil de Excel, con la web |
| `historia` | 1 | 9:16 (1080×1920) | **ninguno** (la API no lo admite) | Promoción breve de una URL; se ve 24 h |
| `reel` | 1 **vídeo** MP4 H.264, 3–30 s, ≤ 40 MB | 9:16 (1080×1920) | caption + hashtags | Animación de 2–8 escenas (`reel_gen.py`) con música original sintetizada (libre de derechos); dolor → solución → CTA |

La app valida el tipo, el nº de imágenes (o el vídeo: formato, códec, duración y proporción, leyendo la cabecera MP4 sin ffmpeg) al subir el borrador.

## 4. Programación inicial (`app/schedule.txt`, editable desde el panel)
Se copia a la base de datos al primer arranque; desde entonces se cambia en el panel. Zona `Europe/Madrid` (cambio verano/invierno automático), tolerancia 120 min.
- Martes **15:30** → `carrusel`
- Jueves **19:00** → `publicacion` y `historia` (salen juntas)

Reglas: un post por hueco y tipo (el aprobado más antiguo de ese tipo); si a esa hora no hay ninguno
aprobado, el hueco **se pierde**; el aviso de GitHub llega cada 30 min, así que un post puede salir
hasta ~30 min tarde. Aprobar = ponerlo en cola; **Claude nunca aprueba ni publica**.

## 5. Reglas de negocio y seguridad
- **CTA prohibido** en slides y captions: «Comenta X y te dejo el link», «link en la bio/descripción», «por DM».
  El CTA nombra la web con una acción concreta. Lo aplican la skill **y** el servidor (`app/guards.py`), al subir y al aprobar.
- **Sin imágenes almacenadas**: fuera de git (repo público), borradas del servidor tras publicar/rechazar y del equipo tras subir.
- **Sin secretos en el repo**: variables de Render, `.env` local (ignorado) y «credencial de API» del entorno de la rutina.
- Las imágenes solo son públicas mientras el post está en «Publicando» (Instagram las descarga entonces).
- Un post `failed` no se reintenta a ciegas (podría haberse publicado).
- Panel con usuarios (contraseñas cifradas con hash), sesión con cookie firmada, protección CSRF y límite de intentos de login por IP; la API exige clave.
- Roles: `editor` aprueba/rechaza; `admin` además gestiona usuarios y programación. El acceso se comprueba en cada petición: borrar un usuario corta su sesión al instante.

## 6. Verificado (con evidencia)
**Pruebas automáticas:** 72 pruebas (`cd app && python -m unittest`) con SQLite e Instagram simulado: seguridad, restricción de CTA,
cola FIFO por tipo, un post por hueco, varios tipos en el mismo hueco, horario de verano/invierno, huecos perdidos, tolerancia,
borrado de imágenes, ocultación de credenciales en errores, renovación de token y migración de una base sin la columna `kind`; usuarios (alta, baja con corte de sesión al instante, roles, contraseñas) y programación editable (alta/baja de huecos, validaciones, huecos nuevos sin efecto retroactivo, zona y tolerancia).

**En producción (Render + Neon + GitHub + Instagram real):**
- App en línea: `/healthz` 200, login carga, la API rechaza con 401 sin clave.
- Rutina en la nube → app: genera y sube borradores sin exponer la clave (credencial de API); probado con carruseles y con los tres tipos.
- Programador de GitHub → app: responde `idle` fuera de hueco; con «forzar» publica y el workflow espera al resultado y falla con aviso si algo va mal.
- **Publicaciones reales:** un carrusel (publicado y enlace verificado), y una **historia** (publicada por la API, enlace responde 200).
- **Primer hueco real (martes 15:30):** el carrusel aprobado estaba correctamente en cola, pero el cron de GitHub Actions no disparó ningún tick entre las 12:17 y las 14:34 UTC (más de 2 h, cuando debería avisar cada 30 min) — el hueco (13:30–15:30 UTC con 120 min de tolerancia) casi se pierde por el retraso. Un `workflow_dispatch` manual sin `forzar` (mismo comportamiento que el cron, solo comprobó el hueco vigente) publicó correctamente: https://www.instagram.com/p/Ddl9iQGm_Fm/
- **Cron externo (cron-job.org) como vía primaria:** configurado el mismo día tras el incidente anterior — job «IG-RRSS», `POST /api/cron/tick` con cabecera `Authorization`, cada 10 min, timeout 60 s. «Realizar ejecución de prueba» dio `200 OK` con `Content-Type: application/json` (la primera prueba dio "salida demasiado grande" por probar antes de guardar la cabecera; con la cabecera guardada, correcto).
- Fallo controlado: con un `IG_USER_ID` incorrecto Meta devolvió 400; la app lo marcó `failed`, ocultó las credenciales, conservó las imágenes y no publicó nada. Tras corregir Render, publicó bien.
- Migración de la base de datos (`kind`): aplicada al arrancar la versión nueva (si fallara, el despliegue no habría quedado en línea).
- Borrado de imágenes tras publicar: comprobado (404 en `/media/...`; el panel indica «las imágenes se borraron»).

## 7. No verificado / pendiente
| Punto | Estado |
|---|---|
| Publicación real de una **publicación de una imagen** | Sin probar en Instagram (mismo código que un carrusel simple, validada en local) |
| Jueves 19:00 (publicación + historia juntas) | Sin observar todavía |
| **Reels** (versión 5) | Solo probados en local: 93 pruebas en verde (validación del MP4, `media_type=REELS` simulado, borrado tras publicar) y un vídeo real generado y comprobado (H.264 + AAC, 1080×1920). **Nunca publicado en Instagram**: queda por comprobar que la API acepta el vídeo servido por Render (`video_url`, sin cabecera Range), cuánto tarda en procesarlo y cómo se ve en el móvil. Probar con «Publicar ahora» sobre un Reel de prueba |
| Hueco del Reel (sábado 12:00) | Solo está en `schedule.txt` (siembra de bases nuevas). En la base de datos actual **hay que crearlo a mano en el panel → Programación** (tipo «reel») |
| La rutina de la nube puede **generar vídeo** | Sin comprobar: su entorno necesita `pip install -r requirements.txt` (imageio-ffmpeg trae su propio ffmpeg) y tarda ~1–2 min por Reel |
| Neon (0,5 GB) con vídeos | Un Reel pesa ~1–8 MB y se borra al publicar o rechazar; sin medir con vídeos largos de verdad |
| Aspecto de la **historia en el móvil** (márgenes de seguridad de 250 px) | Sin ver; comprobarlo abriendo la historia publicada |
| **cron-job.org como único punto de fallo de la vía primaria** | Si su cuenta o el job se deshabilitan (p. ej. demasiados fallos) y nadie se entera, se vuelve a depender del cron de GitHub (lento) hasta el aviso rojo del panel a las 2 h. Mitigado en parte: notificaciones de fallo activadas en el job; sin probar el aviso real |
| **Dominios de trabajoenexcel.com bloqueados** en el entorno de la rutina (`EGRESS_BLOCKED`) | Abierto: la rutina no puede leer las páginas y usa los ángulos de `urls.md` (solo 3 de las 7 URLs) |
| **Render no despliega solo** al hacer commit (Auto-Deploy en «On Commit» pero no se dispara) | Abierto: hay que pulsar *Manual Deploy*. Opción: usar el *Deploy Hook* desde un workflow |
| **Token de Instagram** filtrado en el historial público (commit `7dc2497`, por unos secrets cruzados) | Abierto por decisión del usuario; la solución limpia es revocarlo y generar otro |
| PAT de GitHub «IG_RRSS refresh» (sin caducidad) creado para el sistema antiguo | Borrado el secret `GH_PAT`, pero **no verificado** que se haya borrado el token en sí |
| Migración de Postgres probada solo por arranque | Sin consulta directa a Neon; en local se probó con SQLite |
| Límites de los planes gratuitos | Render gratuito: se duerme (~1 min de despertar) y su documentación desaconseja producción; Neon: sin comprobar cuotas |
| GitHub desactiva workflows programados tras 60 días sin actividad | El workflow intenta reactivarse solo; sin verificar |
| **Usuarios y programación editable** (versión 3) | Solo probados en local (SQLite). Sin desplegar ni probar en Render/Neon (Postgres): tras desplegar, comprobar que crea las tablas, que siembra la programación y que el primer hueco real publica |
| **Ajustes** (tanda por tipo y hashtags fijos) | Solo probados en local: 101 pruebas en verde. Sin desplegar ni ver en Render/Neon (como Render no despliega solo, hace falta *Manual Deploy*). Comprobar: que la pestaña Ajustes carga, que un borrador nuevo lleva los hashtags fijos y que la rutina del lunes lee `--settings` (su entorno necesita acceso a `/api/settings`) |
| ~~URLs editables y «Publicar ahora»~~ (versión 4) | **Verificado en producción** (Render/Neon) por el usuario: el panel de URLs y «Publicar ahora» funcionan |
| Repo dentro de OneDrive | Riesgo de conflictos de sincronización con `.git`; recomendado moverlo fuera |

## 8. Decisiones de diseño (y por qué)
1. **Imágenes fuera de git**: el repo es público y git conservaría los JPG en el historial aunque se borren → la app sirve y borra las imágenes.
2. **La app publica** (no GitHub Actions): así el borrado es real y no hace falta el repo público para servir imágenes a Instagram.
3. **Aprobar = cola, no publicar al instante**: un post por hueco y tipo, con los huecos definidos en el panel.
4. **Cola por tipo, con huecos que pueden compartir hora**: permite publicación e historia juntas el jueves.
5. **Token en Neon, renovado por la app** (cada 20 días al iniciar sesión o publicar); el de Render solo es el inicial.
6. **Clave de la rutina como «credencial de API»**, no como variable de entorno (las variables las ve cualquiera que use el entorno).
7. **Neon + Render gratuitos** para empezar; Vercel descartado (plan gratuito solo no comercial y exigía reescribir la publicación en segundo plano).
8. **Un carrusel, una publicación y una historia por semana**; los tres se generan el lunes, sortean URLs con un script y no repiten temas recientes.

## 9. Incidentes y lecciones
- Los secrets `IG_ACCESS_TOKEN` e `IG_USER_ID` se guardaron cruzados; el error de la API con el token dentro se escribió en un `meta.yaml` público. Lección: los errores se redactan en la app (`redact`) y se revisan antes de subir.
- `git add -A` subió por error `.claude/settings.json` (permisos locales). Sacado del repo y añadido a `.gitignore`.
- El auto-despliegue de Render no se dispara; se detectó porque la versión en línea no cambiaba (se comprobó con un archivo estático público).
- El mismo `IG_USER_ID` mal copiado en Render hizo fallar la primera publicación real: de ahí el aviso de mirar el perfil antes de reintentar.
- La tanda semanal del 2026-09-22 dio un atajo de Excel en inglés (Ctrl+E para Relleno rápido) en vez del de la versión en español (Ctrl+Mayús+E); el usuario lo corrigió tras verlo en el panel. Lección: los atajos con Ctrl+letra no siempre coinciden entre idiomas; ahora se verifican contra `.claude/skills/carruseles-app/references/trucos-excel.md` antes de darlos por buenos.

## 10. Operación (semana tipo)
1. **Lunes ~08:02 (Madrid):** la rutina sube 4 borradores (carrusel, publicación, historia, reel). Recibes el resumen con los enlaces.
2. **Antes del martes 15:30 / jueves 19:00:** revisas en el panel y aprobáis. Lo no aprobado a tiempo espera al siguiente hueco de su tipo.
3. **En cada hueco:** la app publica y borra las imágenes. Si algo falla, el workflow termina en rojo (correo de GitHub) y el panel muestra el error.
4. **Pruebas manuales:** GitHub → Actions → «Programador de publicaciones» → *Run workflow* (`forzar` y `tipo`). Publica ya y de verdad.

## 11. Registro de cambios
| Commit | Cambio |
|---|---|
| `08c90c8`…`d05e397` | Sistema inicial: publicación desde GitHub Actions sobre una carpeta `queue/` (ya retirado) |
| `136860e` | Workflow mensual de renovación del token (ya retirado) |
| `a0d5306` | App de aprobación, cola, programador y skill de carruseles |
| `1ba4d5c` | El programador se salta el aviso mientras no tiene sus secrets |
| `252aee4` | Modo «tanda semanal» y listado de posts recientes (para no repetir temas) |
| `ec4232a` | URLs de la tanda sorteadas al azar desde `url.txt` |
| `2522397` | La rutina usa una credencial de API en lugar de la clave como variable |
| `43bc838` | Retirado el sistema antiguo (`queue/`, `publish.py`, workflows viejos) |
| `0863b58` | `.claude/settings.json` deja de versionarse |
| `4ce02c3` | **Tres tipos** (carrusel, publicación, historia), horarios por tipo, generador `--format`, migración de la BD |
| (versión 5) | **Reels**: nuevo tipo `reel` (vídeo animado ≤ 30 s con música original sintetizada), `reel_gen.py`, validación de MP4, publicación `REELS`, tanda semanal de 4. Sin commit todavía |
| `c4dcd6a` | `tick.yml` pasa a respaldo (cron desplazado a `:12`/`:42`); cron-job.org (10 min) documentado como vía primaria tras el retraso de horas del cron de GitHub el 22 sep |
| `2627689` | **Rediseño visual**: estilo oscuro con acento lima (`#D4FF3F`), Inter Tight Black, botones en píldora. Carrusel negro/verde tinta, publicación negra, historia lima. Verificado por el usuario: la rutina de la nube, con la red permitida para trabajoenexcel.com, lee las páginas y genera la tanda con el diseño nuevo; los borradores se ven bien en el panel |
| `f4d6f80` | Regla de ortografía y mayúsculas en la skill, panel **URLs** editable (`/api/urls`) y botón **Publicar ahora** |
| `f90f05e` | La historia vuelve a fondo lima con letra negra (se probó verde tinta y se descartó) |
| `5eafd48` | **Ajustes** en el panel (solo admin): borradores por tipo en la tanda (0–10, por defecto 1) y hashtags fijos (máx. 15, los añade el servidor a carrusel, publicación y reel; no a historias). `GET /api/settings`, `upload_draft.py --settings` y skill actualizada |
| 2026-12-31 | **Reel demo**: `reel_gen.py` admite escenas `sheet` (hoja de Excel animada), ejemplo en `references/reel-demo.json`; la tanda semanal genera los Reels en ese formato. Motivo: ~25 publicaciones de feed (29 sep – 29 dic) sumaban 1 «me gusta» y solo 1 Reel. Muestra generada en local; **sin publicar**. Pendiente del usuario: hueco(s) de Reel en Programación y nº de Reels en Ajustes |
| 2026-12-31 | **Carruseles con música**: cada slide se genera como MP4 de 8 s con un tramo de una pista original (5 pistas, también en Reels); la app los valida, muestra y publica como carrusel de vídeos. Corregido: la CSP del panel no permitía reproducir vídeo (`media-src`) y ahora admite tramos (Safari/iOS). Probado solo en local con Instagram simulado; **requiere Manual Deploy** y una prueba real con «Publicar ahora» |
| 2026-12-31 | **Botón «Generar tanda»** (solo admin): dispara la rutina por su trigger «API» (`app/routine.py`; `ROUTINE_FIRE_URL` y `ROUTINE_TOKEN` en Render; pausa de 30 min). Probado solo con la API simulada; falta crear el trigger, desplegar y probarlo |
