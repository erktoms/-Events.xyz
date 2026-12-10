# Events.xyz Discord bot. Secrets are read only from environment variables.
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands, tasks

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("events_xyz")

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
SHEETS_URL = os.getenv("SHEETS_API_URL", "").strip()
SHEETS_SECRET = os.getenv("SHEETS_API_SECRET", "").strip()
TEST_GUILD_ID = int(os.getenv("TEST_GUILD_ID", "0") or 0)

if not all((TOKEN, SHEETS_URL, SHEETS_SECRET)):
    raise RuntimeError(
        "Configura DISCORD_TOKEN, SHEETS_API_URL y SHEETS_API_SECRET"
    )

CATEGORY = "🏁 Eventos 🏁"
INFO = "⚠️ Info Importante"
ADMIN = "⚙️ Administrar Eventos"
SIGNUPS = "✏️ Inscripciones"
ADMIN_ROLE = "Admin Eventos"
RESCUE_ROLE_PREFIX = "Rescate Resultados"

LANG_COLUMNS = {
    "es": "modalidad_es",
    "en": "modalidad_en",
    "ru": "modalidad_ru",
    "pt_br": "modalidad_pt_br",
    "ro": "modalidad_ro",
}

LANGUAGE_CHOICES = [
    ("Español", "es"),
    ("English", "en"),
    ("Русский", "ru"),
    ("Português (Brasil)", "pt_br"),
    ("Română", "ro"),
]

session = None
translation_cache = {}
server_cache = {}
user_preferences_cache = {}
legacy_language_cache = {}
CACHE_SECONDS = 300


class EventsBot(commands.Bot):
    async def setup_hook(self):
        global session
        session = aiohttp.ClientSession()

        self.add_view(SignupView())
        self.add_view(InviteView())
        self.add_view(EventManageView())
        self.add_view(RescueOfferView())

        try:
            # Prepara hojas y agrega encabezados nuevos al final antes de validar.
            await api("setup")
            await api("health")
            log.info("Apps Script disponible")
        except Exception:
            log.exception("No se pudo verificar Apps Script")

        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

        if not lifecycle_loop.is_running():
            lifecycle_loop.start()

    async def close(self):
        if lifecycle_loop.is_running():
            lifecycle_loop.cancel()
        if session and not session.closed:
            await session.close()
        await super().close()


intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = EventsBot(
    command_prefix="!",
    intents=intents,
)


# ---------------------------------------------------------------------------
# API & Cachés
# ---------------------------------------------------------------------------

async def api(action, **payload):
    async with session.post(
        SHEETS_URL,
        json={"token": SHEETS_SECRET, "action": action, **payload},
        timeout=25,
    ) as response:
        data = await response.json(content_type=None)

        if response.status >= 400 or not data.get("ok"):
            raise RuntimeError(data.get("error", f"HTTP {response.status}"))

        return data.get("data")


async def config(guild_id):
    if not guild_id:
        return None
    now = asyncio.get_running_loop().time()
    cache_key = str(guild_id)
    cached = server_cache.get(cache_key)

    if cached and cached[0] > now:
        return cached[1]

    result = await api("get_server", id_servidor=cache_key)
    server_cache[cache_key] = (now + 60, result)
    return result


def normalized_channel_name(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


async def is_admin_channel_id(guild_id, channel_id, channel_name=""):
    try:
        cfg = await config(guild_id)
        configured_id = (cfg or {}).get("id_canal_admin_eventos") or (cfg or {}).get("id_canal_admin")
        if configured_id and str(configured_id) == str(channel_id):
            return True
    except Exception:
        log.exception("No se pudo leer el canal Administrar Eventos desde la Sheet")
    return normalized_channel_name(channel_name) == normalized_channel_name(ADMIN)


async def is_admin_channel(interaction):
    return await is_admin_channel_id(
        interaction.guild_id,
        interaction.channel_id,
        getattr(interaction.channel, "name", ""),
    )


def language_code(value):
    value = str(value or "es").lower().replace("-", "_")
    return value if value in ("es", "en", "ru", "pt_br", "ro") else "es"


async def user_preferences(user_id):
    """Lee idioma y zona horaria con una sola llamada y caché por usuario."""
    uid = str(user_id)
    now = asyncio.get_running_loop().time()
    cached = user_preferences_cache.get(uid)
    if cached and cached[0] > now:
        return cached[1]
    try:
        result = await api("get_user_preferences", id_usuario_discord=uid)
        result = result or {}
    except Exception:
        log.exception("No se pudieron leer las preferencias del usuario %s", uid)
        result = {}
    user_preferences_cache[uid] = (now + CACHE_SECONDS, result)
    return result


async def user_language(guild_id, user_id=None, locale=None):
    """Usa idioma individual, luego locale de Discord y finalmente el del servidor."""
    if user_id:
        uid = str(user_id)
        preferences = await user_preferences(uid)
        if preferences.get("idioma_preferido"):
            return language_code(preferences["idioma_preferido"])

        # Migra de forma transparente el idioma guardado por la versión anterior
        # dentro de Premios_Sanciones, sin dejarlo como almacenamiento principal.
        now = asyncio.get_running_loop().time()
        if legacy_language_cache.get(uid, 0) <= now:
            legacy_language_cache[uid] = now + CACHE_SECONDS
            try:
                legacy = await api(
                    "list_records",
                    filters={"tipo_registro": "idioma_usuario", "id_usuario_discord": uid},
                )
                old = next((r for r in (legacy or []) if str(r.get("estado")) == "activo"), None)
                if old and old.get("valor_premio"):
                    lang = language_code(old["valor_premio"])
                    await api("upsert_user_preferences", preferences={
                        "id_usuario_discord": uid,
                        "idioma_preferido": lang,
                    })
                    user_preferences_cache[uid] = (now + CACHE_SECONDS, {
                        **preferences, "idioma_preferido": lang,
                    })
                    return lang
            except Exception:
                log.debug("No se pudo migrar idioma anterior de %s", uid)

    if locale:
        loc = str(locale).lower().replace("-", "_")
        if loc.startswith("es"):
            return "es"
        if loc.startswith("en"):
            return "en"
        if loc.startswith("ru"):
            return "ru"
        if loc.startswith("pt"):
            return "pt_br"
        if loc.startswith("ro"):
            return "ro"

    server_cfg = await config(guild_id) if guild_id else None
    return language_code((server_cfg or {}).get("idioma"))


async def user_timezone(guild_id, user_id):
    """La zona individual prevalece; la zona del servidor funciona como valor inicial."""
    preferences = await user_preferences(user_id)
    if preferences.get("zona_horaria"):
        return preferences["zona_horaria"]
    server_cfg = await config(guild_id) if guild_id else None
    return (server_cfg or {}).get("zona_horaria") or "UTC"


class DefaultFormat(dict):
    def __missing__(self, key):
        return "{" + key + "}"


async def tr(guild_id, key, fallback=None, *, user_id=None, locale=None, lang=None, **variables):
    """Obtiene un texto traducido según idioma explícito, individual del usuario o servidor."""
    language = language_code(lang) if lang else await user_language(guild_id, user_id=user_id, locale=locale)

    now = asyncio.get_running_loop().time()
    cached = translation_cache.get(language)

    if not cached or cached[0] <= now:
        try:
            rows = await api("list_translations")
            texts = {}
            for row in rows or []:
                value = row.get(language) or row.get("es")
                if row.get("clave") and value:
                    texts[str(row["clave"])] = str(value)
            translation_cache[language] = (now + CACHE_SECONDS, texts)
            cached = translation_cache[language]
        except Exception:
            log.exception("No se pudo leer la hoja Traducciones")
            cached = (now + 30, {})
            translation_cache[language] = cached

    value = cached[1].get(key) or fallback or key
    try:
        return value.format_map(DefaultFormat(variables))
    except (ValueError, KeyError):
        return value


async def catalog(guild_id=None, user_id=None, locale=None, **filters):
    """Lee el catálogo editable de Parametros con modalidad localizada y mapa concatenado con el juego."""
    rows = await api("list_maps", **filters)
    language = await user_language(guild_id, user_id=user_id, locale=locale)
    column = LANG_COLUMNS.get(language, "modalidad_es")

    for row in rows:
        mod_label = str(row.get(column) or row.get("modalidad_es") or "").strip()
        game_label = str(row.get("juego") or "").strip()
        map_label = str(row.get("mapa") or "").strip()
        row["_modalidad_visible"] = mod_label
        row["_mapa_con_juego"] = f"{map_label} ({game_label})" if game_label else map_label

    return rows


# ---------------------------------------------------------------------------
# Utilidades de fechas, zonas horarias, permisos y formatos
# ---------------------------------------------------------------------------

def resolve_timezone(raw_tz):
    """Normaliza entrada de zona horaria (ej. UTC-3, America/Santiago, Chile, etc.)."""
    text = str(raw_tz or "").strip()
    if not text:
        return None
    try:
        ZoneInfo(text)
        return text
    except ZoneInfoNotFoundError:
        pass

    lower = text.casefold()
    # Permitir formato UTC+X / UTC-X / GMT+X / GMT-X
    m = re.fullmatch(r"(?:utc|gmt)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", lower)
    if m:
        sign = -1 if m.group(1) == "+" else 1  # Etc/GMT invierte signo
        hours = int(m.group(2))
        mins = int(m.group(3) or 0)
        if mins == 0 and 0 <= hours <= 14:
            if hours == 0:
                return "UTC"
            candidate = f"Etc/GMT{sign * hours:+d}"
            try:
                ZoneInfo(candidate)
                return candidate
            except ZoneInfoNotFoundError:
                pass

    # Buscar coincidencia exacta o parcial insensible a mayúsculas
    zones = sorted(available_timezones())
    exact = next((z for z in zones if z.casefold() == lower), None)
    if exact:
        return exact
    partial = [z for z in zones if lower in z.casefold()]
    if len(partial) == 1:
        return partial[0]
    return None


def parse_user_datetime(raw_value, tz_name):
    """Acepta AAAA-MM-DD HH:MM o ISO 8601 y lo convierte a datetime con zona."""
    text = str(raw_value or "").strip()
    if not text:
        raise ValueError("Fecha vacía")
    tz = ZoneInfo(tz_name or "UTC")
    normalized = text.replace("T", " ").replace("/", "-")
    if normalized.endswith("Z"):
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.astimezone(tz)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        dt = datetime.strptime(normalized, "%Y-%m-%d %H:%M")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


async def is_event_admin(interaction, silent=False):
    guild = interaction.guild
    if not guild or not isinstance(interaction.user, discord.Member):
        return False

    role = discord.utils.get(guild.roles, name=ADMIN_ROLE)
    allowed = (role in interaction.user.roles) if role else False

    # También permitir usuarios con permiso temporal de rescate activo en el servidor
    if not allowed:
        rescue_role = discord.utils.find(
            lambda r: r.name.startswith(RESCUE_ROLE_PREFIX),
            interaction.user.roles,
        )
        if rescue_role:
            allowed = True

    if not allowed and not silent:
        await interaction.response.send_message(
            await tr(
                interaction.guild_id,
                "admin.role.required",
                "Necesitas el rol **Admin Eventos**.",
                user_id=interaction.user.id,
                locale=interaction.locale,
            ),
            ephemeral=True,
        )
    return allowed


async def check_server_sanction(guild_id):
    """Devuelve el registro de sanción activa si el servidor está sancionado."""
    records = await api(
        "list_records",
        filters={"tipo_registro": "sancion", "id_servidor": str(guild_id), "estado": "activa"},
    )
    now = datetime.now(ZoneInfo("UTC"))
    for rec in records or []:
        fin = parse_iso(rec.get("fecha_hora_fin_sancion"))
        if fin and fin > now:
            return rec
        if fin and fin <= now:
            await api(
                "upsert_record",
                record={**rec, "estado": "cumplida"},
            )
    return None


def event_id(message):
    for embed in message.embeds if message else []:
        footer = embed.footer.text or ""
        if "event_id:" in footer:
            part = footer.split("event_id:", 1)[1].strip()
            return part.split()[0].strip()
    return None


def is_drift_mode(modality_text):
    return "drift" in str(modality_text or "").casefold()


def format_result_value(row, drift=False):
    status = str(row.get("estatus") or "")
    if status != "Conforme":
        return status or "Pendiente"
    if drift or (row.get("puntaje_drift") not in ("", None)):
        pts = int(float(row.get("puntaje_drift") or 0))
        return f"{pts:,}".replace(",", ".") + " pts"
    mins = int(float(row.get("minutos") or 0))
    secs = int(float(row.get("segundos") or 0))
    cents = int(float(row.get("centesimas") or 0))
    return f"{mins:02d}:{secs:02d}.{cents:02d}"


def result_sort_key(row, drift=False):
    status = str(row.get("estatus") or "")
    if status != "Conforme":
        order = {"Descalificado": 1, "No asistió": 2}.get(status, 3)
        return (1, order, 0, str(row.get("nombre_usuario_juego") or ""))
    if drift or (row.get("puntaje_drift") not in ("", None)):
        pts = float(row.get("puntaje_drift") or 0)
        return (0, -pts, 0, str(row.get("nombre_usuario_juego") or ""))
    mins = float(row.get("minutos") or 0)
    secs = float(row.get("segundos") or 0)
    cents = float(row.get("centesimas") or 0)
    total_cs = round((mins * 60 + secs) * 100 + cents)
    return (0, total_cs, 0, str(row.get("nombre_usuario_juego") or ""))


def compute_standings(rows, drift=False):
    """Calcula puestos por carrera y ranking general agregado."""
    by_race = {}
    participants = {}

    for r in rows:
        uid = str(r.get("id_usuario_discord") or "")
        if not uid:
            continue
        participants[uid] = {
            "id_usuario_discord": uid,
            "nombre_usuario_juego": r.get("nombre_usuario_juego") or uid,
            "id_servidor_participante": str(r.get("id_servidor_participante") or ""),
            "nombre_servidor": r.get("nombre_servidor") or "",
        }
        race_num = int(float(r.get("numero_carrera") or 0))
        if race_num >= 1:
            by_race.setdefault(race_num, []).append(r)

    race_rankings = {}
    for race_num, race_rows in sorted(by_race.items()):
        ordered = sorted(race_rows, key=lambda x: result_sort_key(x, drift=drift))
        pos = 1
        for item in ordered:
            if item.get("estatus") == "Conforme":
                item["puesto_carrera"] = pos
                pos += 1
            else:
                item["puesto_carrera"] = ""
        race_rankings[race_num] = ordered

    # Ranking general: suma de tiempos / puntos en carreras disputadas
    general_list = []
    for uid, pinfo in participants.items():
        user_races = [
            r for r in rows
            if str(r.get("id_usuario_discord")) == uid and int(float(r.get("numero_carrera") or 0)) >= 1
        ]
        if not user_races:
            general_list.append({**pinfo, "estatus": "Inscrito", "total_val": None, "races_ok": 0})
            continue

        ok_races = [r for r in user_races if r.get("estatus") == "Conforme"]
        if not ok_races:
            last_status = user_races[-1].get("estatus") or "No asistió"
            general_list.append({**pinfo, "estatus": last_status, "total_val": None, "races_ok": 0})
            continue

        if drift:
            total_pts = sum(int(float(r.get("puntaje_drift") or 0)) for r in ok_races)
            general_list.append({
                **pinfo,
                "estatus": "Conforme",
                "puntaje_drift": total_pts,
                "total_val": -total_pts,
                "races_ok": len(ok_races),
            })
        else:
            total_cs = sum(
                round((float(r.get("minutos") or 0) * 60 + float(r.get("segundos") or 0)) * 100 + float(r.get("centesimas") or 0))
                for r in ok_races
            )
            mins = total_cs // 6000
            rem = total_cs % 6000
            secs = rem // 100
            cents = rem % 100
            general_list.append({
                **pinfo,
                "estatus": "Conforme",
                "minutos": mins,
                "segundos": secs,
                "centesimas": cents,
                "total_val": total_cs,
                "races_ok": len(ok_races),
            })

    general_list.sort(
        key=lambda x: (
            0 if x["estatus"] == "Conforme" else 1,
            -x["races_ok"] if x["estatus"] == "Conforme" else 0,
            x["total_val"] if x["total_val"] is not None else 0,
            x["nombre_usuario_juego"],
        )
    )
    pos = 1
    for item in general_list:
        if item["estatus"] == "Conforme":
            item["puesto_general"] = pos
            pos += 1
        else:
            item["puesto_general"] = ""

    return race_rankings, general_list


# ---------------------------------------------------------------------------
# Embeds y publicación de eventos
# ---------------------------------------------------------------------------

async def embed_event(event, guild_id, updated_banner=False):
    internal = event.get("tipo_evento") == "interno"
    embed = discord.Embed(
        title=event.get("nombre_evento", "Evento"),
        color=0xD62828,
    )

    type_key = "event.type.internal" if internal else "event.type.clans"
    type_fallback = "Evento Interno" if internal else "Evento Entre Clanes"
    type_label = await tr(guild_id, type_key, type_fallback)
    if updated_banner:
        type_label = f"Actualización de {type_label}"
    embed.set_author(name=type_label)

    modality = event.get("modalidad", "—")
    game_name = str(event.get("juego") or "").strip()
    map_name = str(event.get("mapa") or "—").strip()
    map_display = f"{map_name} ({game_name})" if game_name and f"({game_name})" not in map_name else map_name

    if game_name and map_name != "—":
        try:
            rows = await api("list_maps", juego=game_name)
            server_cfg = await config(guild_id)
            lang = language_code((server_cfg or {}).get("idioma"))
            col = LANG_COLUMNS.get(lang, "modalidad_es")
            match = next(
                (r for r in rows if str(r.get("mapa")) == map_name),
                None,
            )
            if match:
                modality = match.get(col) or match.get("modalidad_es") or modality
        except Exception:
            log.debug("No se pudo traducir modalidad del embed")

    if not internal:
        clan_template = await tr(
            guild_id,
            "event.clan_prefix",
            "Clan {nombre_clan}",
            nombre_clan=event.get("nombre_servidor_creador", "—"),
        )
        embed.add_field(
            name=await tr(guild_id, "event.field.management", "Gestión de evento"),
            value=clan_template,
            inline=False,
        )

    embed.add_field(
        name=await tr(guild_id, "event.field.mode", "Modalidad"),
        value=modality,
    )
    embed.add_field(
        name=await tr(guild_id, "event.field.map", "Mapa"),
        value=map_display,
    )
    embed.add_field(
        name=await tr(guild_id, "event.field.laps", "Cantidad de vueltas"),
        value=str(
            event.get("cantidad_vueltas")
            or await tr(guild_id, "event.laps.not_applicable", "No aplica")
        ),
    )

    for label, key in [
        (await tr(guild_id, "event.field.start", "Fecha y hora"), "fecha_hora_inicio"),
        (await tr(guild_id, "event.field.signup_deadline", "Inscripciones hasta"), "fecha_hora_cierre_inscripciones"),
    ]:
        dt = parse_iso(event.get(key))
        if dt:
            ts = int(dt.timestamp())
            embed.add_field(
                name=label,
                value=f"<t:{ts}:F> (<t:{ts}:R>)",
                inline=False,
            )

    if not internal:
        try:
            clans = json.loads(event.get("servidores_confirmados_ids") or "[]")
        except (TypeError, ValueError):
            clans = []

        try:
            server_rows = await api("list_servers")
        except Exception:
            server_rows = []

        clan_names = {
            str(s.get("id_servidor")): (s.get("nombre_clan") or s.get("nombre_servidor") or str(s.get("id_servidor")))
            for s in server_rows
        }
        confirmed_names = [clan_names.get(str(sid), str(sid)) for sid in clans]

        embed.add_field(
            name=await tr(guild_id, "event.field.confirmed_clans", "Clanes confirmados"),
            value=", ".join(confirmed_names)
            or await tr(guild_id, "event.confirmed.none", "Ningún clan confirmado todavía"),
            inline=False,
        )

    if event.get("estado") == "pausado":
        warning = await tr(
            guild_id,
            "event.pause.warning",
            "⚠️EVENTO PAUSADO, NO BORRAR ESTE MENSAJE SIN QUE SEA CANCELADO EL EVENTO PREVIAMENTE ⚠️",
        )
        note = await tr(
            guild_id,
            "event.pause.note",
            "(O que los administradores acuerden Fecha / hora)",
        )
        embed.add_field(
            name="⚠️ " + await tr(guild_id, "event.status.paused", "Evento pausado"),
            value=f"**{warning}**\n\n_*{note}_*",
            inline=False,
        )

    embed.set_footer(text=f"event_id:{event.get('id_evento')}")
    return embed


async def send_event_post(channel, event, signup=True, invite=False, manage=False, updated_banner=False):
    guild_id = channel.guild.id

    if signup:
        view = SignupView(await tr(guild_id, "signup.button.signup", "Inscribirme"))
    elif invite:
        view = InviteView(
            await tr(guild_id, "invite.button.accept", "Aceptar invitación"),
            await tr(guild_id, "invite.button.reject", "Rechazar invitación"),
        )
    elif manage:
        view = EventManageView(paused=(event.get("estado") == "pausado"))
    else:
        view = None

    message = await channel.send(
        embed=await embed_event(event, guild_id, updated_banner=updated_banner),
        view=view,
    )

    description = str(event.get("descripcion") or "")
    if description and not manage:
        title = await tr(
            guild_id,
            "event.description.title",
            "Descripción - {nombre_evento}",
            nombre_evento=event.get("nombre_evento", "Evento"),
        )
        prefix = f"**{title}**\n"
        while description:
            part = description[:1800]
            description = description[1800:]
            await channel.send((prefix if part else "") + part)
            prefix = ""

    return message


async def refresh_event_messages(event_obj, updated_banner=False):
    """Actualiza embeds en canales de administración e inscripciones donde siga activo el mensaje."""
    eid = event_obj["id_evento"]
    parts = await api("list_clan_participations", id_evento=eid)
    for p in parts or []:
        gid = int(p["id_servidor"])
        guild = bot.get_guild(gid)
        if not guild:
            continue
        # Mensaje de inscripción
        if p.get("id_canal_inscripciones") and p.get("id_mensaje_evento"):
            ch = guild.get_channel(int(p["id_canal_inscripciones"]))
            if ch:
                try:
                    msg = await ch.fetch_message(int(p["id_mensaje_evento"]))
                    await msg.edit(
                        embed=await embed_event(event_obj, gid, updated_banner=updated_banner),
                        view=SignupView(await tr(gid, "signup.button.signup", "Inscribirme")),
                    )
                except Exception:
                    log.debug("No se pudo editar mensaje de inscripción en %s", gid)
        # Mensaje de administración
        if p.get("id_canal_admin") and p.get("id_mensaje_invitacion"):
            ch_adm = guild.get_channel(int(p["id_canal_admin"]))
            if ch_adm:
                try:
                    msg_adm = await ch_adm.fetch_message(int(p["id_mensaje_invitacion"]))
                    is_creator = str(gid) == str(event_obj.get("id_servidor_creador"))
                    view = (
                        EventManageView(paused=(event_obj.get("estado") == "pausado"))
                        if is_creator
                        else InviteView(
                            await tr(gid, "invite.button.accept", "Aceptar invitación"),
                            await tr(gid, "invite.button.reject", "Rechazar invitación"),
                        )
                    )
                    await msg_adm.edit(
                        embed=await embed_event(event_obj, gid, updated_banner=updated_banner),
                        view=view,
                    )
                except Exception:
                    log.debug("No se pudo editar mensaje admin en %s", gid)


# ---------------------------------------------------------------------------
# Flujo interactivo estilo RedList para crear eventos (/evento)
# ---------------------------------------------------------------------------

class EventDraft:
    """Estado temporal de un asistente; no escribe nada en Sheets hasta confirmar."""
    def __init__(self, interaction):
        self.guild_id = interaction.guild_id
        self.guild_name = interaction.guild.name
        self.user_id = interaction.user.id
        self.locale = interaction.locale
        self.tipo = None
        self.nombre = ""
        self.inicio_dt = None
        self.cierre_dt = None
        self.timezone_name = "UTC"
        self.descripcion = ""
        self.modalidad_id = None
        self.modalidad_label = None
        self.mapa_row = None
        self.vueltas = "No aplica"
        self.invite_ids = []
        self.catalog_rows = []
        self.servers_rows = []


class EventWizardView(discord.ui.View):
    def __init__(self, draft):
        super().__init__(timeout=300)
        self.draft = draft

    async def interaction_check(self, interaction):
        if interaction.user.id != self.draft.user_id:
            await interaction.response.send_message("Este asistente pertenece a otra persona.", ephemeral=True)
            return False
        return True


class EventTypeSelect(discord.ui.Select):
    def __init__(self, draft):
        self.draft = draft
        super().__init__(
            placeholder="1 · Selecciona el tipo de evento",
            min_values=1, max_values=1,
            options=[
                discord.SelectOption(label="Evento interno", value="interno"),
                discord.SelectOption(label="Evento entre clanes", value="entre_clanes"),
            ],
        )

    async def callback(self, interaction):
        self.draft.tipo = self.values[0]
        await interaction.response.defer(ephemeral=True)
        try:
            cfg = await config(self.draft.guild_id)
            if not cfg:
                return await interaction.edit_original_response(content="Ejecuta /configurar-app antes de crear eventos.", view=None)
            self.draft.timezone_name = await user_timezone(self.draft.guild_id, self.draft.user_id)
            self.draft.catalog_rows = await catalog(
                self.draft.guild_id, user_id=self.draft.user_id, locale=self.draft.locale
            )
            if not self.draft.catalog_rows:
                return await interaction.edit_original_response(content="No hay mapas activos en Parametros.", view=None)
            await interaction.edit_original_response(
                content="2 · Selecciona la modalidad. Después elegirás un mapa; cada opción indica también el juego.",
                view=EventModePickerView(self.draft),
            )
        except Exception as ex:
            log.exception("No se pudo preparar el asistente de evento")
            await interaction.edit_original_response(content=f"No pude cargar las opciones: {ex}", view=None)


class EventTypePickerView(EventWizardView):
    def __init__(self, draft):
        super().__init__(draft)
        self.add_item(EventTypeSelect(draft))


class ModalitySelect(discord.ui.Select):
    def __init__(self, draft: EventDraft, options_list):
        self.draft = draft
        opts = [
            discord.SelectOption(
                label=label[:100],
                value=mod_id[:100],
                description=f"Juegos: {', '.join(sorted(games))}"[:100],
            )
            for mod_id, label, games in options_list[:25]
        ]
        super().__init__(placeholder="Elige una modalidad...", min_values=1, max_values=1, options=opts)

    async def callback(self, interaction: discord.Interaction):
        chosen_id = self.values[0]
        self.draft.modalidad_id = chosen_id
        matching = [r for r in self.draft.catalog_rows if str(r.get("modalidad_id")) == chosen_id]
        self.draft.modalidad_label = (
            matching[0].get("_modalidad_visible") or matching[0].get("modalidad_es") or chosen_id
            if matching else chosen_id
        )
        view = MapPickerView(self.draft, matching, page=0)
        await interaction.response.edit_message(
            content=(
                f"**{self.draft.nombre}** — Modalidad: **{self.draft.modalidad_label}**\n"
                "Selecciona un mapa. Cada opción incluye el juego:"
            ),
            view=view,
        )


class ModalityPickerView(discord.ui.View):
    def __init__(self, draft: EventDraft):
        super().__init__(timeout=300)
        grouped = {}
        for r in draft.catalog_rows:
            mid = str(r.get("modalidad_id") or "").strip()
            mlabel = str(r.get("_modalidad_visible") or r.get("modalidad_es") or "").strip()
            game = str(r.get("juego") or "").strip()
            if not mid or not mlabel:
                continue
            if mid not in grouped:
                grouped[mid] = [mid, mlabel, set()]
            if game:
                grouped[mid][2].add(game)
        self.add_item(ModalitySelect(draft, list(grouped.values())))


class EventModePickerView(EventWizardView):
    def __init__(self, draft):
        super().__init__(draft)
        grouped = {}
        for row in draft.catalog_rows:
            mid = str(row.get("modalidad_id") or "").strip()
            label = str(row.get("_modalidad_visible") or row.get("modalidad_es") or mid).strip()
            if mid and mid not in grouped:
                grouped[mid] = label
        options = [discord.SelectOption(label=label[:100], value=mid[:100]) for mid, label in grouped.items()][:25]
        self.add_item(EventModeSelect(draft, options))


class EventModeSelect(discord.ui.Select):
    def __init__(self, draft, options):
        self.draft = draft
        super().__init__(placeholder="2 · Selecciona la modalidad", min_values=1, max_values=1, options=options)

    async def callback(self, interaction):
        self.draft.modalidad_id = self.values[0]
        matching = [r for r in self.draft.catalog_rows if str(r.get("modalidad_id")) == self.draft.modalidad_id]
        self.draft.modalidad_label = matching[0].get("_modalidad_visible") or matching[0].get("modalidad_es") or self.draft.modalidad_id
        await interaction.response.edit_message(
            content=f"Modalidad: **{self.draft.modalidad_label}**\n3 · Selecciona un mapa (cada opción incluye el juego):",
            view=MapPickerView(self.draft, matching),
        )


class MapSelect(discord.ui.Select):
    def __init__(self, draft: EventDraft, page_rows, page_idx, total_pages):
        self.draft = draft
        self.page_rows = page_rows
        opts = [
            discord.SelectOption(
                label=r["_mapa_con_juego"][:100],
                value=str(r["mapa_id"])[:100],
            )
            for r in page_rows[:25]
        ]
        placeholder = (
            f"Mapas (pág. {page_idx + 1}/{total_pages})..."
            if total_pages > 1
            else "Selecciona un mapa..."
        )
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=opts)

    async def callback(self, interaction: discord.Interaction):
        chosen_map_id = self.values[0]
        selected = next(
            (r for r in self.draft.catalog_rows if str(r.get("mapa_id")) == chosen_map_id),
            None,
        )
        if not selected:
            return await interaction.response.send_message("Mapa no encontrado.", ephemeral=True)

        self.draft.mapa_row = selected
        view = LapsPickerView(self.draft)
        await interaction.response.edit_message(
            content=(
                f"**{self.draft.nombre}**\n"
                f"Modalidad: **{self.draft.modalidad_label}** · Mapa: **{selected['_mapa_con_juego']}**\n"
                "Selecciona la cantidad de vueltas (o **No aplica**):"
            ),
            view=view,
        )


class MapPickerView(EventWizardView):
    def __init__(self, draft: EventDraft, map_rows, page=0):
        super().__init__(draft)
        self.draft = draft
        self.map_rows = map_rows
        self.page = page
        page_size = 25
        total_pages = max(1, (len(map_rows) + page_size - 1) // page_size)
        start = page * page_size
        chunk = map_rows[start:start + page_size]

        self.add_item(MapSelect(draft, chunk, page, total_pages))

        if total_pages > 1:
            prev_btn = discord.ui.Button(label="◀ Anterior", style=discord.ButtonStyle.secondary, disabled=(page == 0))
            next_btn = discord.ui.Button(label="Siguiente ▶", style=discord.ButtonStyle.secondary, disabled=(page >= total_pages - 1))

            async def go_prev(inter: discord.Interaction):
                await inter.response.edit_message(view=MapPickerView(self.draft, self.map_rows, self.page - 1))

            async def go_next(inter: discord.Interaction):
                await inter.response.edit_message(view=MapPickerView(self.draft, self.map_rows, self.page + 1))

            prev_btn.callback = go_prev
            next_btn.callback = go_next
            self.add_item(prev_btn)
            self.add_item(next_btn)


class LapsSelect(discord.ui.Select):
    def __init__(self, draft: EventDraft):
        self.draft = draft
        opts = [discord.SelectOption(label="No aplica", value="No aplica")]
        for n in range(1, 21):
            opts.append(discord.SelectOption(label=f"{n} vuelta{'s' if n > 1 else ''}", value=str(n)))
        super().__init__(placeholder="Cantidad de vueltas...", min_values=1, max_values=1, options=opts[:25])

    async def callback(self, interaction: discord.Interaction):
        self.draft.vueltas = self.values[0]
        if self.draft.tipo == "entre_clanes":
            servers = await api("list_servers", exclude_id=str(self.draft.guild_id))
            if not servers:
                return await interaction.response.edit_message(
                    content="No hay otros servidores conectados configurados para invitar.",
                    view=None,
                )
            self.draft.servers_rows = servers
            await interaction.response.edit_message(
                content=(
                    f"**{self.draft.nombre}**\n"
                    "Selecciona los servidores/clanes a invitar:"
                ),
                view=ServerPickerView(self.draft, servers, page=0),
            )
        else:
            await interaction.response.send_modal(EventDetailsModal(self.draft))


class LapsPickerView(EventWizardView):
    def __init__(self, draft: EventDraft):
        super().__init__(draft)
        self.add_item(LapsSelect(draft))


class ServerMultiSelect(discord.ui.Select):
    def __init__(self, draft: EventDraft, chunk, page, total_pages):
        self.draft = draft
        self.page_rows = chunk
        self.page = page
        opts = [
            discord.SelectOption(
                label=f"{s.get('nombre_clan') or s.get('nombre_servidor')}"[:100],
                value=str(s["id_servidor"]),
                description=f"ID: {s['id_servidor']}"[:100],
                default=(str(s["id_servidor"]) in draft.invite_ids),
            )
            for s in chunk[:25]
        ]
        super().__init__(
            placeholder=f"Selecciona servidores (pág. {page + 1}/{total_pages})...",
            min_values=0,
            max_values=len(opts),
            options=opts,
        )

    async def callback(self, interaction: discord.Interaction):
        current_page_ids = {str(s["id_servidor"]) for s in self.page_rows}
        self.draft.invite_ids = [sid for sid in self.draft.invite_ids if sid not in current_page_ids]
        self.draft.invite_ids.extend(self.values)
        await interaction.response.edit_message(
            content="Selecciona los servidores/clanes a invitar y pulsa **Continuar**.",
            view=ServerPickerView(self.draft, self.draft.servers_rows, page=self.page),
        )


class ServerPickerView(EventWizardView):
    def __init__(self, draft: EventDraft, servers, page=0):
        super().__init__(draft)
        self.draft = draft
        self.servers = servers
        self.page = page
        page_size = 25
        total_pages = max(1, (len(servers) + page_size - 1) // page_size)
        chunk = servers[page * page_size:(page + 1) * page_size]
        self.add_item(ServerMultiSelect(draft, chunk, page, total_pages))
        if total_pages > 1:
            prev = discord.ui.Button(label="◀ Anterior", style=discord.ButtonStyle.secondary, row=1, disabled=page == 0)
            nxt = discord.ui.Button(label="Siguiente ▶", style=discord.ButtonStyle.secondary, row=1, disabled=page >= total_pages - 1)
            prev.callback = lambda inter: self.turn_page(inter, -1)
            nxt.callback = lambda inter: self.turn_page(inter, 1)
            self.add_item(prev)
            self.add_item(nxt)
        cont = discord.ui.Button(label="Continuar", style=discord.ButtonStyle.primary, row=2)
        cont.callback = self.continue_to_details
        self.add_item(cont)

    async def turn_page(self, interaction, delta):
        await interaction.response.edit_message(view=ServerPickerView(self.draft, self.servers, self.page + delta))

    async def continue_to_details(self, interaction):
        if not self.draft.invite_ids:
            return await interaction.response.send_message("Selecciona al menos un servidor para continuar.", ephemeral=True)
        await interaction.response.send_modal(EventDetailsModal(self.draft))


class EventDetailsModal(discord.ui.Modal, title="Datos del evento"):
    def __init__(self, draft):
        super().__init__(timeout=300)
        self.draft = draft
        self.name_field = discord.ui.TextInput(label="Nombre del evento", max_length=100)
        self.start_field = discord.ui.TextInput(label="Inicio · AAAA-MM-DD HH:MM", placeholder=draft.timezone_name, max_length=16)
        self.cutoff_field = discord.ui.TextInput(label="Cierre de inscripción · AAAA-MM-DD HH:MM", placeholder=draft.timezone_name, max_length=16)
        self.description_field = discord.ui.TextInput(label="Descripción", style=discord.TextStyle.paragraph, required=False, max_length=1000)
        for field in (self.name_field, self.start_field, self.cutoff_field, self.description_field):
            self.add_item(field)

    async def on_submit(self, interaction):
        try:
            self.draft.nombre = self.name_field.value.strip()
            self.draft.inicio_dt = parse_user_datetime(self.start_field.value.strip(), self.draft.timezone_name)
            self.draft.cierre_dt = parse_user_datetime(self.cutoff_field.value.strip(), self.draft.timezone_name)
            self.draft.descripcion = self.description_field.value.strip()
            if not self.draft.nombre:
                raise ValueError("El nombre es obligatorio.")
            if self.draft.cierre_dt >= self.draft.inicio_dt or self.draft.inicio_dt <= datetime.now(self.draft.inicio_dt.tzinfo):
                raise ValueError("El cierre debe ser anterior al inicio y el inicio debe estar en el futuro.")
        except (ValueError, ZoneInfoNotFoundError) as ex:
            return await interaction.response.send_message(
                f"Fecha u hora no válida. Usa AAAA-MM-DD HH:MM en {self.draft.timezone_name}. {ex}", ephemeral=True
            )
        await show_event_preview(interaction, self.draft)


async def show_event_preview(interaction: discord.Interaction, draft: EventDraft):
    selected = draft.mapa_row or {}
    game_label = selected.get("juego", "")
    map_label = selected.get("mapa", "")
    map_with_game = selected.get("_mapa_con_juego") or map_label

    data = {
        "tipo_evento": draft.tipo,
        "nombre_evento": draft.nombre,
        "modalidad": draft.modalidad_label,
        "mapa": map_label,
        "juego": game_label,
        "cantidad_vueltas": draft.vueltas,
        "fecha_hora_inicio": draft.inicio_dt.isoformat(),
        "fecha_hora_cierre_inscripciones": draft.cierre_dt.isoformat(),
        "zona_horaria_creador": draft.timezone_name,
        "descripcion": draft.descripcion,
        "servidores_invitados_ids": draft.invite_ids,
        "servidores_confirmados_ids": [],
    }

    type_label = await tr(
        draft.guild_id,
        "event.type.internal" if draft.tipo == "interno" else "event.type.clans",
        "Evento Interno" if draft.tipo == "interno" else "Evento Entre Clanes",
        user_id=draft.user_id,
        locale=draft.locale,
    )

    preview_text = (
        f"**{type_label}**\n"
        f"**{draft.modalidad_label}** · **{map_with_game}**\n"
        f"**{await tr(draft.guild_id, 'event.field.start', 'Fecha y hora')}:** "
        f"<t:{int(draft.inicio_dt.timestamp())}:F>\n"
        f"**{await tr(draft.guild_id, 'event.field.signup_deadline', 'Inscripciones hasta')}:** "
        f"<t:{int(draft.cierre_dt.timestamp())}:F>\n"
        f"**{await tr(draft.guild_id, 'event.field.laps', 'Cantidad de vueltas')}:** "
        f"{draft.vueltas}\n\n"
        f"{await tr(draft.guild_id, 'event.timezone.reminder', 'Recuerda elegir una fecha y hora adecuadas para todos los participantes.')}\n\n"
        f"{await tr(draft.guild_id, 'event.description.hint', 'Considera incluir tipos de auto, reglamentos y parámetros de jueces.')}\n\n"
        f"**{await tr(draft.guild_id, 'event.field.description', 'Descripción')}:**\n"
        f"{draft.descripcion[:700]}"
    )

    embed = discord.Embed(title=draft.nombre, description=preview_text[:4000], color=0xD62828)
    view = ConfirmCreate(
        data,
        draft.invite_ids,
        draft.user_id,
        await tr(draft.guild_id, "event.create.confirm", "Confirmar evento", user_id=draft.user_id),
        await tr(draft.guild_id, "event.create.discard", "Descartar", user_id=draft.user_id),
    )
    await interaction.response.send_message(
        content=await tr(draft.guild_id, "event.create.review", "Revisa la información antes de confirmar.", user_id=draft.user_id),
        embed=embed,
        view=view,
        ephemeral=True,
    )


class ConfirmCreate(discord.ui.View):
    def __init__(self, data, invite_ids, owner_id, confirm_label="Confirmar evento", discard_label="Descartar"):
        super().__init__(timeout=300)
        self.data = data
        self.invite_ids = invite_ids
        self.owner_id = int(owner_id)
        self.children[0].label = confirm_label
        self.children[1].label = discard_label

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Solo quien inició la creación puede confirmarla.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirmar evento", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return

        try:
            event_data = {
                **self.data,
                "id_servidor_creador": str(interaction.guild_id),
                "nombre_servidor_creador": interaction.guild.name,
                "id_usuario_creador": str(interaction.user.id),
            }

            creator_cfg = await config(interaction.guild_id)
            signup_ch = (
                interaction.guild.get_channel(int(creator_cfg["id_canal_inscripciones"]))
                if creator_cfg and creator_cfg.get("id_canal_inscripciones")
                else None
            )
            admin_ch = (
                interaction.guild.get_channel(int(creator_cfg["id_canal_admin_eventos"]))
                if creator_cfg and creator_cfg.get("id_canal_admin_eventos")
                else None
            )

            if not signup_ch:
                return await interaction.response.edit_message(
                    content=await tr(interaction.guild_id, "event.create.no_signup_channel", "No existe canal Inscripciones configurado."),
                    embed=None,
                    view=None,
                )

            if event_data["tipo_evento"] == "interno":
                event_data["estado"] = "publicado"
                event = await api("create_event", event=event_data)
                msg_signup = await send_event_post(signup_ch, event, signup=True)
                msg_admin = await send_event_post(admin_ch, event, signup=False, manage=True) if admin_ch else None

                await api(
                    "upsert_clan_participation",
                    participation={
                        "id_evento": event["id_evento"],
                        "id_servidor": str(interaction.guild_id),
                        "nombre_servidor": interaction.guild.name,
                        "estado_participacion": "aceptado",
                        "id_usuario_decision": str(interaction.user.id),
                        "id_canal_admin": str(admin_ch.id) if admin_ch else "",
                        "id_mensaje_invitacion": str(msg_admin.id) if msg_admin else "",
                        "id_canal_inscripciones": str(signup_ch.id),
                        "id_mensaje_evento": str(msg_signup.id),
                        "fecha_hora_publicacion": datetime.now(ZoneInfo("UTC")).isoformat(),
                    },
                )

                await interaction.response.edit_message(
                    content=await tr(interaction.guild_id, "event.create.internal_published", "Evento interno publicado."),
                    embed=None,
                    view=None,
                )
            else:
                event_data["estado"] = "publicado"
                event_data["servidores_invitados_ids"] = self.invite_ids
                event_data["servidores_confirmados_ids"] = [str(interaction.guild_id)]

                event = await api("create_event", event=event_data)
                msg_signup = await send_event_post(signup_ch, event, signup=True)
                msg_admin = await send_event_post(admin_ch, event, signup=False, manage=True) if admin_ch else None

                await api(
                    "upsert_clan_participation",
                    participation={
                        "id_evento": event["id_evento"],
                        "id_servidor": str(interaction.guild_id),
                        "nombre_servidor": interaction.guild.name,
                        "estado_participacion": "aceptado",
                        "id_usuario_decision": str(interaction.user.id),
                        "id_canal_admin": str(admin_ch.id) if admin_ch else "",
                        "id_mensaje_invitacion": str(msg_admin.id) if msg_admin else "",
                        "id_canal_inscripciones": str(signup_ch.id),
                        "id_mensaje_evento": str(msg_signup.id),
                        "fecha_hora_publicacion": datetime.now(ZoneInfo("UTC")).isoformat(),
                    },
                )

                sent = 0
                servers = await api("list_servers")
                for server in servers:
                    sid = str(server["id_servidor"])
                    if sid not in self.invite_ids:
                        continue

                    await api(
                        "upsert_clan_participation",
                        participation={
                            "id_evento": event["id_evento"],
                            "id_servidor": sid,
                            "nombre_servidor": server.get("nombre_clan") or server.get("nombre_servidor"),
                            "estado_participacion": "invitado",
                        },
                    )

                    guild = bot.get_guild(int(sid))
                    cid = server.get("id_canal_admin_eventos") or server.get("id_canal_admin")
                    ch = guild.get_channel(int(cid)) if guild and cid else None
                    if ch:
                        inv_msg = await send_event_post(ch, event, signup=False, invite=True)
                        await api(
                            "update_clan_participation",
                            id_evento=event["id_evento"],
                            id_servidor=sid,
                            patch={
                                "id_canal_admin": str(ch.id),
                                "id_mensaje_invitacion": str(inv_msg.id),
                            },
                        )
                        sent += 1

                await interaction.response.edit_message(
                    content=await tr(
                        interaction.guild_id,
                        "event.create.published_invites",
                        "Invitaciones enviadas a {cantidad} servidor(es).",
                        cantidad=sent,
                    ),
                    embed=None,
                    view=None,
                )

        except Exception as ex:
            log.exception("Error creando evento")
            await interaction.response.send_message(
                await tr(interaction.guild_id, "event.create.error", "No se pudo crear el evento: {error}", error=ex),
                ephemeral=True,
            )

    @discord.ui.button(label="Descartar", style=discord.ButtonStyle.secondary)
    async def discard(self, interaction: discord.Interaction, button):
        await interaction.response.edit_message(
            content=await tr(interaction.guild_id, "event.create.discarded", "Creación descartada."),
            embed=None,
            view=None,
        )


# ---------------------------------------------------------------------------
# Inscripciones, Invitaciones y Gestión (Editar / Pausar / Cancelar)
# ---------------------------------------------------------------------------

class SignupModal(discord.ui.Modal):
    def __init__(self, event_id_value, default, title, prompt, placeholder):
        super().__init__(title=title[:45], timeout=300)
        self.event_id_value = event_id_value
        self.username = discord.ui.TextInput(
            label=prompt[:45],
            placeholder=placeholder[:100],
            max_length=80,
            default=default[:80],
        )
        self.add_item(self.username)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            event = await api("get_event", id_evento=self.event_id_value)
            if not event or event.get("estado") != "publicado":
                return await interaction.response.send_message(
                    await tr(interaction.guild_id, "signup.unavailable", "Inscripciones no disponibles.", user_id=interaction.user.id),
                    ephemeral=True,
                )

            if event.get("tipo_evento") == "entre_clanes":
                confirmed = json.loads(event.get("servidores_confirmados_ids") or "[]")
                if str(interaction.guild_id) not in {str(s) for s in confirmed}:
                    return await interaction.response.send_message(
                        await tr(interaction.guild_id, "signup.server_unconfirmed", "Este servidor todavía no confirmó su participación.", user_id=interaction.user.id),
                        ephemeral=True,
                    )

            await api(
                "register",
                participant={
                    "id_evento": self.event_id_value,
                    "id_servidor_participante": str(interaction.guild_id),
                    "nombre_servidor": interaction.guild.name,
                    "nombre_usuario_juego": self.username.value.strip(),
                    "id_usuario_discord": str(interaction.user.id),
                    "numero_carrera": "0",
                },
            )

            await interaction.response.send_message(
                await tr(interaction.guild_id, "signup.confirmed", "Inscripción confirmada.", user_id=interaction.user.id),
                view=CancelSignup(
                    self.event_id_value,
                    await tr(interaction.guild_id, "signup.cancel.button", "Cancelar inscripción", user_id=interaction.user.id),
                ),
                ephemeral=True,
            )
        except Exception as ex:
            await interaction.response.send_message(
                await tr(interaction.guild_id, "signup.error", "No se pudo inscribir: {error}", error=ex, user_id=interaction.user.id),
                ephemeral=True,
            )


class SignupView(discord.ui.View):
    def __init__(self, label="Inscribirme"):
        super().__init__(timeout=None)
        self.children[0].label = label[:80]

    @discord.ui.button(label="Inscribirme", style=discord.ButtonStyle.success, custom_id="events:signup")
    async def signup(self, interaction: discord.Interaction, button):
        current_event_id = event_id(interaction.message)
        if not current_event_id:
            return await interaction.response.send_message(
                await tr(interaction.guild_id, "signup.no_event_id", "No pude identificar el evento.", user_id=interaction.user.id),
                ephemeral=True,
            )

        await interaction.response.send_modal(
            SignupModal(
                current_event_id,
                interaction.user.display_name,
                await tr(interaction.guild_id, "signup.modal.title", "Inscripción al evento", user_id=interaction.user.id),
                await tr(interaction.guild_id, "signup.prompt.username", "Digite su nombre de usuario en el juego", user_id=interaction.user.id),
                await tr(interaction.guild_id, "signup.prompt.username.placeholder", "Obligatorio para récords y ranking", user_id=interaction.user.id),
            )
        )


class CancelSignup(discord.ui.View):
    def __init__(self, event_id_value, label="Cancelar inscripción"):
        super().__init__(timeout=600)
        self.event_id_value = event_id_value
        self.children[0].label = label[:80]

    @discord.ui.button(label="Cancelar inscripción", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button):
        await api(
            "unregister",
            id_evento=self.event_id_value,
            id_usuario_discord=str(interaction.user.id),
        )
        await interaction.response.edit_message(
            content=await tr(interaction.guild_id, "signup.cancelled", "Inscripción cancelada.", user_id=interaction.user.id),
            view=None,
        )


class InviteView(discord.ui.View):
    def __init__(self, accept_label="Aceptar invitación", reject_label="Rechazar invitación"):
        super().__init__(timeout=None)
        self.children[0].label = accept_label[:80]
        self.children[1].label = reject_label[:80]

    @discord.ui.button(label="Aceptar invitación", style=discord.ButtonStyle.success, custom_id="events:accept")
    async def accept(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return

        sanction = await check_server_sanction(interaction.guild_id)
        if sanction:
            return await interaction.response.send_message(
                f"Este servidor tiene una sanción activa hasta <t:{int(parse_iso(sanction['fecha_hora_fin_sancion']).timestamp())}:F> y no puede aceptar ni rechazar invitaciones.",
                ephemeral=True,
            )

        current_event_id = event_id(interaction.message)
        try:
            event = await api("get_event", id_evento=current_event_id)
            if not event or event.get("estado") in ("cancelado", "finalizado", "inconcluso"):
                return await interaction.response.send_message(
                    await tr(interaction.guild_id, "event.not_available", "El evento ya no está disponible.", user_id=interaction.user.id),
                    ephemeral=True,
                )

            server_cfg = await config(interaction.guild_id)
            if not server_cfg:
                return await interaction.response.send_message(
                    await tr(interaction.guild_id, "invite.server_unconfigured", "Este servidor no está configurado en Events.xyz.", user_id=interaction.user.id),
                    ephemeral=True,
                )

            confirmed = json.loads(event.get("servidores_confirmados_ids") or "[]")
            if str(interaction.guild_id) not in map(str, confirmed):
                confirmed.append(str(interaction.guild_id))

            updated = await api(
                "update_event",
                id_evento=current_event_id,
                patch={"servidores_confirmados_ids": confirmed},
            )
            updated["servidores_confirmados_ids"] = json.dumps(confirmed)

            ch_id = server_cfg.get("id_canal_inscripciones")
            ch = interaction.guild.get_channel(int(ch_id)) if ch_id else None
            if not ch:
                return await interaction.response.send_message(
                    await tr(interaction.guild_id, "invite.signup_channel_missing", "Falta configurar Inscripciones.", user_id=interaction.user.id),
                    ephemeral=True,
                )

            msg_pub = await send_event_post(ch, updated, signup=True)

            await api(
                "update_clan_participation",
                id_evento=current_event_id,
                id_servidor=str(interaction.guild_id),
                patch={
                    "estado_participacion": "aceptado",
                    "id_usuario_decision": str(interaction.user.id),
                    "id_canal_inscripciones": str(ch.id),
                    "id_mensaje_evento": str(msg_pub.id),
                    "fecha_hora_publicacion": datetime.now(ZoneInfo("UTC")).isoformat(),
                },
            )

            await refresh_event_messages(updated)
            await interaction.response.send_message(
                await tr(interaction.guild_id, "invite.accepted", "Invitación aceptada y publicada.", user_id=interaction.user.id),
                ephemeral=True,
            )
        except Exception as ex:
            await interaction.response.send_message(
                await tr(interaction.guild_id, "invite.accept.error", "No se pudo aceptar: {error}", error=ex, user_id=interaction.user.id),
                ephemeral=True,
            )

    @discord.ui.button(label="Rechazar invitación", style=discord.ButtonStyle.danger, custom_id="events:reject")
    async def reject(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return

        sanction = await check_server_sanction(interaction.guild_id)
        if sanction:
            return await interaction.response.send_message(
                "Este servidor tiene una sanción activa y no puede aceptar ni rechazar invitaciones.",
                ephemeral=True,
            )

        current_event_id = event_id(interaction.message)
        try:
            await api(
                "update_clan_participation",
                id_evento=current_event_id,
                id_servidor=str(interaction.guild_id),
                patch={
                    "estado_participacion": "rechazado",
                    "id_usuario_decision": str(interaction.user.id),
                },
            )
            await interaction.response.send_message(
                await tr(interaction.guild_id, "invite.rejected", "Invitación rechazada para este servidor.", user_id=interaction.user.id),
                ephemeral=True,
            )
        except Exception as ex:
            await interaction.response.send_message(
                await tr(interaction.guild_id, "invite.reject.error", "No se pudo guardar el rechazo: {error}", error=ex, user_id=interaction.user.id),
                ephemeral=True,
            )


class EditEventModal(discord.ui.Modal, title="Editar evento"):
    def __init__(self, event_obj):
        super().__init__(timeout=300)
        self.event_obj = event_obj
        self.nombre = discord.ui.TextInput(label="Nombre del evento", default=str(event_obj.get("nombre_evento") or "")[:100], max_length=100)
        self.inicio = discord.ui.TextInput(label="Inicio (AAAA-MM-DD HH:MM)", default=str(event_obj.get("fecha_hora_inicio") or "")[:25], max_length=30)
        self.cierre = discord.ui.TextInput(label="Cierre inscripciones (AAAA-MM-DD HH:MM)", default=str(event_obj.get("fecha_hora_cierre_inscripciones") or "")[:25], max_length=30)
        self.vueltas = discord.ui.TextInput(label="Vueltas (o No aplica)", default=str(event_obj.get("cantidad_vueltas") or "No aplica")[:25], max_length=25)
        self.descripcion = discord.ui.TextInput(label="Descripción", style=discord.TextStyle.paragraph, default=str(event_obj.get("descripcion") or "")[:1000], max_length=1500, required=False)
        for item in (self.nombre, self.inicio, self.cierre, self.vueltas, self.descripcion):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            tz_name = self.event_obj.get("zona_horaria_creador") or "UTC"
            start_dt = parse_user_datetime(self.inicio.value, tz_name)
            cutoff_dt = parse_user_datetime(self.cierre.value, tz_name)
            if cutoff_dt >= start_dt:
                return await interaction.response.send_message("El cierre debe ser anterior al inicio.", ephemeral=True)

            updated = await api(
                "update_event",
                id_evento=self.event_obj["id_evento"],
                patch={
                    "nombre_evento": self.nombre.value.strip(),
                    "fecha_hora_inicio": start_dt.isoformat(),
                    "fecha_hora_cierre_inscripciones": cutoff_dt.isoformat(),
                    "cantidad_vueltas": self.vueltas.value.strip() or "No aplica",
                    "descripcion": self.descripcion.value.strip(),
                },
            )
            await refresh_event_messages(updated, updated_banner=True)
            await interaction.response.send_message("Evento actualizado en los canales publicados.", ephemeral=True)
        except Exception as ex:
            await interaction.response.send_message(f"Error al editar: {ex}", ephemeral=True)


class ConfirmCancelEventView(discord.ui.View):
    def __init__(self, event_obj):
        super().__init__(timeout=120)
        self.event_obj = event_obj

    @discord.ui.button(label="Sí, cancelar definitivamente", style=discord.ButtonStyle.danger)
    async def confirm_cancel(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return
        eid = self.event_obj["id_evento"]
        start_dt = parse_iso(self.event_obj.get("fecha_hora_inicio"))
        if start_dt and start_dt <= datetime.now(start_dt.tzinfo):
            return await interaction.response.edit_message(
                content="No se puede cancelar un evento que ya comenzó.",
                view=None,
            )

        parts = await api("list_clan_participations", id_evento=eid)
        for p in parts or []:
            guild = bot.get_guild(int(p["id_servidor"]))
            if not guild:
                continue
            for ch_key, msg_key in [
                ("id_canal_inscripciones", "id_mensaje_evento"),
                ("id_canal_admin", "id_mensaje_invitacion"),
            ]:
                if p.get(ch_key) and p.get(msg_key):
                    ch = guild.get_channel(int(p[ch_key]))
                    if ch:
                        try:
                            msg = await ch.fetch_message(int(p[msg_key]))
                            await msg.delete()
                        except Exception:
                            pass

        await api("delete_event", id_evento=eid)
        await interaction.response.edit_message(content="Evento cancelado y eliminado.", view=None)
        if interaction.channel:
            await interaction.channel.send(
                f"🗑️ {interaction.user.mention} canceló el evento **{self.event_obj.get('nombre_evento')}**."
            )

    @discord.ui.button(label="Volver", style=discord.ButtonStyle.secondary)
    async def abort(self, interaction: discord.Interaction, button):
        await interaction.response.edit_message(content="Cancelación abortada.", view=None)


class EventManageView(discord.ui.View):
    def __init__(self, paused=False):
        super().__init__(timeout=None)
        self.children[1].label = "Reanudar" if paused else "Pausar"

    @discord.ui.button(label="Editar", style=discord.ButtonStyle.primary, custom_id="events:manage:edit")
    async def edit_btn(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return
        eid = event_id(interaction.message)
        ev = await api("get_event", id_evento=eid)
        if not ev:
            return await interaction.response.send_message("Evento no encontrado.", ephemeral=True)
        await interaction.response.send_modal(EditEventModal(ev))

    @discord.ui.button(label="Pausar", style=discord.ButtonStyle.secondary, custom_id="events:manage:pause")
    async def pause_btn(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return
        eid = event_id(interaction.message)
        ev = await api("get_event", id_evento=eid)
        if not ev:
            return await interaction.response.send_message("Evento no encontrado.", ephemeral=True)
        new_state = "publicado" if ev.get("estado") == "pausado" else "pausado"
        updated = await api("update_event", id_evento=eid, patch={"estado": new_state})
        await refresh_event_messages(updated)
        await interaction.response.send_message(
            f"Estado del evento actualizado a **{new_state}**.",
            ephemeral=True,
        )

    @discord.ui.button(label="Cancelar evento", style=discord.ButtonStyle.danger, custom_id="events:manage:cancel")
    async def cancel_btn(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return
        eid = event_id(interaction.message)
        ev = await api("get_event", id_evento=eid)
        if not ev:
            return await interaction.response.send_message("Evento no encontrado.", ephemeral=True)
        start_dt = parse_iso(ev.get("fecha_hora_inicio"))
        if start_dt and start_dt <= datetime.now(start_dt.tzinfo):
            return await interaction.response.send_message(
                "No se puede cancelar un evento que ya comenzó.",
                ephemeral=True,
            )
        await interaction.response.send_message(
            f"¿Confirmas que deseas cancelar **{ev.get('nombre_evento')}**? Se borrarán las publicaciones en todos los servidores.",
            view=ConfirmCancelEventView(ev),
            ephemeral=True,
        )


# ---------------------------------------------------------------------------
# Registro de resultados por imagen estilo RedList (en canal Administrar Eventos)
# ---------------------------------------------------------------------------

class ResultScoreModal(discord.ui.Modal):
    def __init__(self, event_obj, participant_row, race_num, image_url, drift=False):
        super().__init__(title=f"Carrera #{race_num} — {participant_row.get('nombre_usuario_juego', '')}"[:45], timeout=300)
        self.event_obj = event_obj
        self.participant_row = participant_row
        self.race_num = race_num
        self.image_url = image_url
        self.drift = drift

        if drift:
            self.drift_pts = discord.ui.TextInput(
                label="Puntuación de Drift (solo números)",
                placeholder="Ejemplo: 125000",
                max_length=15,
            )
            self.add_item(self.drift_pts)
        else:
            self.mins = discord.ui.TextInput(label="Minutos", placeholder="0", max_length=3)
            self.secs = discord.ui.TextInput(label="Segundos (0-59)", placeholder="00", max_length=2)
            self.cents = discord.ui.TextInput(label="Centésimas (0-99)", placeholder="00", max_length=2)
            self.add_item(self.mins)
            self.add_item(self.secs)
            self.add_item(self.cents)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            payload = {
                "id_evento": self.event_obj["id_evento"],
                "id_servidor_participante": str(self.participant_row.get("id_servidor_participante") or interaction.guild_id),
                "nombre_servidor": self.participant_row.get("nombre_servidor") or interaction.guild.name,
                "nombre_usuario_juego": self.participant_row.get("nombre_usuario_juego") or "",
                "id_usuario_discord": str(self.participant_row["id_usuario_discord"]),
                "fecha_hora_inscripcion": self.participant_row.get("fecha_hora_inscripcion") or "",
                "numero_carrera": str(self.race_num),
                "url_imagen_respaldo": self.image_url,
                "estatus": "Conforme",
                "id_usuario_registro": str(interaction.user.id),
            }

            if self.drift:
                raw = re.sub(r"\D", "", self.drift_pts.value)
                if not raw:
                    return await interaction.response.send_message("Ingresa un puntaje numérico válido.", ephemeral=True)
                payload["puntaje_drift"] = int(raw)
                payload["minutos"] = ""
                payload["segundos"] = ""
                payload["centesimas"] = ""
            else:
                m = int(self.mins.value.strip() or 0)
                s = int(self.secs.value.strip() or 0)
                c = int(self.cents.value.strip() or 0)
                if m < 0 or not (0 <= s <= 59) or not (0 <= c <= 99):
                    return await interaction.response.send_message("Verifica rangos: Segundos (0-59), Centésimas (0-99).", ephemeral=True)
                payload["minutos"] = m
                payload["segundos"] = s
                payload["centesimas"] = c
                payload["puntaje_drift"] = ""

            await api("save_result", result=payload)
            await interaction.response.edit_message(
                content=(
                    f"✅ Resultado guardado para **{payload['nombre_usuario_juego']}** "
                    f"(Carrera #{self.race_num}): **{format_result_value(payload, drift=self.drift)}**."
                ),
                view=ResultActionView(self.event_obj, self.image_url, race_num=self.race_num),
            )
        except Exception as ex:
            await interaction.response.send_message(f"Error guardando resultado: {ex}", ephemeral=True)


class ParticipantSelect(discord.ui.Select):
    def __init__(self, event_obj, participants, race_num, image_url, action_mode, page=0):
        self.event_obj = event_obj
        self.participants = participants
        self.race_num = race_num
        self.image_url = image_url
        self.action_mode = action_mode

        opts = [
            discord.SelectOption(
                label=f"{p.get('nombre_usuario_juego', 'Jugador')}"[:100],
                value=str(p["id_usuario_discord"]),
                description=f"Clan: {p.get('nombre_servidor', '')}"[:100],
            )
            for p in participants[:25]
        ]
        super().__init__(placeholder="Elige un participante inscrito...", min_values=1, max_values=1, options=opts)

    async def callback(self, interaction: discord.Interaction):
        uid = self.values[0]
        p_row = next((p for p in self.participants if str(p["id_usuario_discord"]) == uid), None)
        if not p_row:
            return await interaction.response.send_message("Participante no encontrado.", ephemeral=True)

        if self.action_mode == "Conforme":
            drift = is_drift_mode(self.event_obj.get("modalidad"))
            return await interaction.response.send_modal(
                ResultScoreModal(self.event_obj, p_row, self.race_num, self.image_url, drift=drift)
            )

        await api(
            "save_result",
            result={
                "id_evento": self.event_obj["id_evento"],
                "id_servidor_participante": str(p_row.get("id_servidor_participante") or interaction.guild_id),
                "nombre_servidor": p_row.get("nombre_servidor") or interaction.guild.name,
                "nombre_usuario_juego": p_row.get("nombre_usuario_juego") or "",
                "id_usuario_discord": str(p_row["id_usuario_discord"]),
                "fecha_hora_inscripcion": p_row.get("fecha_hora_inscripcion") or "",
                "numero_carrera": str(self.race_num),
                "url_imagen_respaldo": self.image_url,
                "estatus": self.action_mode,
                "id_usuario_registro": str(interaction.user.id),
            },
        )
        await interaction.response.edit_message(
            content=f"Marcado como **{self.action_mode}**: **{p_row.get('nombre_usuario_juego')}** (Carrera #{self.race_num}).",
            view=ResultActionView(self.event_obj, self.image_url, race_num=self.race_num),
        )


class ResultActionView(discord.ui.View):
    def __init__(self, event_obj, image_url, race_num=1):
        super().__init__(timeout=600)
        self.event_obj = event_obj
        self.image_url = image_url
        self.race_num = race_num

    async def _open_participant_picker(self, interaction: discord.Interaction, mode: str):
        rows = await api("list_participants", id_evento=self.event_obj["id_evento"])
        # Deduplicar inscritos base
        unique_p = {}
        for r in rows or []:
            uid = str(r.get("id_usuario_discord") or "")
            if uid and uid not in unique_p:
                unique_p[uid] = r
        plist = list(unique_p.values())
        if not plist:
            return await interaction.response.send_message("No hay participantes inscritos en este evento.", ephemeral=True)

        view = discord.ui.View(timeout=300)
        view.add_item(ParticipantSelect(self.event_obj, plist, self.race_num, self.image_url, mode))
        await interaction.response.edit_message(
            content=f"**{self.event_obj.get('nombre_evento')}** · Carrera **#{self.race_num}** · Acción: **{mode}**",
            view=view,
        )

    @discord.ui.button(label="Conforme (Registrar marca)", style=discord.ButtonStyle.success)
    async def btn_ok(self, interaction: discord.Interaction, button):
        await self._open_participant_picker(interaction, "Conforme")

    @discord.ui.button(label="Descalificado", style=discord.ButtonStyle.danger)
    async def btn_dq(self, interaction: discord.Interaction, button):
        await self._open_participant_picker(interaction, "Descalificado")

    @discord.ui.button(label="No asistió", style=discord.ButtonStyle.secondary)
    async def btn_noshow(self, interaction: discord.Interaction, button):
        await self._open_participant_picker(interaction, "No asistió")

    @discord.ui.button(label="Siguiente carrera (+1)", style=discord.ButtonStyle.primary)
    async def btn_next_race(self, interaction: discord.Interaction, button):
        self.race_num += 1
        await interaction.response.edit_message(
            content=f"**{self.event_obj.get('nombre_evento')}** — Ahora registrando **Carrera #{self.race_num}**:",
            view=self,
        )

    @discord.ui.button(label="Publicar resultados finales", style=discord.ButtonStyle.primary)
    async def btn_publish(self, interaction: discord.Interaction, button):
        await publish_event_results(interaction, self.event_obj)


class EventForResultSelect(discord.ui.Select):
    def __init__(self, events, image_url):
        self.events = events
        self.image_url = image_url
        opts = [
            discord.SelectOption(
                label=f"{e.get('nombre_evento', 'Evento')}"[:100],
                value=str(e["id_evento"]),
                description=f"{e.get('modalidad', '')} · {e.get('mapa', '')} ({e.get('juego', '')})"[:100],
            )
            for e in events[:25]
        ]
        super().__init__(placeholder="Selecciona el evento de esta captura...", min_values=1, max_values=1, options=opts)

    async def callback(self, interaction: discord.Interaction):
        eid = self.values[0]
        ev = next((e for e in self.events if str(e["id_evento"]) == eid), None)
        if not ev:
            return await interaction.response.send_message("Evento no encontrado.", ephemeral=True)
        await interaction.response.edit_message(
            content=f"**{ev.get('nombre_evento')}** ({ev.get('modalidad')} · {ev.get('mapa')}) — **Carrera #1**:",
            view=ResultActionView(ev, self.image_url, race_num=1),
        )


class StartResultCaptureView(discord.ui.View):
    def __init__(self, author_id, image_url):
        super().__init__(timeout=900)
        self.author_id = author_id
        self.image_url = image_url

    @discord.ui.button(label="🏁 Iniciar registro de resultados", style=discord.ButtonStyle.primary)
    async def start(self, interaction: discord.Interaction, button):
        if not await is_event_admin(interaction):
            return
        events = await api("list_events")
        active_events = [
            e for e in (events or [])
            if e.get("estado") in ("publicado", "activo", "pausado")
            and (
                str(e.get("id_servidor_creador")) == str(interaction.guild_id)
                or str(interaction.guild_id) in str(e.get("servidores_confirmados_ids") or "")
            )
        ]
        if not active_events:
            return await interaction.response.send_message(
                "No hay eventos activos pendientes de resultados en este servidor.",
                ephemeral=True,
            )
        view = discord.ui.View(timeout=300)
        view.add_item(EventForResultSelect(active_events, self.image_url))
        await interaction.response.send_message(
            "Selecciona el evento correspondiente a esta captura:",
            view=view,
            ephemeral=True,
        )


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    # Disparador estilo RedList al subir imagen en ⚙️ Administrar Eventos
    if await is_admin_channel_id(message.guild.id, message.channel.id, message.channel.name) and message.attachments:
        images = [
            att for att in message.attachments
            if (att.content_type or "").startswith("image/")
            or att.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        ]
        if images:
            await message.reply(
                f"{message.author.mention}, usa el botón para iniciar el registro de resultados de esta captura.",
                view=StartResultCaptureView(message.author.id, images[0].url),
                mention_author=False,
            )

    await bot.process_commands(message)


class ShowMoreRankingView(discord.ui.View):
    def __init__(self, title, lines):
        super().__init__(timeout=3600)
        self.title = title
        self.lines = lines

    @discord.ui.button(label="Ver más", style=discord.ButtonStyle.secondary)
    async def show_more(self, interaction: discord.Interaction, button):
        text = f"**{self.title}**\n" + "\n".join(self.lines)
        await interaction.response.send_message(text[:1950], ephemeral=True)


async def publish_event_results(interaction: discord.Interaction, event_obj):
    eid = event_obj["id_evento"]
    rows = await api("list_participants", id_evento=eid)
    drift = is_drift_mode(event_obj.get("modalidad"))
    race_rankings, general_list = compute_standings(rows or [], drift=drift)

    # Persistir puestos calculados
    for race_num, r_list in race_rankings.items():
        for r in r_list:
            await api("save_result", result={**r, "numero_carrera": str(race_num)})

    winners = [g["nombre_usuario_juego"] for g in general_list if g.get("puesto_general") == 1]
    winner_servers = list({g["nombre_servidor"] for g in general_list if g.get("puesto_general") == 1 and g.get("nombre_servidor")})

    now_iso = datetime.now(ZoneInfo("UTC")).isoformat()
    updated_ev = await api(
        "update_event",
        id_evento=eid,
        patch={
            "estado": "finalizado",
            "estado_final": "completado",
            "fecha_hora_publicacion_resultados": now_iso,
            "fecha_hora_cierre": now_iso,
            "puestos_ganadores": winners,
            "servidores_ganadores": winner_servers,
            "servidor_responsable_resultados": str(interaction.guild_id),
            "id_usuario_responsable_resultados": str(interaction.user.id),
        },
    )

    parts = await api("list_clan_participations", id_evento=eid)
    for p in parts or []:
        guild = bot.get_guild(int(p["id_servidor"]))
        if not guild or not p.get("id_canal_inscripciones"):
            continue
        ch = guild.get_channel(int(p["id_canal_inscripciones"]))
        if not ch:
            continue

        embed = discord.Embed(
            title=f"🏆 Resultados — {event_obj.get('nombre_evento')}",
            description=f"**{event_obj.get('modalidad')}** · {event_obj.get('mapa')} ({event_obj.get('juego')})",
            color=0x2A9D8F,
        )

        for race_num, r_list in race_rankings.items():
            top5 = [
                f"`#{i+1}` **{r['nombre_usuario_juego']}** ({r.get('nombre_servidor', '')}) — {format_result_value(r, drift=drift)}"
                for i, r in enumerate(r_list[:5])
            ]
            embed.add_field(
                name=f"Carrera #{race_num}",
                value="\n".join(top5) or "Sin registros",
                inline=False,
            )

        gen_lines = [
            f"`#{g['puesto_general'] or '-'}` **{g['nombre_usuario_juego']}** ({g.get('nombre_servidor', '')}) — {format_result_value(g, drift=drift)}"
            for g in general_list
        ]
        embed.add_field(
            name="Ranking General",
            value="\n".join(gen_lines[:10]) or "Sin participantes",
            inline=False,
        )

        view = ShowMoreRankingView(f"Ranking completo — {event_obj.get('nombre_evento')}", gen_lines) if len(gen_lines) > 10 else None
        msg_res = await ch.send(embed=embed, view=view)
        await api(
            "update_clan_participation",
            id_evento=eid,
            id_servidor=str(p["id_servidor"]),
            patch={"id_mensaje_resultados": str(msg_res.id), "estado_responsabilidad": "cumplida"},
        )

    await interaction.response.edit_message(
        content="🏆 Resultados publicados en los canales de inscripciones.",
        view=None,
    )


# ---------------------------------------------------------------------------
# Temporizadores, Adopción y Rescate (persistidos en Google Sheets)
# ---------------------------------------------------------------------------

class RescueOfferView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🆘 Asumir registro de resultados (30 min)", style=discord.ButtonStyle.danger, custom_id="events:rescue:claim")
    async def claim_rescue(self, interaction: discord.Interaction, button):
        eid = event_id(interaction.message)
        if not eid:
            return await interaction.response.send_message("No se pudo identificar el evento.", ephemeral=True)

        ev = await api("get_event", id_evento=eid)
        if not ev or ev.get("estado") in ("finalizado", "cancelado", "inconcluso"):
            return await interaction.response.send_message("Este evento ya fue cerrado.", ephemeral=True)

        guild = interaction.guild
        role_name = f"{RESCUE_ROLE_PREFIX} ({eid[:6]})"
        rescue_role = discord.utils.get(guild.roles, name=role_name)
        if not rescue_role:
            rescue_role = await guild.create_role(name=role_name, reason="Permiso temporal de rescate Events.xyz")

        admin_ch = discord.utils.get(guild.text_channels, name=ADMIN)
        if admin_ch:
            await admin_ch.set_permissions(rescue_role, view_channel=True, send_messages=True, attach_files=True, read_message_history=True)

        await interaction.user.add_roles(rescue_role, reason="Rescate de resultados por 30 minutos")
        deadline = (datetime.now(ZoneInfo("UTC")) + timedelta(minutes=30)).isoformat()

        await api(
            "update_event",
            id_evento=eid,
            patch={
                "estado": "rescate_en_curso",
                "fecha_hora_limite_resultados": deadline,
                "servidor_responsable_resultados": str(guild.id),
                "id_usuario_responsable_resultados": str(interaction.user.id),
            },
        )
        await interaction.response.send_message(
            f"✅ {interaction.user.mention} asumió el rescate. Tienes permiso temporal en {admin_ch.mention if admin_ch else ADMIN} durante **30 minutos**.",
        )


@tasks.loop(minutes=5)
async def lifecycle_loop():
    try:
        events = await api("list_events")
        now = datetime.now(ZoneInfo("UTC"))
        for ev in events or []:
            estado = str(ev.get("estado") or "")
            eid = ev.get("id_evento")
            start_dt = parse_iso(ev.get("fecha_hora_inicio"))
            if not start_dt or not eid:
                continue

            # Verificar vencimiento de rescate (30 min) -> inconcluso + sanción 7 días
            if estado == "rescate_en_curso":
                lim = parse_iso(ev.get("fecha_hora_limite_resultados"))
                if lim and now >= lim:
                    await api(
                        "update_event",
                        id_evento=eid,
                        patch={"estado": "inconcluso", "estado_final": "inconcluso"},
                    )
                    creator_sid = str(ev.get("id_servidor_creador") or "")
                    if creator_sid:
                        await api(
                            "upsert_record",
                            record={
                                "tipo_registro": "sancion",
                                "id_servidor": creator_sid,
                                "id_evento_origen": eid,
                                "estado": "activa",
                                "fecha_hora_inicio_sancion": now.isoformat(),
                                "fecha_hora_fin_sancion": (now + timedelta(days=7)).isoformat(),
                                "observaciones": "Evento inconcluso tras vencer plazo de rescate.",
                            },
                        )
            # A las 5 horas del inicio sin resultados -> ofrecer rescate en Inscripciones si sigue publicado
            elif estado in ("publicado", "activo") and now >= start_dt + timedelta(hours=6):
                await api(
                    "update_event",
                    id_evento=eid,
                    patch={
                        "estado": "rescate_disponible",
                        "fecha_hora_limite_resultados": (now + timedelta(minutes=30)).isoformat(),
                    },
                )
                parts = await api("list_clan_participations", id_evento=eid)
                for p in parts or []:
                    guild = bot.get_guild(int(p["id_servidor"]))
                    if not guild or not p.get("id_canal_inscripciones"):
                        continue
                    ch = guild.get_channel(int(p["id_canal_inscripciones"]))
                    if ch:
                        emb = discord.Embed(
                            title=f"🆘 Solicitud de rescate — {ev.get('nombre_evento')}",
                            description="Los resultados no fueron publicados a tiempo. Cualquier participante puede asumir el registro con permiso temporal por **30 minutos**.",
                            color=0xE76F51,
                        )
                        emb.set_footer(text=f"event_id:{eid}")
                        await ch.send(embed=emb, view=RescueOfferView())
    except Exception:
        log.exception("Error en ciclo de vida de eventos")


# ---------------------------------------------------------------------------
# Comandos Slash
# ---------------------------------------------------------------------------

async def autocomplete_timezone(interaction: discord.Interaction, current: str):
    query = (current or "").casefold()
    zones = sorted(available_timezones())
    if query:
        starts = [z for z in zones if z.casefold().startswith(query)]
        contains = [z for z in zones if query in z.casefold() and z not in starts]
        matches = (starts + contains)[:25]
    else:
        common = [
            "UTC",
            "America/Santiago",
            "America/Argentina/Buenos_Aires",
            "America/Bogota",
            "America/Lima",
            "America/Mexico_City",
            "America/Sao_Paulo",
            "America/New_York",
            "America/Los_Angeles",
            "Europe/Madrid",
            "Europe/London",
            "Europe/Bucharest",
            "Europe/Moscow",
        ]
        matches = [z for z in common if z in zones][:25]

    return [app_commands.Choice(name=z, value=z) for z in matches]


async def autocomplete_event_type(interaction: discord.Interaction, current: str):
    options = [
        ("interno", "event.type.internal", "Evento Interno"),
        ("entre_clanes", "event.type.clans", "Evento Entre Clanes"),
    ]
    choices = []
    query = (current or "").casefold()
    for value, key, fallback in options:
        label = await tr(
            interaction.guild_id,
            key,
            fallback,
            user_id=interaction.user.id,
            locale=interaction.locale,
        )
        if not query or query in label.casefold():
            choices.append(app_commands.Choice(name=label[:100], value=value))
    return choices


async def autocomplete_history_filter(interaction: discord.Interaction, current: str):
    options = [
        ("general", "history.filter.general", "General"),
        ("servidor", "history.filter.server", "Servidor"),
        ("modalidad", "history.filter.mode", "Modalidad"),
        ("fechas", "history.filter.dates", "Fechas"),
    ]
    choices = []
    query = (current or "").casefold()
    for value, key, fallback in options:
        label = await tr(
            interaction.guild_id,
            key,
            fallback,
            user_id=interaction.user.id,
            locale=interaction.locale,
        )
        if not query or query in label.casefold():
            choices.append(app_commands.Choice(name=label[:100], value=value))
    return choices


TIMEZONE_REGIONS = [
    ("África", "africa"),
    ("Américas", "americas"),
    ("Asia", "asia"),
    ("Europa", "europe"),
    ("Oceanía", "oceania"),
    ("Otras zonas", "other"),
]


def timezone_region(zone):
    if zone.startswith("Africa/"):
        return "africa"
    if zone.startswith(("America/", "US/", "Canada/", "Brazil/", "Chile/", "Mexico/")):
        return "americas"
    if zone.startswith(("Asia/", "Indian/")):
        return "asia"
    if zone.startswith("Europe/"):
        return "europe"
    if zone.startswith(("Australia/", "Pacific/")):
        return "oceania"
    return "other"


def timezones_in_region(region):
    return sorted(zone for zone in available_timezones() if timezone_region(zone) == region)


class SetupLanguageSelect(discord.ui.Select):
    def __init__(self, owner_view):
        self.owner_view = owner_view
        options = [
            discord.SelectOption(label=name, value=code, default=(code == owner_view.language))
            for name, code in LANGUAGE_CHOICES
        ]
        super().__init__(placeholder="Idioma predeterminado del servidor", min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction):
        self.owner_view.language = self.values[0]
        await interaction.response.edit_message(
            content="Idioma seleccionado. Elige región y zona horaria y luego continúa.",
            view=TimezoneBrowserView.from_existing(self.owner_view),
        )


class RegionSelect(discord.ui.Select):
    def __init__(self, owner_view):
        self.owner_view = owner_view
        options = [
            discord.SelectOption(label=label, value=value, default=(value == owner_view.region))
            for label, value in TIMEZONE_REGIONS
        ]
        row = 1 if owner_view.purpose == "setup" else 0
        super().__init__(placeholder="Región horaria", min_values=1, max_values=1, options=options, row=row)

    async def callback(self, interaction):
        self.owner_view.region = self.values[0]
        self.owner_view.page = 0
        self.owner_view.timezone = None
        await interaction.response.edit_message(
            content=self.owner_view.prompt,
            view=TimezoneBrowserView.from_existing(self.owner_view),
        )


class ZoneSelect(discord.ui.Select):
    def __init__(self, owner_view):
        self.owner_view = owner_view
        row = 2 if owner_view.purpose == "setup" else 1
        zones = timezones_in_region(owner_view.region) if owner_view.region else []
        pages = max(1, (len(zones) + 24) // 25)
        start = owner_view.page * 25
        chunk = zones[start:start + 25]
        opts = [
            discord.SelectOption(label=zone[:100], value=zone, default=(zone == owner_view.timezone))
            for zone in chunk
        ]
        if not opts:
            opts = [discord.SelectOption(label="Selecciona primero una región", value="__none__")]
        placeholder = f"Zona horaria · página {owner_view.page + 1}/{pages}" if zones else "Zona horaria"
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=opts, disabled=not zones, row=row)

    async def callback(self, interaction):
        self.owner_view.timezone = self.values[0]
        await interaction.response.edit_message(
            content=self.owner_view.prompt,
            view=TimezoneBrowserView.from_existing(self.owner_view),
        )


class TimezoneBrowserView(discord.ui.View):
    def __init__(self, owner_id, purpose, language="es", region=None, timezone_name=None, page=None, saved_role_ids=None):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.purpose = purpose
        self.language = language_code(language)
        self.timezone = timezone_name
        self.region = region or (timezone_region(timezone_name) if timezone_name else None)
        self.page = 0 if page is None else page
        if page is None and timezone_name and self.region:
            zones = timezones_in_region(self.region)
            if timezone_name in zones:
                self.page = zones.index(timezone_name) // 25
        self.saved_role_ids = list(saved_role_ids or [])
        self.prompt = (
            "Selecciona el idioma del servidor y, por separado, una región y una zona horaria."
            if purpose == "setup"
            else "Selecciona una región y después la zona horaria que quieres guardar para tu usuario."
        )

        if purpose == "setup":
            self.add_item(SetupLanguageSelect(self))
        self.add_item(RegionSelect(self))
        self.add_item(ZoneSelect(self))

        zones = timezones_in_region(self.region) if self.region else []
        pages = max(1, (len(zones) + 24) // 25)
        if pages > 1:
            row = 3 if purpose == "setup" else 2
            prev = discord.ui.Button(label="◀ Anterior", style=discord.ButtonStyle.secondary, row=row, disabled=(page == 0))
            nxt = discord.ui.Button(label="Siguiente ▶", style=discord.ButtonStyle.secondary, row=row, disabled=(page >= pages - 1))
            prev.callback = lambda inter: self.turn_page(inter, -1)
            nxt.callback = lambda inter: self.turn_page(inter, 1)
            self.add_item(prev)
            self.add_item(nxt)

        row = 4 if purpose == "setup" else 3
        apply_button = discord.ui.Button(
            label="Continuar" if purpose == "setup" else "Guardar zona horaria",
            style=discord.ButtonStyle.primary,
            row=row,
        )
        apply_button.callback = self.apply
        self.add_item(apply_button)
        cancel = discord.ui.Button(label="Cancelar", style=discord.ButtonStyle.secondary, row=row)
        cancel.callback = self.cancel
        self.add_item(cancel)

    @classmethod
    def from_existing(cls, view):
        return cls(view.owner_id, view.purpose, view.language, view.region, view.timezone, view.page, view.saved_role_ids)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Este menú pertenece a otra persona.", ephemeral=True)
            return False
        if self.purpose == "setup" and not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Necesitas Gestionar servidor para configurar la app.", ephemeral=True)
            return False
        return True

    async def turn_page(self, interaction, delta):
        zones = timezones_in_region(self.region) if self.region else []
        pages = max(1, (len(zones) + 24) // 25)
        self.page = max(0, min(pages - 1, self.page + delta))
        await interaction.response.edit_message(content=self.prompt, view=TimezoneBrowserView.from_existing(self))

    async def apply(self, interaction):
        if not self.timezone or not self.region:
            return await interaction.response.send_message("Selecciona una región y una zona horaria para continuar.", ephemeral=True)
        if self.purpose == "setup":
            if not self.language:
                return await interaction.response.send_message("Selecciona el idioma predeterminado.", ephemeral=True)
            await interaction.response.edit_message(
                content="Selecciona los roles que deben quedar por encima de **Admin Eventos** y pulsa Aplicar configuración.",
                view=SetupRolesView(interaction, self.language, self.timezone, self.saved_role_ids),
            )
            return

        try:
            uid = str(interaction.user.id)
            await interaction.response.defer(ephemeral=True)
            await api("upsert_user_preferences", preferences={"id_usuario_discord": uid, "zona_horaria": self.timezone})
            current = await user_preferences(uid)
            user_preferences_cache[uid] = (
                asyncio.get_running_loop().time() + CACHE_SECONDS,
                {**current, "zona_horaria": self.timezone},
            )
            await interaction.edit_original_response(
                content=await tr(interaction.guild_id, "timezone.saved", "Tu zona horaria quedó guardada: **{zona_horaria}**.", zona_horaria=self.timezone, user_id=interaction.user.id),
                view=None,
            )
        except Exception as ex:
            log.exception("No se pudo guardar zona horaria")
            if interaction.response.is_done():
                await interaction.edit_original_response(content=f"No se pudo guardar la zona horaria: {ex}", view=None)
            else:
                await interaction.response.edit_message(content=f"No se pudo guardar la zona horaria: {ex}", view=None)

    async def cancel(self, interaction):
        await interaction.response.edit_message(content="Configuración cancelada.", view=None)


@bot.tree.command(name="idioma", description="Configura tu idioma individual para Events.xyz")
async def set_user_language(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    current = await user_preferences(interaction.user.id)
    view = LanguagePreferenceView(interaction.user.id, current.get("idioma_preferido") or "es")
    await interaction.followup.send("Elige tu idioma individual para Events.xyz.", view=view, ephemeral=True)


class LanguagePreferenceView(discord.ui.View):
    def __init__(self, owner_id, current_language):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.add_item(LanguagePreferenceSelect(self, current_language))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Este menú pertenece a otra persona.", ephemeral=True)
            return False
        return True


class LanguagePreferenceSelect(discord.ui.Select):
    def __init__(self, owner_view, current_language):
        self.owner_view = owner_view
        options = [
            discord.SelectOption(label=name, value=code, default=code == current_language)
            for name, code in LANGUAGE_CHOICES
        ]
        super().__init__(placeholder="Selecciona tu idioma", min_values=1, max_values=1, options=options)

    async def callback(self, interaction):
        language = self.values[0]
        uid = str(interaction.user.id)
        try:
            await interaction.response.defer(ephemeral=True)
            await api("upsert_user_preferences", preferences={"id_usuario_discord": uid, "idioma_preferido": language})
            current = await user_preferences(uid)
            user_preferences_cache[uid] = (
                asyncio.get_running_loop().time() + CACHE_SECONDS,
                {**current, "idioma_preferido": language},
            )
            label = next((name for name, code in LANGUAGE_CHOICES if code == language), language)
            await interaction.edit_original_response(
                content=await tr(interaction.guild_id, "language.saved", f"Idioma individual guardado: **{label}**.", lang=language),
                view=None,
            )
        except Exception as ex:
            log.exception("No se pudo guardar idioma")
            if interaction.response.is_done():
                await interaction.edit_original_response(content=f"No se pudo guardar el idioma: {ex}", view=None)
            else:
                await interaction.response.edit_message(content=f"No se pudo guardar el idioma: {ex}", view=None)


class ProtectedRolesSelect(discord.ui.RoleSelect):
    def __init__(self, owner_view, defaults):
        self.owner_view = owner_view
        super().__init__(
            placeholder="Roles que deben quedar sobre Admin Eventos",
            min_values=0,
            max_values=25,
            default_values=defaults[:25],
        )

    async def callback(self, interaction: discord.Interaction):
        self.owner_view.protected_role_ids = [
            str(role.id) for role in self.values
            if role != interaction.guild.default_role
        ]
        await interaction.response.edit_message(
            content="Roles protegidos actualizados. Pulsa **Aplicar configuración** para continuar.",
            view=self.owner_view,
        )


class SetupRolesView(discord.ui.View):
    def __init__(self, interaction, idioma, zona_horaria, saved_role_ids=None):
        super().__init__(timeout=300)
        self.owner_id = interaction.user.id
        self.idioma = idioma
        self.zona_horaria = zona_horaria
        self.protected_role_ids = [str(value) for value in (saved_role_ids or [])]
        defaults = [interaction.guild.get_role(int(value)) for value in self.protected_role_ids]
        defaults = [role for role in defaults if role and role != interaction.guild.default_role]
        self.add_item(ProtectedRolesSelect(self, defaults))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "Solo quien inició la configuración y tiene Gestionar servidor puede continuar.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Aplicar configuración", style=discord.ButtonStyle.primary, row=1)
    async def apply_setup(self, interaction, button):
        await interaction.response.defer(ephemeral=True)
        try:
            await configure_server(
                interaction,
                self.idioma,
                self.zona_horaria,
                self.protected_role_ids,
            )
        except Exception as ex:
            log.exception("No se pudo configurar el servidor")
            await interaction.edit_original_response(
                content=f"No se completó la configuración: {ex}", view=None
            )

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_setup(self, interaction, button):
        await interaction.response.edit_message(content="Configuración cancelada.", view=None)


@bot.tree.command(name="configurar-app", description="Crea categoría, canales y rol de Events.xyz")
@app_commands.guild_only()
async def configure(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        return await interaction.response.send_message(
            await tr(interaction.guild_id, "admin.manage_server.required", "Solo alguien con el permiso Gestionar servidor puede configurar la app.", user_id=interaction.user.id),
            ephemeral=True,
        )

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        saved = await config(interaction.guild_id)
        protected_ids = json.loads((saved or {}).get("roles_protegidos_ids") or "[]")
    except Exception:
        log.exception("No se pudo leer la configuración anterior del servidor")
        protected_ids = []
        saved = None

    saved_language = language_code((saved or {}).get("idioma"))
    saved_timezone = (saved or {}).get("zona_horaria") or "UTC"
    view = TimezoneBrowserView(
        interaction.user.id,
        "setup",
        language=saved_language,
        timezone_name=saved_timezone,
        saved_role_ids=protected_ids,
    )
    await interaction.followup.send(
        "Elige el idioma predeterminado del servidor. La región y la zona horaria se configuran en controles separados.",
        view=view,
        ephemeral=True,
    )


async def configure_server(
    interaction: discord.Interaction,
    idioma: str,
    resolved_tz: str,
    protected_role_ids,
):
    guild = interaction.guild
    bot_member = guild.me
    if bot_member is None or not bot_member.guild_permissions.manage_roles:
        raise RuntimeError("La app necesita Gestionar roles para asignar Admin Eventos y conservar la jerarquía.")
    role = discord.utils.get(guild.roles, name=ADMIN_ROLE)
    if not role:
        role = await guild.create_role(name=ADMIN_ROLE, reason="Events.xyz")

    protected_roles = [guild.get_role(int(value)) for value in protected_role_ids]
    protected_roles = [r for r in protected_roles if r and r != guild.default_role and r.id != role.id]
    bot_ceiling = max(
        (r for r in bot_member.roles if r.id != role.id and r != guild.default_role),
        key=lambda r: r.position,
        default=None,
    )
    if bot_ceiling is None:
        raise RuntimeError("Sube el rol de la app por encima de los roles que administrará y vuelve a configurar.")
    ceiling = min([bot_ceiling.position] + [r.position for r in protected_roles])
    target_position = ceiling - 1
    if target_position <= guild.default_role.position:
        raise RuntimeError("No hay espacio para ubicar Admin Eventos sobre los miembros. Ajusta la jerarquía de roles del servidor.")
    if role.position != target_position:
        await role.edit(position=target_position, reason="Events.xyz: establecer jerarquía de Admin Eventos")
    if role not in bot_member.roles:
        await bot_member.add_roles(role, reason="Events.xyz: asignar Admin Eventos al bot")

    category = discord.utils.get(guild.categories, name=CATEGORY)
    if not category:
        category = await guild.create_category(
            CATEGORY,
            overwrites={
                guild.default_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True)
            },
        )
    else:
        await category.edit(overwrites={
            guild.default_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True)
        })

    bot_member = guild.me
    everyone = guild.default_role

    admin_overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False),
        role: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, attach_files=True),
        bot_member: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, manage_messages=True),
    }
    info_overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False),
        bot_member: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True),
    }
    signup_overwrites = {
        everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, embed_links=True),
        bot_member: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, manage_messages=True, embed_links=True),
    }

    info_channel = discord.utils.get(category.text_channels, name=INFO) or await guild.create_text_channel(INFO, category=category, overwrites=info_overwrites)
    admin_topic = await tr(guild.id, "info.admin.commands", "Comandos: /evento, /add-admin, /null-admin, /zona-horaria e /idioma.", lang=idioma)
    signup_topic = await tr(guild.id, "info.signup.purpose", "Inscripciones públicas, /historial-events e /idioma.", lang=idioma)

    admin_channel = discord.utils.get(category.text_channels, name=ADMIN) or await guild.create_text_channel(ADMIN, category=category, overwrites=admin_overwrites, topic=admin_topic)
    signup_channel = discord.utils.get(category.text_channels, name=SIGNUPS) or await guild.create_text_channel(SIGNUPS, category=category, overwrites=signup_overwrites, topic=signup_topic)

    # Reconfigurar también repara permisos y descripciones de canales existentes.
    await info_channel.edit(category=category, overwrites=info_overwrites)
    await admin_channel.edit(category=category, overwrites=admin_overwrites, topic=admin_topic)
    await signup_channel.edit(category=category, overwrites=signup_overwrites, topic=signup_topic)

    await api(
        "upsert_server",
        server={
            "id_servidor": str(guild.id),
            "nombre_servidor": guild.name,
            "nombre_clan": guild.name,
            "zona_horaria": resolved_tz,
            "idioma": idioma,
            "id_categoria_eventos": str(category.id),
            "id_canal_admin_eventos": str(admin_channel.id),
            "id_canal_inscripciones": str(signup_channel.id),
            "id_canal_info_importante": str(info_channel.id),
            "id_rol_admin_eventos": str(role.id),
            "id_usuario_instalador": str(interaction.user.id),
            "roles_protegidos_ids": json.dumps([str(value) for value in protected_role_ids]),
            "permisos_confirmados": True,
            "estado_configuracion": "activo",
            "activo": True,
        },
    )
    server_cache.pop(str(guild.id), None)

    installer_id = str(interaction.user.id)
    installer_preferences = await user_preferences(installer_id)
    initial_preferences = {"id_usuario_discord": installer_id}
    if not installer_preferences.get("zona_horaria"):
        initial_preferences["zona_horaria"] = resolved_tz
    if not installer_preferences.get("idioma_preferido"):
        initial_preferences["idioma_preferido"] = idioma
    if len(initial_preferences) > 1:
        await api("upsert_user_preferences", preferences=initial_preferences)
        user_preferences_cache.pop(installer_id, None)

    info_posts = []
    info_posts.append((
        "El bot necesita conservar",
        await tr(guild.id, "setup.roles.hierarchy", "El bot necesita conservar la jerarquía adecuada sobre el rol **Admin Eventos**.", lang=idioma),
    ))
    admin_info = (
        "**" + await tr(guild.id, "info.admin.title", "⚙️ Administrar Eventos", lang=idioma) + "**\n"
        + await tr(guild.id, "info.admin.purpose", "En este canal se crean, editan, pausan o cancelan eventos; también se aceptan o rechazan invitaciones y se registran resultados.", lang=idioma) + "\n"
        + await tr(guild.id, "info.admin.commands", "Comandos disponibles: `/evento`, `/add-admin`, `/null-admin`, `/zona-horaria` e `/idioma`.", lang=idioma)
    )
    info_posts.append(("**⚙️ Administrar Eventos**", admin_info))

    signup_info = (
        "**" + await tr(guild.id, "info.signup.title", "✏️ Inscripciones", lang=idioma) + "**\n"
        + await tr(guild.id, "info.signup.purpose", "Aquí se publican eventos aceptados. Todos pueden inscribirse, usar `/historial-events` y cambiar su `/idioma`.", lang=idioma) + "\n"
        + await tr(guild.id, "info.signup.username_required", "El nombre de usuario en el juego es obligatorio para el registro de récords y el ranking.", lang=idioma)
    )
    info_posts.append(("**✏️ Inscripciones**", signup_info))

    info_posts.append(("Las horas se muestran", 
        await tr(guild.id, "info.timezone", "Las horas se muestran según la zona local de la configuración individual de tu Discord.", lang=idioma)
        + "\n"
        + await tr(guild.id, "info.delete_message", "Borrar un mensaje de evento no cancela el evento.", lang=idioma)
    ))

    results_info = (
        await tr(guild.id, "info.results.timeline", "Los administradores reciben avisos si faltan resultados.", lang=idioma) + "\n"
        + await tr(guild.id, "info.results.extension", "Se puede aplazar el plazo una hora; después se ofrece adoptar el evento.", lang=idioma) + "\n"
        + await tr(guild.id, "info.results.rescue", "La persona que acepte registrar resultados recibe permiso temporal por 30 minutos.", lang=idioma) + "\n"
        + await tr(guild.id, "info.results.penalty", "Un evento inconcluso aplica una sanción de 7 días.", lang=idioma) + "\n"
        + await tr(guild.id, "info.results.reward", "Se puede otorgar una bonificación bajo las condiciones del sistema.", lang=idioma)
    )
    info_posts.append(("Los administradores reciben avisos", results_info))

    existing_messages = [m async for m in info_channel.history(limit=100) if m.author.id == bot.user.id]
    # Retira el aviso antiguo que pedía tocar permisos y podía inducir a desconfigurar el servidor.
    for old in existing_messages:
        if old.content.startswith("Ya puedes quitarle"):
            try:
                await old.delete()
            except discord.HTTPException:
                log.warning("No se pudo retirar el aviso de permisos antiguo")
    for prefix, text in info_posts:
        old = next((m for m in existing_messages if m.content.startswith(prefix)), None)
        if old:
            await old.edit(content=text)
        else:
            existing_messages.append(await info_channel.send(text))

    await interaction.edit_original_response(
        content=await tr(
            guild.id,
            "admin.configure.done",
            "Configuración lista: {info}, {admin}, {inscripciones}. Asigna miembros al rol Admin Eventos.",
            info=info_channel.mention,
            admin=admin_channel.mention,
            inscripciones=signup_channel.mention,
            lang=idioma,
        ),
        view=None,
    )


@bot.tree.command(name="add-admin", description="Asigna el rol Admin Eventos")
@app_commands.guild_only()
async def add_admin(interaction: discord.Interaction, miembro: discord.Member):
    if not await is_event_admin(interaction):
        return
    if not await is_admin_channel(interaction):
        return await interaction.response.send_message(
            await tr(interaction.guild_id, "admin.command.channel", f"Usa este comando en el canal {ADMIN}.", user_id=interaction.user.id),
            ephemeral=True,
        )

    role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
    if role:
        await miembro.add_roles(role, reason=f"Asignado por {interaction.user}")

    await interaction.response.send_message(
        await tr(interaction.guild_id, "admin.add.success", "Rol asignado a {miembro}.", miembro=miembro.mention, user_id=interaction.user.id)
    )


@bot.tree.command(name="null-admin", description="Quita el rol Admin Eventos")
@app_commands.guild_only()
async def null_admin(interaction: discord.Interaction, miembro: discord.Member):
    if not await is_event_admin(interaction):
        return
    if not await is_admin_channel(interaction):
        return await interaction.response.send_message(
            await tr(interaction.guild_id, "admin.command.channel", f"Usa este comando en el canal {ADMIN}.", user_id=interaction.user.id),
            ephemeral=True,
        )

    role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
    if role and role in miembro.roles:
        await miembro.remove_roles(role, reason=f"Retirado por {interaction.user}")

    await interaction.response.send_message(
        await tr(interaction.guild_id, "admin.remove.success", "Rol retirado a {miembro}.", miembro=miembro.mention, user_id=interaction.user.id)
    )


@bot.tree.command(name="zona-horaria", description="Configura tu zona horaria para crear eventos")
@app_commands.guild_only()
async def set_timezone(interaction: discord.Interaction):
    if not await is_event_admin(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not await is_admin_channel(interaction):
        return await interaction.followup.send(
            await tr(interaction.guild_id, "admin.command.channel", f"Usa este comando en el canal {ADMIN}.", user_id=interaction.user.id),
            ephemeral=True,
        )

    server_cfg = await config(interaction.guild_id)
    if not server_cfg:
        return await interaction.followup.send(
            await tr(interaction.guild_id, "timezone.setup_first", "Ejecuta /configurar-app primero.", user_id=interaction.user.id),
            ephemeral=True,
        )

    current = await user_preferences(interaction.user.id)
    view = TimezoneBrowserView(
        interaction.user.id,
        "user_timezone",
        timezone_name=current.get("zona_horaria") or server_cfg.get("zona_horaria") or "UTC",
    )
    await interaction.followup.send(
        "Elige una región y luego la zona horaria que se aplicará solo a tu usuario.",
        view=view,
        ephemeral=True,
    )


@bot.tree.command(name="servidores-eventos", description="Muestra servidores conectados disponibles para invitar")
@app_commands.guild_only()
async def servers(interaction: discord.Interaction):
    if not await is_event_admin(interaction):
        return
    rows = await api("list_servers", exclude_id=str(interaction.guild_id))
    text = "\n".join(
        f"{s.get('nombre_clan') or s['nombre_servidor']} - {s['id_servidor']}"
        for s in rows
    ) or await tr(interaction.guild_id, "servers.none", "No hay otros servidores configurados.", user_id=interaction.user.id)

    await interaction.response.send_message(text[:1900], ephemeral=True)


@bot.tree.command(name="evento", description="Prepara un evento interno o entre clanes mediante menús interactivos")
@app_commands.guild_only()
async def create_event(interaction: discord.Interaction):
    if not await is_event_admin(interaction):
        return
    if not await is_admin_channel(interaction):
        return await interaction.response.send_message(
            await tr(interaction.guild_id, "admin.command.channel", f"Usa este comando en el canal {ADMIN}.", user_id=interaction.user.id),
            ephemeral=True,
        )

    sanction = await check_server_sanction(interaction.guild_id)
    if sanction:
        return await interaction.response.send_message(
            "Este servidor tiene una sanción activa y no puede crear eventos hasta que finalice.",
            ephemeral=True,
        )

    server_cfg = await config(interaction.guild_id)
    if not server_cfg:
        return await interaction.response.send_message(
            await tr(interaction.guild_id, "timezone.setup_first", "Ejecuta /configurar-app primero.", user_id=interaction.user.id),
            ephemeral=True,
        )

    server_cfg = await config(interaction.guild_id)
    if not server_cfg:
        return await interaction.response.send_message(
            await tr(interaction.guild_id, "timezone.setup_first", "Ejecuta /configurar-app primero.", user_id=interaction.user.id),
            ephemeral=True,
        )

    draft = EventDraft(interaction)
    await interaction.response.send_message(
        "1 · Selecciona el tipo de evento. Luego elegirás modalidad, mapa y demás opciones; los datos escritos se pedirán al final para revisar todo antes de publicar.",
        view=EventTypePickerView(draft),
        ephemeral=True,
    )


@bot.tree.command(name="historial-events", description="Consulta el historial público de eventos")
@app_commands.autocomplete(filtro=autocomplete_history_filter)
async def history(
    interaction: discord.Interaction,
    filtro: str,
    modalidad: str = "",
    fecha_desde: str = "",
    fecha_hasta: str = "",
):
    await interaction.response.defer(thinking=True)
    filters = {}

    if filtro == "servidor" and interaction.guild_id:
        filters["id_servidor_creador"] = str(interaction.guild_id)
    if filtro == "modalidad" and modalidad:
        filters["modalidad"] = modalidad
    if filtro == "fechas":
        if fecha_desde:
            filters["fecha_desde"] = fecha_desde
        if fecha_hasta:
            filters["fecha_hasta"] = fecha_hasta

    try:
        events = await api("history", filters=filters)
        lines = []
        for ev in events[:30]:
            lines.append(
                await tr(
                    interaction.guild_id,
                    "history.event_line",
                    "{nombre_evento} | {modalidad} | {estado} — {fecha_hora_inicio}",
                    nombre_evento=ev.get("nombre_evento", "Evento"),
                    modalidad=f"{ev.get('modalidad', '')} ({ev.get('mapa', '')} - {ev.get('juego', '')})",
                    estado=ev.get("estado", ""),
                    fecha_hora_inicio=ev.get("fecha_hora_inicio", "Sin fecha"),
                    user_id=interaction.user.id,
                )
            )

        if not lines:
            lines = [await tr(interaction.guild_id, "history.empty", "No hay eventos para ese filtro.", user_id=interaction.user.id)]

        text = "\n\n".join(lines)
        for pos in range(0, len(text), 1850):
            await interaction.followup.send(text[pos:pos + 1850])

    except Exception as ex:
        await interaction.followup.send(
            await tr(interaction.guild_id, "history.error", "Error consultando historial: {error}", error=ex, user_id=interaction.user.id)
        )


async def health(_request):
    return web.json_response({"ok": True, "service": "Events.xyz"})


async def main():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    log.info("Health endpoint activo en el puerto %s", port)

    try:
        async with bot:
            await bot.start(TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
