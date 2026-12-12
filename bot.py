"""Events.xyz Discord bot. Sheets are the source of configuration and state."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
LANGS = {"es", "en", "ru", "pt_br", "ro"}
LANG_NAMES = {"es": "Español", "en": "English", "ru": "Русский", "pt_br": "Português (Brasil)", "ro": "Română"}
ADMIN_ROLE = "Admin Eventos"
CATEGORY = "🏁 Eventos 🏁"
CHANNEL_INFO = "⚠️-info-importante"
CHANNEL_ADMIN = "⚙️-administrar-eventos"
CHANNEL_SIGNUPS = "✏️-inscripciones"
CACHE_SECONDS = 240
session: aiohttp.ClientSession | None = None
translation_rows: tuple[float, dict[str, dict]] = (0, {})
preference_cache: dict[str, tuple[float, dict]] = {}
server_cache: dict[str, tuple[float, dict]] = {}
hierarchy_alerted: set[int] = set()

TZ_GROUPS = {
    "north_america": [("Los Angeles", "America/Los_Angeles"), ("Vancouver", "America/Vancouver"), ("Ciudad de México", "America/Mexico_City"), ("Chicago", "America/Chicago"), ("San José", "America/Costa_Rica"), ("Washington D.C.", "America/New_York"), ("Ottawa", "America/Toronto"), ("La Habana", "America/Havana"), ("Panamá", "America/Panama")],
    "south_america": [("Bogotá", "America/Bogota"), ("Quito", "America/Guayaquil"), ("Lima", "America/Lima"), ("Santiago", "America/Santiago"), ("La Paz", "America/La_Paz"), ("Caracas", "America/Caracas"), ("Asunción", "America/Asuncion"), ("Buenos Aires", "America/Argentina/Buenos_Aires"), ("Brasilia", "America/Sao_Paulo"), ("Montevideo", "America/Montevideo")],
    "europe_africa": [("Londres", "Europe/London"), ("Dublín", "Europe/Dublin"), ("Lisboa", "Europe/Lisbon"), ("Reikiavik", "Atlantic/Reykjavik"), ("Rabat", "Africa/Casablanca"), ("Madrid", "Europe/Madrid"), ("París", "Europe/Paris"), ("Berlín", "Europe/Berlin"), ("Roma", "Europe/Rome"), ("Argel", "Africa/Algiers"), ("Atenas", "Europe/Athens"), ("Helsinki", "Europe/Helsinki"), ("El Cairo", "Africa/Cairo"), ("Johannesburgo", "Africa/Johannesburg")],
    "middle_east_africa": [("Moscú", "Europe/Moscow"), ("Riad", "Asia/Riyadh"), ("Nairobi", "Africa/Nairobi"), ("Bagdad", "Asia/Baghdad"), ("Abu Dabi", "Asia/Dubai"), ("Mascate", "Asia/Muscat")],
    "asia": [("Nueva Delhi", "Asia/Kolkata"), ("Colombo", "Asia/Colombo"), ("Bangkok", "Asia/Bangkok"), ("Yakarta", "Asia/Jakarta"), ("Hanói", "Asia/Ho_Chi_Minh"), ("Pekín", "Asia/Shanghai"), ("Singapur", "Asia/Singapore"), ("Manila", "Asia/Manila"), ("Taipéi", "Asia/Taipei"), ("Perth", "Australia/Perth"), ("Tokio", "Asia/Tokyo"), ("Seúl", "Asia/Seoul")],
    "oceania": [("Sídney", "Australia/Sydney"), ("Puerto Moresby", "Pacific/Port_Moresby"), ("Wellington", "Pacific/Auckland"), ("Suva", "Pacific/Fiji"), ("Apia", "Pacific/Apia"), ("Nuku'alofa", "Pacific/Tongatapu")],
}
TZ_REGION_LABELS = {
    "es": ["América del Norte y Central", "América del Sur", "Europa y África occidental/central", "Medio Oriente y África oriental", "Asia meridional, central y oriental", "Oceanía y Pacífico"],
    "en": ["North and Central America", "South America", "Europe and western/central Africa", "Middle East and eastern Africa", "South, Central and East Asia", "Oceania and the Pacific"],
    "ru": ["Северная и Центральная Америка", "Южная Америка", "Европа и Западная/Центральная Африка", "Ближний Восток и Восточная Африка", "Южная, Центральная и Восточная Азия", "Океания и Тихий океан"],
    "pt_br": ["América do Norte e Central", "América do Sul", "Europa e África Ocidental/Central", "Oriente Médio e África Oriental", "Sul, Centro e Leste da Ásia", "Oceania e Pacífico"],
    "ro": ["America de Nord și Centrală", "America de Sud", "Europa și Africa de Vest/Centrală", "Orientul Mijlociu și Africa de Est", "Asia de Sud, Centrală și de Est", "Oceania și Pacific"],
}
TZ_REGION_KEYS = list(TZ_GROUPS)


def lang_code(value: str | None) -> str:
    value = str(value or "es").lower().replace("-", "_")
    if value.startswith("pt"):
        return "pt_br"
    return value if value in LANGS else "es"


class ApiError(RuntimeError):
    pass


async def api(action: str, **payload):
    if not session or session.closed:
        raise ApiError("La conexión con la base de datos no está disponible.")
    try:
        async with session.post(SHEETS_URL, json={"token": SHEETS_SECRET, "action": action, **payload}, timeout=aiohttp.ClientTimeout(total=25)) as response:
            body = await response.json(content_type=None)
            if response.status >= 400 or not body.get("ok"):
                raise ApiError(str(body.get("error") or f"HTTP {response.status}"))
            return body.get("data")
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise ApiError("No se pudo conectar con la base de datos.") from exc


async def config(guild_id: int | str, fresh: bool = False) -> dict:
    key = str(guild_id)
    now = asyncio.get_running_loop().time()
    cached = server_cache.get(key)
    if not fresh and cached and cached[0] > now:
        return cached[1]
    result = await api("get_server", id_servidor=key)
    result = result or {}
    server_cache[key] = (now + CACHE_SECONDS, result)
    return result


async def preferences(user_id: int | str) -> dict:
    key = str(user_id)
    now = asyncio.get_running_loop().time()
    cached = preference_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    result = await api("get_user_preferences", id_usuario_discord=key)
    result = result or {}
    preference_cache[key] = (now + CACHE_SECONDS, result)
    return result


async def language(guild_id=None, user_id=None, locale=None) -> str:
    if user_id:
        pref = await preferences(user_id)
        if pref.get("idioma_preferido"):
            return lang_code(pref["idioma_preferido"])
    if locale:
        loc = str(locale).lower()
        for code in LANGS:
            if loc.startswith(code.split("_")[0]):
                return code
    if guild_id:
        cfg = await config(guild_id)
        return lang_code(cfg.get("idioma"))
    return "es"


def cached_language(guild_id=None, user_id=None, locale=None) -> str:
    if user_id:
        cached = preference_cache.get(str(user_id))
        if cached and cached[0] > asyncio.get_running_loop().time() and cached[1].get("idioma_preferido"):
            return lang_code(cached[1]["idioma_preferido"])
    if locale:
        raw = str(locale).lower().replace("-", "_")
        if raw.startswith("pt"):
            return "pt_br"
        short = raw.split("_")[0]
        if short in LANGS:
            return short
    if guild_id:
        cached = server_cache.get(str(guild_id))
        if cached and cached[0] > asyncio.get_running_loop().time():
            return lang_code(cached[1].get("idioma"))
    return "es"


async def translations(force=False) -> dict[str, dict]:
    global translation_rows
    now = asyncio.get_running_loop().time()
    if not force and translation_rows[0] > now:
        return translation_rows[1]
    rows = await api("list_translations")
    mapping = {str(row.get("clave")): row for row in rows or [] if row.get("clave")}
    translation_rows = (now + CACHE_SECONDS, mapping)
    return mapping


class FormatValues(dict):
    def __missing__(self, key):
        return "{" + key + "}"


async def tr(guild_id, key: str, fallback: str | None = None, *, user_id=None, locale=None, lang=None, **values) -> str:
    code = lang_code(lang) if lang else await language(guild_id, user_id, locale)
    try:
        row = (await translations()).get(key, {})
    except ApiError:
        row = {}
    value = row.get(code) or row.get("es") or fallback or key
    if row and not row.get(code):
        log.warning("Translation missing: key=%s language=%s", key, code)
    try:
        return str(value).format_map(FormatValues(values))
    except (ValueError, TypeError):
        return str(value)


async def catalog(guild_id=None, user_id=None, locale=None) -> list[dict]:
    rows = await api("list_maps")
    code = await language(guild_id, user_id, locale)
    modality_col = f"modalidad_{code}"
    cooked = []
    for row in rows or []:
        modality = str(row.get(modality_col) or row.get("modalidad_es") or "").strip()
        game = str(row.get("juego") or "").strip()
        map_general = str(row.get("mapa_general") or "").strip()
        if not modality or not game or not map_general:
            continue
        cooked.append({**row, "_mode": modality, "_map": str(row.get("mapa_cirílico") if code == "ru" else map_general), "_canonical_map": map_general})
    return cooked


def parse_event_datetime(date_text: str, time_text: str, zone_name: str) -> tuple[datetime, list[datetime]]:
    try:
        naive = datetime.strptime(f"{date_text.strip()} {time_text.strip()}", "%d/%m/%Y %H:%M")
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Usa fecha DD/MM/AAAA, hora HH:MM y una zona horaria válida.") from exc
    candidates = []
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=zone, fold=fold)
        roundtrip = candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if roundtrip == naive and all(candidate.utcoffset() != saved.utcoffset() for saved in candidates):
            candidates.append(candidate)
    if not candidates:
        raise ValueError("Esa hora local no existe por el cambio de horario. Elige otra hora.")
    if len(candidates) > 1:
        return naive, candidates
    if candidates[0].astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise ValueError("La fecha y hora deben ser futuras.")
    return candidates[0], []


def as_datetime(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def event_id_from(message: discord.Message) -> str | None:
    for embed in message.embeds:
        footer = embed.footer.text or ""
        match = re.search(r"event_id:([\w-]+)", footer)
        if match:
            return match.group(1)
    return None


def int_field(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return 0


async def interaction_error(interaction: discord.Interaction, key="error.generic", fallback="No se pudo completar la acción."):
    text = await tr(interaction.guild_id, key, fallback, user_id=interaction.user.id, locale=interaction.locale)
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


async def check_admin(interaction: discord.Interaction, *, channel=True) -> tuple[bool, dict]:
    if not interaction.guild or not interaction.guild_id:
        await interaction_error(interaction, "error.guild_only", "Este comando solo se usa dentro de un servidor.")
        return False, {}
    try:
        cfg = await config(interaction.guild_id)
    except ApiError:
        await interaction_error(interaction, "error.sheet_unavailable", "La configuración no está disponible. Intenta más tarde.")
        return False, {}
    role_id = int_field(cfg.get("id_rol_admin_eventos"))
    role = interaction.guild.get_role(role_id) if role_id else None
    is_owner = interaction.user.id == interaction.guild.owner_id
    if not cfg or not role or (not is_owner and role not in getattr(interaction.user, "roles", [])):
        await interaction_error(interaction, "admin.role.required", "Necesitas el rol **Admin Eventos**.")
        return False, cfg
    if channel and str(interaction.channel_id) != str(cfg.get("id_canal_admin_eventos")):
        await interaction_error(interaction, "admin.command.channel", f"Usa este comando en el canal {CHANNEL_ADMIN}.")
        return False, cfg
    return True, cfg


class EventsBot(commands.Bot):
    async def setup_hook(self):
        global session
        session = aiohttp.ClientSession()
        self.add_view(SignupView())
        self.add_view(InviteView())
        self.add_view(CompletionView())
        self.add_view(FinalReviewView())
        try:
            log.info("Sheet schema: %s", await api("health"))
            await translations(force=True)
        except Exception:
            log.exception("Events.xyz inició en modo seguro: no pudo validar la API de Apps Script")
        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        lifecycle_loop.start()

    async def close(self):
        if lifecycle_loop.is_running():
            lifecycle_loop.cancel()
        if session and not session.closed:
            await session.close()
        await super().close()


intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # Requerido para detectar imágenes de resultados en el canal admin.
bot = EventsBot(command_prefix="!", intents=intents)


class OwnedView(discord.ui.View):
    def __init__(self, owner_id: int, timeout=300):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(await tr(interaction.guild_id, "interaction.owner_only", "Este panel pertenece a otra persona.", user_id=interaction.user.id), ephemeral=True)
            return False
        return True


class LanguageSelect(discord.ui.Select):
    def __init__(self, owner_view, selected="es"):
        self.owner_view = owner_view
        super().__init__(placeholder="Idioma / Language / Язык", min_values=1, max_values=1, options=[discord.SelectOption(label=LANG_NAMES[c], value=c, default=c == selected) for c in ("es","en","ru","pt_br","ro")])

    async def callback(self, interaction):
        self.owner_view.selected_language = self.values[0]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "language.confirm", "Idioma seleccionado: **{idioma}**.", idioma=LANG_NAMES[self.values[0]], user_id=interaction.user.id), view=LanguageSaveView(interaction.user.id, self.values[0]))


class LanguageSaveView(OwnedView):
    def __init__(self, owner_id, selected):
        super().__init__(owner_id, 180)
        self.selected = selected

    @discord.ui.button(label="Guardar / Save", style=discord.ButtonStyle.success)
    async def save(self, interaction, _):
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            await api("upsert_user_preferences", preferences={"id_usuario_discord": str(interaction.user.id), "idioma_preferido": self.selected})
            preference_cache.pop(str(interaction.user.id), None)
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "language.saved", "Idioma guardado: **{idioma}**.", idioma=LANG_NAMES[self.selected], lang=self.selected), view=None)
        except ApiError:
            await interaction_error(interaction, "error.save_failed", "No se pudo guardar el idioma. No se modificó tu preferencia.")


@bot.tree.command(name="language", description="Choose the language for your private app messages")
async def language_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    try:
        code = await language(interaction.guild_id, interaction.user.id, interaction.locale)
    except ApiError:
        code = cached_language(interaction.guild_id, interaction.user.id, interaction.locale)
    await interaction.edit_original_response(content=await tr(interaction.guild_id, "language.prompt", "Selecciona tu idioma.", user_id=interaction.user.id), view=LanguageView(interaction.user.id, code))


class LanguageView(OwnedView):
    def __init__(self, owner_id, selected):
        super().__init__(owner_id, 180)
        self.add_item(LanguageSelect(self, selected))


class SignupModal(discord.ui.Modal):
    def __init__(self, event_id, language_code, current="", edit=False):
        super().__init__(title="Inscripción al evento" if not edit else "Editar inscripción", timeout=300)
        self.event_id, self.code, self.edit = event_id, language_code, edit
        self.name = discord.ui.TextInput(label="Nombre de inscripción (nombre en el juego)", max_length=80, required=True, default=current or None, placeholder="Nombre en el juego")
        self.add_item(self.name)

    async def on_submit(self, interaction):
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            event = await api("get_event", id_evento=self.event_id)
            if not event:
                return await interaction_error(interaction, "event.not_available", "Este evento ya no está disponible.")
            payload = {"id_evento": self.event_id, "id_servidor_participante": str(interaction.guild_id), "nombre_servidor": interaction.guild.name, "nombre_usuario_juego": self.name.value.strip(), "id_usuario_discord": str(interaction.user.id)}
            if self.edit:
                await api("update_signup", participant=payload)
            else:
                await api("register", participant=payload)
            await interaction.followup.send(await tr(interaction.guild_id, "signup.confirmed", "{nombre}, tu inscripción quedó registrada.", nombre=discord.utils.escape_markdown(self.name.value.strip()), user_id=interaction.user.id), view=SignupActionsView(interaction.user.id, self.event_id, self.name.value.strip(), self.code), ephemeral=True)
        except ApiError as exc:
            key = "signup.closed" if "inscripciones_cerradas" in str(exc) else "signup.error"
            await interaction_error(interaction, key, "No se pudo registrar la inscripción. Comprueba que el evento siga abierto e inténtalo otra vez.")
        except Exception:
            log.exception("Error registrando inscripción")
            await interaction_error(interaction, "signup.error", "No se pudo registrar la inscripción.")


class SignupView(discord.ui.View):
    def __init__(self, label="Inscribirme"):
        super().__init__(timeout=None)
        self.add_item(SignupButton(label))


class SignupButton(discord.ui.Button):
    def __init__(self, label="Inscribirme"):
        super().__init__(label=label[:80], style=discord.ButtonStyle.primary, custom_id="events:signup")

    async def callback(self, interaction):
        event_id = event_id_from(interaction.message)
        if not event_id:
            return await interaction_error(interaction, "signup.no_event_id", "No pude identificar el evento de esta publicación.")
        code = cached_language(interaction.guild_id, interaction.user.id, interaction.locale)
        await interaction.response.send_modal(SignupModal(event_id, code))


class SignupActionsView(OwnedView):
    def __init__(self, owner_id, event_id, current, code):
        super().__init__(owner_id, 600)
        self.event_id, self.current, self.code = event_id, current, code

    @discord.ui.button(label="Editar", style=discord.ButtonStyle.secondary)
    async def edit_signup(self, interaction, _):
        await interaction.response.send_modal(SignupModal(self.event_id, self.code, self.current, True))

    @discord.ui.button(label="Cancelar inscripción", style=discord.ButtonStyle.danger)
    async def cancel_signup(self, interaction, _):
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "signup.cancel.confirm", "¿Cancelar tu inscripción?", user_id=interaction.user.id), view=CancelSignupView(self.owner_id, self.event_id))


class CancelSignupView(OwnedView):
    def __init__(self, owner_id, event_id):
        super().__init__(owner_id, 180); self.event_id = event_id

    @discord.ui.button(label="Confirmar cancelación", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, _):
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            await api("unregister", id_evento=self.event_id, id_usuario_discord=str(interaction.user.id))
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "signup.cancelled", "Inscripción cancelada.", user_id=interaction.user.id), view=None)
        except ApiError:
            await interaction_error(interaction, "signup.error", "No se pudo cancelar; las inscripciones pueden haber cerrado.")

    @discord.ui.button(label="Volver", style=discord.ButtonStyle.secondary)
    async def back(self, interaction, _):
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "signup.confirmed", "Tu inscripción sigue activa.", user_id=interaction.user.id), view=None)


class InviteView(discord.ui.View):
    def __init__(self, lang="es"):
        super().__init__(timeout=None)
        self.add_item(InviteButton(True, lang)); self.add_item(InviteButton(False, lang))


class InviteButton(discord.ui.Button):
    def __init__(self, accept, lang="es"):
        self.accept = accept
        label = {"es": "Aceptar" if accept else "Rechazar", "en": "Accept" if accept else "Reject", "ru": "Принять" if accept else "Отклонить", "pt_br": "Aceitar" if accept else "Recusar", "ro": "Acceptă" if accept else "Respinge"}[lang_code(lang)]
        super().__init__(label=label, style=discord.ButtonStyle.success if accept else discord.ButtonStyle.danger, custom_id="events:invite:accept" if accept else "events:invite:reject")

    async def callback(self, interaction):
        event_id = event_id_from(interaction.message)
        if not event_id or not interaction.guild_id:
            return await interaction_error(interaction, "event.not_available", "Esta invitación ya no está disponible.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, cfg = await check_admin(interaction)
        if not ok: return
        try:
            event = await api("get_event", id_evento=event_id)
            parts = await api("list_clan_participations", id_evento=event_id)
            part = next((p for p in parts or [] if str(p.get("id_servidor")) == str(interaction.guild_id)), None)
            if not event or not part or part.get("estado_participacion") != "pendiente":
                return await interaction_error(interaction, "invite.no_longer_pending", "La invitación ya fue respondida o venció.")
            if not self.accept:
                await api("update_clan_participation", id_evento=event_id, id_servidor=str(interaction.guild_id), patch={"estado_participacion": "rechazado", "id_usuario_decision": str(interaction.user.id)})
                await interaction.message.edit(view=None)
                return await interaction.followup.send(await tr(interaction.guild_id, "invite.rejected", "Invitación rechazada.", user_id=interaction.user.id), ephemeral=True)
            signup = interaction.guild.get_channel(int_field(cfg.get("id_canal_inscripciones")))
            if not signup or not signup.permissions_for(interaction.guild.me).send_messages:
                return await interaction_error(interaction, "invite.signup_channel_missing", "No pude publicar el evento en el canal de inscripciones. Revisa el canal configurado y vuelve a intentarlo.")
            await api("update_clan_participation", id_evento=event_id, id_servidor=str(interaction.guild_id), patch={"estado_participacion": "aceptado", "id_usuario_decision": str(interaction.user.id), "fecha_hora_decision": datetime.now(timezone.utc).isoformat()})
            confirmed = json_list(event.get("servidores_confirmados_ids"))
            if str(interaction.guild_id) not in confirmed: confirmed.append(str(interaction.guild_id))
            await api("update_event", id_evento=event_id, patch={"servidores_confirmados_ids": confirmed, "estado": "publicado"})
            try:
                await publish_to_server(event, interaction.guild, cfg)
            except Exception:
                await api("update_clan_participation", id_evento=event_id, id_servidor=str(interaction.guild_id), patch={"estado_participacion": "pendiente", "id_usuario_decision": "", "fecha_hora_decision": ""})
                confirmed = [x for x in confirmed if x != str(interaction.guild_id)]
                await api("update_event", id_evento=event_id, patch={"servidores_confirmados_ids": confirmed})
                raise
            await interaction.message.edit(view=None)
            await interaction.followup.send(await tr(interaction.guild_id, "invite.accepted", "Invitación aceptada y evento publicado en Inscripciones.", user_id=interaction.user.id), ephemeral=True)
        except Exception:
            log.exception("Error procesando invitación %s en servidor %s", event_id, interaction.guild_id)
            await interaction_error(interaction, "invite.accept.error", "No se pudo procesar la invitación; puedes reintentar si sigue pendiente.")


def json_list(value) -> list[str]:
    if isinstance(value, list): return [str(v) for v in value]
    try: return [str(v) for v in json.loads(value or "[]")]
    except (ValueError, TypeError): return []


async def event_embed(event: dict, guild_id: int, *, language_code_override=None) -> discord.Embed:
    code = lang_code(language_code_override) if language_code_override else await language(guild_id)
    rows = await api("list_maps")
    row = next((r for r in rows or [] if str(r.get("juego")) == str(event.get("juego")) and str(r.get("mapa_general")) == str(event.get("mapa")) and str(r.get("modalidad_es")) == str(event.get("modalidad"))), {})
    modality = row.get(f"modalidad_{code}") or row.get("modalidad_es") or event.get("modalidad")
    map_name = row.get("mapa_cirílico") if code == "ru" else row.get("mapa_general")
    embed = discord.Embed(title=str(event.get("nombre_evento") or "Evento")[:256], color=0xC63D4D)
    kind = await tr(guild_id, "event.type.internal" if event.get("tipo_evento") == "interno" else "event.type.clans", "Evento Interno" if event.get("tipo_evento") == "interno" else "Evento Entre Clanes", lang=code)
    embed.set_author(name=kind)
    embed.add_field(name=await tr(guild_id, "event.field.mode", "Modalidad", lang=code), value=str(modality or "—"), inline=True)
    embed.add_field(name=await tr(guild_id, "event.field.map", "Mapa", lang=code), value=f"{map_name or event.get('mapa')} ({event.get('juego')})", inline=True)
    dt = as_datetime(event.get("fecha_hora_inicio"))
    if dt:
        ts = int(dt.timestamp()); embed.add_field(name=await tr(guild_id, "event.field.start", "Fecha y hora", lang=code), value=f"<t:{ts}:F> · <t:{ts}:R>", inline=False)
    if event.get("descripcion"):
        embed.add_field(name=await tr(guild_id, "event.field.description", "Descripción", lang=code), value=str(event["descripcion"])[:1024], inline=False)
    if event.get("nombre_servidor_creador"):
        embed.add_field(name=await tr(guild_id, "event.field.management", "Servidor organizador", lang=code), value=str(event["nombre_servidor_creador"]), inline=False)
    embed.set_footer(text=f"event_id:{event.get('id_evento')}")
    return embed


async def find_message(channel, message_id):
    if not channel or not message_id: return None
    try: return await channel.fetch_message(int(message_id))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError): return None


async def publish_to_server(event: dict, guild: discord.Guild, cfg: dict):
    parts = await api("list_clan_participations", id_evento=event["id_evento"])
    part = next((p for p in parts or [] if str(p.get("id_servidor")) == str(guild.id)), {})
    channel = guild.get_channel(int_field(cfg.get("id_canal_inscripciones")))
    if not channel: raise ApiError("El canal de inscripciones no está configurado.")
    old = await find_message(channel, part.get("id_mensaje_evento"))
    if old:
        await old.edit(embed=await event_embed(event, guild.id), view=SignupView(await tr(guild.id, "signup.button.signup", "Inscribirme", lang=cfg.get("idioma"))))
        message = old
    else:
        message = await channel.send(embed=await event_embed(event, guild.id), view=SignupView(await tr(guild.id, "signup.button.signup", "Inscribirme", lang=cfg.get("idioma"))))
    await api("upsert_clan_participation", participation={**part, "id_evento": event["id_evento"], "id_servidor": str(guild.id), "nombre_servidor": guild.name, "estado_participacion": "publicado", "id_canal_inscripciones": str(channel.id), "id_mensaje_evento": str(message.id), "fecha_hora_publicacion": datetime.now(timezone.utc).isoformat()})


async def find_or_send_manual(channel: discord.TextChannel, key: str, body: str):
    footer = f"manual:{key}"
    async for msg in channel.history(limit=100):
        if msg.author.id == bot.user.id and msg.embeds and (msg.embeds[0].footer.text or "") == footer:
            embed = discord.Embed(description=body[:4000], color=0xC63D4D); embed.set_footer(text=footer)
            await msg.edit(embed=embed); return msg
    embed = discord.Embed(description=body[:4000], color=0xC63D4D); embed.set_footer(text=footer)
    return await channel.send(embed=embed)


async def build_server_resources(guild: discord.Guild, actor: discord.Member, code: str, zone: str, protected_ids: list[str]):
    me = guild.me
    if not me or not me.guild_permissions.manage_channels or not me.guild_permissions.manage_roles:
        raise ApiError("Faltan permisos Gestionar canales y Gestionar roles.")
    role = discord.utils.get(guild.roles, name=ADMIN_ROLE) or await guild.create_role(name=ADMIN_ROLE, reason="Events.xyz")
    if role >= me.top_role: raise ApiError("El rol de la app debe estar por encima de Admin Eventos en la lista de roles.")
    protected = [guild.get_role(int_field(rid)) for rid in protected_ids]
    protected = [r for r in protected if r and r != guild.default_role and r != role]
    floor = min([r.position for r in protected], default=me.top_role.position)
    target = min(me.top_role.position - 1, floor - 1)
    if target <= guild.default_role.position: raise ApiError("No hay espacio para ubicar Admin Eventos encima de los miembros. Ajusta la jerarquía y vuelve a ejecutar /setting-app.")
    if role.position != target: await role.edit(position=target, reason="Events.xyz: ordenar Admin Eventos")
    if role not in me.roles:
        await me.add_roles(role, reason="Events.xyz: permitir acceso a la configuración")
    # The installer may be the server owner or hold a role above the bot.
    # Discord prevents the bot from changing such a member; don't fail the whole setup.
    actor_can_be_managed = actor.id != guild.owner_id and actor.top_role < me.top_role
    actor_received_admin_role = role in actor.roles
    if actor_can_be_managed and not actor_received_admin_role:
        await actor.add_roles(role, reason="Events.xyz: administrador inicial")
        actor_received_admin_role = True

    category_name = await tr(guild.id, "setup.category.name", CATEGORY, lang=code)
    info_name = await tr(guild.id, "setup.channel.info.name", CHANNEL_INFO, lang=code)
    admin_name = await tr(guild.id, "setup.channel.admin.name", CHANNEL_ADMIN, lang=code)
    signups_name = await tr(guild.id, "setup.channel.signups.name", CHANNEL_SIGNUPS, lang=code)
    category = discord.utils.get(guild.categories, id=int_field((await config(guild.id)).get("id_categoria_eventos")))
    category = category or discord.utils.get(guild.categories, name=category_name)
    everyone = guild.default_role
    cat_overwrites = {everyone: discord.PermissionOverwrite(view_channel=True), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_messages=True)}
    if category: await category.edit(name=category_name, overwrites=cat_overwrites)
    else: category = await guild.create_category(category_name, overwrites=cat_overwrites)
    admin_ow = {everyone: discord.PermissionOverwrite(view_channel=True, send_messages=False), role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True)}
    public_ow = {everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True, embed_links=True)}
    signup_ow = {everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True, embed_links=True)}
    async def ensure_channel(name, overwrites, current_id):
        channel = guild.get_channel(int_field(current_id)) if current_id else None
        if not isinstance(channel, discord.TextChannel): channel = discord.utils.get(category.text_channels, name=name)
        if channel: await channel.edit(name=name, category=category, overwrites=overwrites)
        else: channel = await guild.create_text_channel(name, category=category, overwrites=overwrites)
        return channel
    previous = await config(guild.id)
    info = await ensure_channel(info_name, public_ow, previous.get("id_canal_info_importante"))
    admin = await ensure_channel(admin_name, admin_ow, previous.get("id_canal_admin_eventos"))
    signups = await ensure_channel(signups_name, signup_ow, previous.get("id_canal_inscripciones"))
    # Persist only after all Discord resources and permissions have succeeded.
    initial_admins = set(json_list(previous.get("administradores_iniciales_ids")))
    if actor_received_admin_role:
        initial_admins.add(str(actor.id))
    cfg = await api("upsert_server", server={"id_servidor": str(guild.id), "nombre_servidor": guild.name, "nombre_clan": previous.get("nombre_clan") or guild.name, "idioma": code, "zona_horaria": zone, "id_categoria_eventos": str(category.id), "id_canal_info_importante": str(info.id), "id_canal_admin_eventos": str(admin.id), "id_canal_inscripciones": str(signups.id), "id_rol_admin_eventos": str(role.id), "id_usuario_instalador": str(actor.id), "id_usuario_editor": str(actor.id), "administradores_iniciales_ids": json.dumps(sorted(initial_admins)), "permisos_confirmados": True, "estado_configuracion": "completado", "activo": True, "roles_protegidos_ids": json.dumps([str(r.id) for r in protected])})
    server_cache[str(guild.id)] = (asyncio.get_running_loop().time() + CACHE_SECONDS, cfg)
    for key, fallback in [("info.manual.setup", "Instalación y permisos"), ("info.manual.events", "Crear eventos e inscripciones"), ("info.manual.results", "Resultados e historial")]:
        text = await tr(guild.id, key, fallback, lang=code)
        await find_or_send_manual(info, key, text)
    return {"category": category, "info": info, "admin": admin, "signups": signups, "role": role}


class SetupWizard(OwnedView):
    def __init__(self, interaction, current_language="es", current_zone="America/Santiago", protected_ids=None):
        super().__init__(interaction.user.id, 300)
        self.root = interaction; self.guild = interaction.guild; self.code = lang_code(current_language); self.zone = current_zone; self.region = "south_america"; self.protected_ids = protected_ids or []
        self.add_item(SetupLanguageSelect(self))
        self.add_item(RegionSelectForSetup(self))
        self.add_item(ZoneSelectForSetup(self))
        self.add_item(SetupProtectedSelect(self))
        self.add_item(SetupConfirmButton(self))


class SetupLanguageSelect(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard = wizard
        super().__init__(placeholder="Idioma predeterminado del servidor", min_values=1, max_values=1, options=[discord.SelectOption(label=LANG_NAMES[c], value=c, default=c == wizard.code) for c in ("es","en","ru","pt_br","ro")], row=0)
    async def callback(self, interaction):
        self.wizard.code = self.values[0]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "setup.prompt", "Elige idioma y zona horaria de referencia para este servidor; luego confirma la configuración.", lang=self.wizard.code), view=self.wizard)


class RegionSelectForSetup(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard=wizard
        labels=TZ_REGION_LABELS[wizard.code]
        super().__init__(placeholder="Región horaria", min_values=1, max_values=1, options=[discord.SelectOption(label=labels[i], value=TZ_REGION_KEYS[i], default=TZ_REGION_KEYS[i]==wizard.region) for i in range(len(labels))], row=1)
    async def callback(self, interaction):
        self.wizard.region=self.values[0]
        self.wizard.remove_item(self.wizard.children[2]); self.wizard.add_item(ZoneSelectForSetup(self.wizard))
        await interaction.response.edit_message(view=self.wizard)


class ZoneSelectForSetup(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard=wizard
        zones=TZ_GROUPS[wizard.region]
        now=datetime.now(timezone.utc)
        options=[]
        for city, zone in zones:
            offset=now.astimezone(ZoneInfo(zone)).strftime("UTC%z")
            offset=f"UTC{offset[3:6]}:{offset[6:8]}" if len(offset)>=9 else offset
            options.append(discord.SelectOption(label=f"{city} · {offset}"[:100], value=zone, description=zone[:100], default=zone==wizard.zone))
        super().__init__(placeholder="Ciudad de referencia / zona IANA", min_values=1, max_values=1, options=options, row=2)
    async def callback(self, interaction):
        self.wizard.zone=self.values[0]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "setup.prompt", "Elige idioma y zona horaria de referencia para este servidor; luego confirma la configuración.", zona=self.wizard.zone, lang=self.wizard.code), view=self.wizard)


class SetupConfirmButton(discord.ui.Button):
    def __init__(self, wizard): super().__init__(label="Configurar / actualizar", style=discord.ButtonStyle.success, row=4); self.wizard=wizard
    async def callback(self, interaction):
        if self.wizard.zone not in {z for group in TZ_GROUPS.values() for _,z in group}:
            return await interaction_error(interaction, "timezone.invalid", "Selecciona una zona horaria de la lista.")
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            result=await build_server_resources(interaction.guild, interaction.user, self.wizard.code, self.wizard.zone, self.wizard.protected_ids)
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "admin.configure.done", "Configuración completada. Categoría: {categoria}; canal de administración: {admin}; inscripciones: {inscripciones}.", categoria=result["category"].name, admin=result["admin"].mention, inscripciones=result["signups"].mention, lang=self.wizard.code), view=None)
        except Exception:
            log.exception("No se pudo configurar el servidor %s", interaction.guild_id)
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "setup.failed", "No se completó la configuración. Revisa permisos y jerarquía, corrige el punto indicado y vuelve a ejecutar /setting-app.", lang=self.wizard.code), view=None)


class SetupProtectedSelect(discord.ui.RoleSelect):
    def __init__(self,wizard):
        super().__init__(placeholder="Jerarquía · roles que deben quedar sobre Admin Eventos",min_values=0,max_values=25,row=3)
        self.wizard=wizard
    async def callback(self,interaction):
        self.wizard.protected_ids=[str(r.id) for r in self.values if r != interaction.guild.default_role]
        roles=", ".join(r.name for r in self.values) or "(ninguno)"
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"setup.roles.selected","Roles protegidos seleccionados: {roles}. Confirma cuando termines.",roles=roles,lang=self.wizard.code),view=self.wizard)


@bot.tree.command(name="setting-app", description="Configure or update the Events.xyz channels, role and server language")
@app_commands.guild_only()
async def setting_app(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild and interaction.user.id != interaction.guild.owner_id:
        return await interaction_error(interaction, "admin.manage_server.required", "Necesitas el permiso Gestionar servidor para configurar la app.")
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        saved=await config(interaction.guild_id)
    except ApiError:
        saved={}
    view=SetupWizard(interaction, saved.get("idioma","es"), saved.get("zona_horaria","America/Santiago"), json_list(saved.get("roles_protegidos_ids")))
    await interaction.edit_original_response(content=await tr(interaction.guild_id, "setup.prompt", "Confirma permisos, elige idioma, región, zona horaria y jerarquía antes de configurar."), view=view)


class HierarchyRoleSelect(discord.ui.RoleSelect):
    def __init__(self, owner_id, guild_id):
        super().__init__(placeholder="Roles protegidos sobre Admin Eventos", min_values=0, max_values=25)
        self.owner_id, self.guild_id = owner_id, guild_id
    async def callback(self, interaction):
        selected=[str(r.id) for r in self.values if r != interaction.guild.default_role and r != interaction.guild.me.top_role]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "roles.hierarchy.preview", "Roles protegidos sobre Admin Eventos: {roles}. Confirma para ordenar.", roles=", ".join(r.name for r in self.values) or "(ninguno)", user_id=interaction.user.id), view=HierarchyConfirmView(interaction.user.id, selected))


class HierarchyConfirmView(OwnedView):
    def __init__(self, owner_id, protected): super().__init__(owner_id, 180); self.protected=protected
    @discord.ui.button(label="Confirmar jerarquía", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, _):
        await interaction.response.defer(ephemeral=True,thinking=True)
        ok,cfg=await check_admin(interaction)
        if not ok:return
        try:
            guild=interaction.guild; role=guild.get_role(int_field(cfg.get("id_rol_admin_eventos"))); me=guild.me
            if not role or not me or role >= me.top_role:
                return await interaction_error(interaction, "roles.hierarchy.manual_fix", "Mueve manualmente el rol de la app por encima de Admin Eventos y vuelve a ejecutar /adjust-role.")
            p=[guild.get_role(int(x)) for x in self.protected if guild.get_role(int(x))]
            target=min([r.position for r in p],default=me.top_role.position)-1
            target=min(target,me.top_role.position-1)
            if target<=guild.default_role.position: raise ApiError("No existe un lugar válido debajo de la jerarquía del bot.")
            if role.position!=target: await role.edit(position=target,reason="Events.xyz /adjust-role")
            await api("upsert_server",server={**cfg,"id_usuario_editor":str(interaction.user.id),"roles_protegidos_ids":json.dumps(self.protected)})
            server_cache.pop(str(guild.id),None)
            await interaction.message.edit(content=await tr(guild.id,"roles.hierarchy.repaired","Jerarquía de roles actualizada."),view=None)
            await interaction.followup.send(await tr(guild.id,"roles.hierarchy.repaired","Jerarquía de roles actualizada.",user_id=interaction.user.id),ephemeral=True)
        except Exception:
            log.exception("Falló ajuste de roles en %s",interaction.guild_id)
            await interaction_error(interaction,"roles.hierarchy.manual_fix","Mueve manualmente el rol de la app por encima de Admin Eventos y vuelve a ejecutar /adjust-role.")


@bot.tree.command(name="adjust-role", description="Review and repair the Events.xyz role hierarchy")
@app_commands.guild_only()
async def adjust_role(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,_=await check_admin(interaction)
    if not ok:return
    view=discord.ui.View(timeout=180); view.add_item(HierarchyRoleSelect(interaction.user.id,interaction.guild_id))
    await interaction.edit_original_response(content=await tr(interaction.guild_id,"roles.hierarchy.select","Selecciona los roles que deben quedar sobre Admin Eventos."),view=view)


async def hierarchy_valid(guild, cfg):
    bot_member=guild.me; admin_role=guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    if not bot_member or not admin_role or admin_role >= bot_member.top_role: return False
    return all(not guild.get_role(int_field(rid)) or guild.get_role(int_field(rid)).position > admin_role.position for rid in json_list(cfg.get("roles_protegidos_ids")))


async def is_admin_member(member: discord.Member, cfg: dict) -> bool:
    role=guild_role=member.guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    return bool(role and role in member.roles)


async def require_admin_channel_command(interaction):
    return await check_admin(interaction, channel=True)


@bot.tree.command(name="add-admin", description="Assign the Events Admin role to a member")
@app_commands.guild_only()
async def add_admin(interaction: discord.Interaction, miembro: discord.Member):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,cfg=await require_admin_channel_command(interaction)
    if not ok:return
    role=interaction.guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    if not role:return await interaction_error(interaction,"admin.role.missing","Ejecuta /setting-app para crear o reparar el rol Admin Eventos.")
    if miembro.id==interaction.guild.owner_id or miembro.top_role.position>=role.position:
        return await interaction_error(interaction,"roles.member.too_high","No se puede asignar Admin Eventos: ese miembro tiene un rol igual o superior.")
    try:
        if role not in miembro.roles: await miembro.add_roles(role,reason=f"Events.xyz asignado por {interaction.user}")
        await interaction.edit_original_response(content=await tr(interaction.guild_id,"admin.add.success","Rol Admin Eventos asignado a {miembro}.",miembro=miembro.mention,user_id=interaction.user.id))
    except discord.Forbidden:
        await interaction_error(interaction,"roles.hierarchy.repair_required","Se necesita ejecutar el comando `/adjust-role` para restablecer la funcionalidad del sistema.")


@bot.tree.command(name="null-admin", description="Remove the Events Admin role from a member")
@app_commands.guild_only()
async def null_admin(interaction: discord.Interaction, miembro: discord.Member):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,cfg=await require_admin_channel_command(interaction)
    if not ok:return
    role=interaction.guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    if not role:return await interaction_error(interaction,"admin.role.missing","Ejecuta /setting-app para crear o reparar el rol Admin Eventos.")
    if miembro.id==interaction.guild.owner_id:
        return await interaction_error(interaction,"roles.owner.protected","El propietario del servidor no puede ser gestionado por la app.")
    try:
        if role in miembro.roles: await miembro.remove_roles(role,reason=f"Events.xyz retirado por {interaction.user}")
        await interaction.edit_original_response(content=await tr(interaction.guild_id,"admin.remove.success","Rol Admin Eventos retirado a {miembro}.",miembro=miembro.mention,user_id=interaction.user.id))
    except discord.Forbidden:
        await interaction_error(interaction,"roles.hierarchy.repair_required","Se necesita ejecutar el comando `/adjust-role` para restablecer la funcionalidad del sistema.")


@bot.tree.command(name="servers", description="List servers connected to Events.xyz")
@app_commands.guild_only()
async def servers_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,_=await require_admin_channel_command(interaction)
    if not ok:return
    try:
        rows=await api("list_servers",filters={"exclude_id":str(interaction.guild_id)})
        text="\n".join(f"• {discord.utils.escape_markdown(r.get('nombre_clan') or r.get('nombre_servidor') or 'Servidor')}" for r in rows or [])
        await interaction.edit_original_response(content=text or await tr(interaction.guild_id,"servers.none","No hay otros servidores configurados.",user_id=interaction.user.id),view=None)
    except ApiError:
        await interaction_error(interaction,"error.sheet_unavailable","No se pudo leer la lista de servidores.")


class EventDraft:
    def __init__(self, interaction):
        self.root=interaction; self.guild=interaction.guild; self.guild_id=interaction.guild_id; self.owner_id=interaction.user.id; self.locale=interaction.locale; self.code="es"; self.cfg={}; self.kind="interno"; self.invited=[]; self.invite_rows=[]; self.catalog=[]; self.modes=[]; self.mode=None; self.map=None; self.name=""; self.date=""; self.time="21:35"; self.description=""; self.when=None; self.ambiguous=[]; self.id=str(uuid.uuid4()); self.busy=False
    async def edit(self, content=None, *, embed=None, view=None):
        await self.root.edit_original_response(content=content,embed=embed,view=view)


class WizardView(OwnedView):
    def __init__(self,draft,timeout=300):super().__init__(draft.owner_id,timeout); self.draft=draft


class EventTypeView(WizardView):
    @discord.ui.button(label="Evento interno",style=discord.ButtonStyle.primary)
    async def internal(self,interaction,_):
        self.draft.kind="interno"; await next_to_modes(interaction,self.draft)
    @discord.ui.button(label="Evento entre clanes",style=discord.ButtonStyle.primary)
    async def clans(self,interaction,_):
        self.draft.kind="entre_clanes"
        try:
            await interaction.response.defer()
            rows=await api("list_servers",filters={"exclude_id":str(self.draft.guild_id)})
            self.draft.invite_rows=[r for r in rows or [] if str(r.get("id_servidor"))!=str(self.draft.guild_id)]
            if not self.draft.invite_rows: return await interaction_error(interaction,"servers.none","No hay otros servidores activos para invitar.")
            await self.draft.edit(content=await tr(interaction.guild_id,"events.servers.prompt","Selecciona uno o más servidores para invitar.",user_id=interaction.user.id),embed=None,view=ServerPicker(self.draft,0))
        except ApiError:
            await interaction_error(interaction,"error.sheet_unavailable","No se pudo cargar la lista de servidores.")


class ServerSelect(discord.ui.Select):
    def __init__(self,draft,page):
        self.draft,self.page=draft,page; self.page_size=24; start=page*self.page_size; self.rows=draft.invite_rows[start:start+self.page_size]
        opts=[discord.SelectOption(label=(r.get("nombre_servidor") or "Servidor")[:100],value=str(r["id_servidor"]),description=(r.get("nombre_clan") or "")[:100],default=str(r["id_servidor"]) in draft.invited) for r in self.rows]
        if start+self.page_size<len(draft.invite_rows): opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__",description="Siguientes 24 servidores"))
        super().__init__(placeholder=f"Servidores · {start+1}–{start+len(self.rows)} de {len(draft.invite_rows)}",min_values=0,max_values=max(1,len(opts)),options=opts)
    async def callback(self,interaction):
        page_ids={str(r["id_servidor"]) for r in self.rows}; chosen=set(self.draft.invited)-page_ids
        more="__more__" in self.values
        chosen.update(v for v in self.values if v!="__more__")
        self.draft.invited=sorted(chosen)
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.servers.selected","Servidores seleccionados: {cantidad}.",cantidad=len(chosen),user_id=interaction.user.id),view=ServerPicker(self.draft,self.page+1 if more else self.page))


class ServerPicker(WizardView):
    def __init__(self,draft,page):
        super().__init__(draft); self.page=page; self.add_item(ServerSelect(draft,page))
    @discord.ui.button(label="◀ Anterior",style=discord.ButtonStyle.secondary,row=1)
    async def previous(self,interaction,_):
        await interaction.response.edit_message(view=ServerPicker(self.draft,max(0,self.page-1)))
    @discord.ui.button(label="Siguiente",style=discord.ButtonStyle.success,row=1)
    async def next(self,interaction,_):
        if not self.draft.invited:return await interaction_error(interaction,"events.servers.required","Selecciona al menos un servidor invitado.")
        await next_to_modes(interaction,self.draft)
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.danger,row=1)
    async def cancel(self,interaction,_): await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.discarded","Creación cancelada.",user_id=interaction.user.id),view=None)


async def next_to_modes(interaction,draft):
    try:
        if not interaction.response.is_done(): await interaction.response.defer()
        draft.cfg=await config(draft.guild_id)
        draft.code=await language(draft.guild_id,draft.owner_id,draft.locale)
        draft.catalog=await catalog(draft.guild_id,draft.owner_id,draft.locale)
        modes={}
        for row in draft.catalog:
            key=str(row.get("modalidad_es")); visible=str(row.get("_mode"))
            if key and key not in modes:modes[key]=visible
        draft.modes=list(modes.items())
        if not draft.modes:return await interaction_error(interaction,"events.catalog.empty","No hay mapas activos en Parametros para crear eventos.")
        await draft.edit(content=await tr(interaction.guild_id,"events.mode.prompt","Selecciona una modalidad.",user_id=draft.owner_id),embed=None,view=ModePicker(draft))
    except Exception:
        log.exception("No se pudo cargar Parametros"); await interaction_error(interaction,"events.catalog.error","No pude cargar las opciones de Parametros. Revisa la hoja y vuelve a intentarlo.")


class ModePicker(WizardView):
    def __init__(self,draft):
        super().__init__(draft)
        opts=[discord.SelectOption(label=visible[:100],value=canonical[:100]) for canonical,visible in draft.modes[:25]]
        self.add_item(ModeSelect(draft,opts))
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.danger,row=1)
    async def cancel(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.discarded","Creación cancelada."),view=None)


class ModeSelect(discord.ui.Select):
    def __init__(self,draft,opts):super().__init__(placeholder="Modalidad",min_values=1,max_values=1,options=opts);self.draft=draft
    async def callback(self,interaction):
        self.draft.mode=self.values[0]
        options=[r for r in self.draft.catalog if str(r.get("modalidad_es"))==self.draft.mode]
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.map.prompt","Modalidad seleccionada: **{modalidad}**. Elige un mapa; la opción 25 permite ver los siguientes.",modalidad=next((v for k,v in self.draft.modes if k==self.draft.mode),self.draft.mode),user_id=self.draft.owner_id),view=MapPicker(self.draft,options,0))


class MapPicker(WizardView):
    def __init__(self,draft,rows,page):
        super().__init__(draft); self.rows=rows; self.page=page; start=page*24; chunk=rows[start:start+24]
        opts=[discord.SelectOption(label=f"{r['_map']} ({r['juego']})"[:100],value=str(i),description=str(r['_mode'])[:100]) for i,r in enumerate(chunk)]
        if start+24<len(rows):opts.append(discord.SelectOption(label="➡️ Ver más mapas",value="__more__"))
        self.add_item(MapSelect(draft,rows,page,chunk,opts))
    @discord.ui.button(label="◀ Modalidad",style=discord.ButtonStyle.secondary,row=1)
    async def back(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.mode.prompt","Selecciona una modalidad."),view=ModePicker(self.draft))
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.danger,row=1)
    async def cancel(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.discarded","Creación cancelada."),view=None)


class MapSelect(discord.ui.Select):
    def __init__(self,draft,rows,page,chunk,options):
        self.draft,self.rows,self.page,self.chunk=draft,rows,page,chunk
        super().__init__(placeholder=f"Mapas {page*24+1}–{page*24+len(chunk)} de {len(rows)}",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=MapPicker(self.draft,self.rows,self.page+1))
        self.draft.map=self.chunk[int(self.values[0])]
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.map.selected","Mapa: **{mapa} ({juego})**. Continúa con los datos del evento.",mapa=self.draft.map["_map"],juego=self.draft.map["juego"],user_id=self.draft.owner_id),view=MapContinueView(self.draft,self.rows,self.page))


class MapContinueView(WizardView):
    def __init__(self,draft,rows,page):super().__init__(draft);self.rows,self.page=rows,page
    @discord.ui.button(label="Siguiente",style=discord.ButtonStyle.success)
    async def next(self,interaction,_):await open_event_modal(interaction,self.draft)
    @discord.ui.button(label="Atrás",style=discord.ButtonStyle.secondary)
    async def back(self,interaction,_):await interaction.response.edit_message(view=MapPicker(self.draft,self.rows,self.page))


async def open_event_modal(interaction,draft,edit=False):
    if interaction.response.is_done():
        return await interaction_error(interaction,"event.create.error","No se pudo abrir el formulario. Vuelve a pulsar Siguiente.")
    await interaction.response.send_modal(EventDataModal(draft,edit))


class EventDataModal(discord.ui.Modal):
    def __init__(self,draft,edit=False):
        super().__init__(title="Datos del evento" if not edit else "Editar datos del evento",timeout=300)
        self.draft=draft
        self.name=discord.ui.TextInput(label="Nombre del evento",max_length=100,default=draft.name or None,required=True)
        self.date=discord.ui.TextInput(label="Fecha (DD/MM/AAAA)",max_length=10,default=draft.date or None,placeholder="31/12/2026",required=True)
        self.time=discord.ui.TextInput(label="Hora 24 h (HH:MM)",max_length=5,default=draft.time or "21:35",placeholder="21:35",required=True)
        self.description=discord.ui.TextInput(label="Descripción punto por punto",style=discord.TextStyle.paragraph,max_length=1500,default=draft.description or None,required=True)
        for item in (self.name,self.date,self.time,self.description):self.add_item(item)
    async def on_submit(self,interaction):
        self.draft.name=self.name.value.strip();self.draft.date=self.date.value.strip();self.draft.time=self.time.value.strip();self.draft.description=self.description.value.strip()
        try:
            cfg=await config(self.draft.guild_id)
            dt,candidates=parse_event_datetime(self.draft.date,self.draft.time,cfg.get("zona_horaria") or "UTC")
            if candidates:
                self.draft.ambiguous=candidates
                await interaction.response.defer(ephemeral=True)
                return await self.draft.edit(content=await tr(self.draft.guild_id,"event.time.ambiguous","Esta hora ocurre dos veces por el cambio horario. Selecciona cuál usar."),embed=None,view=DSTResolveView(self.draft))
            self.draft.when=dt
            await interaction.response.defer(ephemeral=True)
            await show_preview(self.draft)
        except ValueError as exc:
            await interaction.response.send_message(str(exc),ephemeral=True)
        except Exception:
            log.exception("No se pudo validar datos de evento"); await interaction.response.send_message(await tr(self.draft.guild_id,"event.create.error","No se pudo validar el evento. Revisa los datos e inténtalo otra vez.",user_id=interaction.user.id),ephemeral=True)


class DSTResolveView(WizardView):
    @discord.ui.button(label="Usar primera hora",style=discord.ButtonStyle.primary)
    async def first(self,interaction,_):self.draft.when=self.draft.ambiguous[0];await interaction.response.defer(ephemeral=True);await show_preview(self.draft)
    @discord.ui.button(label="Usar segunda hora",style=discord.ButtonStyle.primary)
    async def second(self,interaction,_):self.draft.when=self.draft.ambiguous[1];await interaction.response.defer(ephemeral=True);await show_preview(self.draft)


def draft_embed(draft):
    embed=discord.Embed(title=draft.name[:256],color=0xC63D4D)
    embed.add_field(name="Tipo",value="Evento Interno" if draft.kind=="interno" else "Evento Entre Clanes",inline=True)
    if draft.invited:
        names=[r.get("nombre_clan") or r.get("nombre_servidor") for r in draft.invite_rows if str(r.get("id_servidor")) in draft.invited]
        embed.add_field(name="Servidores invitados",value=", ".join(names)[:1024],inline=False)
    embed.add_field(name="Juego",value=draft.map.get("juego","—"),inline=True)
    embed.add_field(name="Modalidad",value=draft.map.get("_mode",draft.mode),inline=True)
    embed.add_field(name="Mapa",value=draft.map.get("_map",draft.map.get("mapa_general","—")),inline=True)
    if draft.when:
        ts=int(draft.when.timestamp());embed.add_field(name="Fecha y hora",value=f"<t:{ts}:F> · <t:{ts}:R>",inline=False)
    embed.add_field(name="Descripción",value=draft.description[:1024],inline=False)
    return embed


async def show_preview(draft):
    await draft.edit(content=await tr(draft.guild_id,"event.create.review","Revisa los datos del evento antes de publicarlo. Elige **Seguir editando** o **Confirmar**.",user_id=draft.owner_id),embed=draft_embed(draft),view=EventPreviewView(draft))


class EventPreviewView(WizardView):
    @discord.ui.button(label="Seguir editando",style=discord.ButtonStyle.secondary)
    async def edit(self,interaction,_):
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.edit_menu","Elige qué parte quieres corregir.",user_id=interaction.user.id),embed=None,view=EventEditView(self.draft))
    @discord.ui.button(label="Confirmar",style=discord.ButtonStyle.success)
    async def confirm(self,interaction,_):
        if self.draft.busy:return await interaction.response.send_message(await tr(interaction.guild_id,"event.create.processing","El evento ya se está guardando.",user_id=interaction.user.id),ephemeral=True)
        self.draft.busy=True
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            cfg=await config(self.draft.guild_id)
            event={"id_evento":self.draft.id,"tipo_evento":self.draft.kind,"estado":"publicado","id_servidor_creador":str(self.draft.guild_id),"nombre_servidor_creador":self.draft.guild.name,"id_usuario_creador":str(self.draft.owner_id),"nombre_evento":self.draft.name,"juego":self.draft.map["juego"],"modalidad":self.draft.map["modalidad_es"],"mapa":self.draft.map["_canonical_map"],"fecha_hora_inicio":self.draft.when.astimezone(timezone.utc).isoformat(),"fecha_hora_cierre_inscripciones":self.draft.when.astimezone(timezone.utc).isoformat(),"zona_horaria_creador":cfg["zona_horaria"],"descripcion":self.draft.description,"servidores_invitados_ids":self.draft.invited,"servidores_confirmados_ids":[str(self.draft.guild_id)]}
            await api("create_event",event=event)
            await api("upsert_clan_participation",participation={"id_evento":self.draft.id,"id_servidor":str(self.draft.guild_id),"nombre_servidor":self.draft.guild.name,"estado_participacion":"publicado","id_canal_admin":str(cfg["id_canal_admin_eventos"]),"id_canal_inscripciones":str(cfg["id_canal_inscripciones"])})
            await publish_to_server(event,self.draft.guild,cfg)
            if self.draft.kind=="entre_clanes":
                for server_id in self.draft.invited:
                    row=next(r for r in self.draft.invite_rows if str(r.get("id_servidor"))==server_id)
                    invite_cfg=await config(server_id); guild=bot.get_guild(int(server_id))
                    if not guild or invite_cfg.get("estado_configuracion") not in ("completado","activo"):continue
                    channel=guild.get_channel(int_field(invite_cfg.get("id_canal_admin_eventos")))
                    if not channel:continue
                    parts=await api("list_clan_participations",id_evento=self.draft.id)
                    oldpart=next((p for p in parts or [] if str(p.get("id_servidor"))==server_id),None)
                    if oldpart and oldpart.get("id_mensaje_invitacion"):continue
                    await api("upsert_clan_participation",participation={"id_evento":self.draft.id,"id_servidor":server_id,"nombre_servidor":row.get("nombre_servidor"),"estado_participacion":"pendiente","id_canal_admin":str(channel.id),"fecha_hora_invitacion":datetime.now(timezone.utc).isoformat()})
                    emb=await event_embed(event,int(server_id)); emb.title=await tr(server_id,"invite.title","Invitación a evento entre clanes: {nombre_evento}",nombre_evento=event["nombre_evento"],lang=invite_cfg.get("idioma"));
                    message=await channel.send(embed=emb,view=InviteView(invite_cfg.get("idioma","es")))
                    await api("update_clan_participation",id_evento=self.draft.id,id_servidor=server_id,patch={"id_mensaje_invitacion":str(message.id),"id_canal_admin":str(channel.id)})
            await self.draft.edit(content=await tr(interaction.guild_id,"event.create.confirm","Evento creado.",user_id=interaction.user.id),embed=None,view=None)
        except Exception:
            self.draft.busy=False;log.exception("No se pudo publicar evento %s",self.draft.id)
            await interaction_error(interaction,"event.create.error","No pude guardar o publicar el evento. Puedes reintentar Confirmar; se conservará el mismo borrador.")


class EventEditView(WizardView):
    @discord.ui.button(label="Editar datos escritos",style=discord.ButtonStyle.primary)
    async def edit_data(self,interaction,_):await interaction.response.send_modal(EventDataModal(self.draft,True))
    @discord.ui.button(label="Cambiar modalidad o mapa",style=discord.ButtonStyle.secondary)
    async def edit_map(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.mode.prompt","Selecciona una modalidad."),embed=None,view=ModePicker(self.draft))
    @discord.ui.button(label="Cambiar servidores",style=discord.ButtonStyle.secondary)
    async def edit_servers(self,interaction,_):
        if self.draft.kind!="entre_clanes":return await interaction.response.send_message(await tr(interaction.guild_id,"events.servers.internal","Los eventos internos no tienen servidores invitados."),ephemeral=True)
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.servers.prompt","Selecciona los servidores invitados."),embed=None,view=ServerPicker(self.draft,0))
    @discord.ui.button(label="Volver a la vista previa",style=discord.ButtonStyle.success)
    async def back_preview(self,interaction,_):await interaction.response.edit_message(embed=draft_embed(self.draft),view=EventPreviewView(self.draft))


@bot.tree.command(name="events",description="Create an internal or inter-clan event")
@app_commands.guild_only()
async def events_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,cfg=await check_admin(interaction)
    if not ok:return
    if not cfg.get("permisos_confirmados") or cfg.get("estado_configuracion") not in ("completado","activo"):
        return await interaction_error(interaction,"setup.required","Primero ejecuta /setting-app y completa la configuración.")
    draft=EventDraft(interaction);draft.cfg=cfg;draft.code=await language(interaction.guild_id,interaction.user.id,interaction.locale)
    await interaction.edit_original_response(content=await tr(interaction.guild_id,"events.type.prompt","¿Qué tipo de evento deseas crear?",user_id=interaction.user.id),view=EventTypeView(draft))


class CompletionView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(CompletionButton(True)); self.add_item(CompletionButton(False))


class CompletionButton(discord.ui.Button):
    def __init__(self, completed):
        self.completed=completed
        super().__init__(label="Sí" if completed else "No",style=discord.ButtonStyle.success if completed else discord.ButtonStyle.secondary,custom_id="events:complete:yes" if completed else "events:complete:no")
    async def callback(self,interaction):
        eid=event_id_from(interaction.message);await interaction.response.defer(ephemeral=True,thinking=True);ok,cfg=await check_admin(interaction)
        if not ok:return
        try:
            event=await api("get_event",id_evento=eid)
            if not event or str(event.get("id_servidor_creador"))!=str(interaction.guild_id) or event.get("estado")!="esperando_confirmacion_culminacion":
                return await interaction_error(interaction,"event.not_available","La pregunta ya no está activa para este evento.")
            if self.completed:
                await api("update_event",id_evento=eid,patch={"estado":"resultados_en_captura","fecha_hora_actualizacion":datetime.now(timezone.utc).isoformat()})
                await interaction.message.edit(view=None)
                text=await tr(interaction.guild_id,"results.capture.instructions","Evento marcado como culminado. Envía una imagen de evidencia en este canal para iniciar el registro de resultados.",user_id=interaction.user.id)
            else:
                await api("update_event",id_evento=eid,patch={"fecha_hora_actualizacion":datetime.now(timezone.utc).isoformat()})
                await interaction.message.edit(view=None)
                text=await tr(interaction.guild_id,"event.complete.no","El evento sigue abierto. Se volverá a consultar en una hora.",user_id=interaction.user.id)
            await interaction.followup.send(text,ephemeral=True)
        except Exception:
            log.exception("No se pudo cambiar el estado de culminación del evento %s",eid)
            await interaction_error(interaction,"error.save_failed","No se pudo guardar la respuesta. No se modificó el evento.")


class FinalReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(FinalReviewButton(True)); self.add_item(FinalReviewButton(False))


class FinalReviewButton(discord.ui.Button):
    def __init__(self, edit):
        self.edit=edit
        super().__init__(label="Editar registros" if edit else "Cerrar evento",style=discord.ButtonStyle.secondary if edit else discord.ButtonStyle.success,custom_id="events:final:edit" if edit else "events:final:close")
    async def callback(self,interaction):
        eid=event_id_from(interaction.message);await interaction.response.defer(ephemeral=True,thinking=True);ok,cfg=await check_admin(interaction)
        if not ok:return
        try:
            event=await api("get_event",id_evento=eid)
            if not event or event.get("estado")!="resultados_listos":return await interaction_error(interaction,"event.not_available","Este evento no está listo para revisión.")
            if self.edit:
                rows=await api("list_participants",id_evento=eid)
                options=editable_result_rows(rows or [])
                if not options:return await interaction_error(interaction,"results.empty","No hay resultados que editar.")
                await interaction.message.edit(content=await tr(interaction.guild_id,"results.edit.select","Selecciona el registro que quieres editar.",user_id=interaction.user.id),embed=None,view=ResultEditView(eid,options,interaction.user.id))
            else:
                result=await api("finalize_event",id_evento=eid,id_usuario_registro=str(interaction.user.id))
                final_event=result.get("event") or event
                await publish_closed_results(final_event)
                await interaction.message.edit(view=None)
                await interaction.followup.send(await tr(interaction.guild_id,"event.closed","Evento cerrado y resultados publicados.",user_id=interaction.user.id),ephemeral=True)
        except Exception:
            log.exception("No se pudo cerrar/revisar resultados del evento %s",eid)
            await interaction_error(interaction,"results.close.error","No se pudo cerrar el evento. Revisa si falta algún participante y vuelve a intentarlo.")


def editable_result_rows(rows):
    out=[]
    for r in rows:
        if r.get("estatus") in ("Conforme","Descalificado","No asistió"):
            out.append(r)
    return sorted(out,key=lambda r:(str(r.get("nombre_usuario_juego","" )).casefold(),int_field(r.get("numero_carrera"))))


class ResultEditView(OwnedView):
    def __init__(self,event_id,rows,owner_id,page=0):
        super().__init__(owner_id);self.event_id,self.rows,self.page=event_id,rows,page
        start=page*24;chunk=rows[start:start+24];opts=[]
        for i,r in enumerate(chunk):
            label=f"{r.get('nombre_usuario_juego','Participante')} · Carrera {r.get('numero_carrera','1')}"
            opts.append(discord.SelectOption(label=label[:100],value=str(start+i),description=str(r.get("nombre_servidor") or "")[:100]))
        if start+24<len(rows):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        self.add_item(ResultEditSelect(self,chunk,opts,start))


class ResultEditSelect(discord.ui.Select):
    def __init__(self,view,chunk,options,start):self.flow_view,self.chunk,self.start=view,chunk,start;super().__init__(placeholder="Participante · carrera",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=ResultEditView(self.flow_view.event_id,self.flow_view.rows,self.flow_view.owner_id,self.flow_view.page+1))
        row=self.flow_view.rows[int(self.values[0])]
        try:
            await interaction.response.defer()
            event=await api("get_event",id_evento=self.flow_view.event_id)
            await interaction.message.edit(content=await tr(interaction.guild_id,"results.edit.current","Registro actual: {nombre} · {estatus}. Selecciona el nuevo estado.",nombre=row.get("nombre_usuario_juego"),estatus=row.get("estatus"),user_id=interaction.user.id),embed=None,view=ResultStatusView(event,row.get("url_imagen_respaldo",""),row,interaction.user.id))
        except Exception:
            log.exception("No se pudo cargar evento para editar el resultado")
            await interaction_error(interaction,"results.edit.error","No se pudo abrir la edición del resultado.")


def score_metric(row, drift):
    if row.get("estatus")!="Conforme":return None
    if drift:
        try:return float(row.get("puntaje_drift"))
        except (TypeError,ValueError):return None
    return int_field(row.get("minutos"))*6000+int_field(row.get("segundos"))*100+int_field(row.get("centesimas"))


def best_per_participant(rows, drift):
    by={}
    for row in rows:
        uid=str(row.get("id_usuario_discord") or "")
        if not uid:continue
        by.setdefault(uid,[]).append(row)
    result=[]
    for uid,attempts in by.items():
        valid=[r for r in attempts if r.get("estatus")=="Conforme" and score_metric(r,drift) is not None]
        if valid:
            valid.sort(key=lambda r:score_metric(r,drift),reverse=drift)
            chosen=valid[0]
        else:
            finals=[r for r in attempts if r.get("estatus") in ("Descalificado","No asistió")]
            chosen=finals[0] if finals else attempts[0]
        result.append(chosen)
    result.sort(key=lambda r:(r.get("estatus")!="Conforme",-score_metric(r,drift) if drift and score_metric(r,drift) is not None else score_metric(r,drift) if score_metric(r,drift) is not None else 0,str(r.get("nombre_usuario_juego","" )).casefold()))
    return result


def display_score(row, drift):
    if row.get("estatus")!="Conforme":return str(row.get("estatus") or "Inscrito")
    return f"{float(row.get('puntaje_drift')):g} pts" if drift else f"{int_field(row.get('minutos')):02}:{int_field(row.get('segundos')):02}.{int_field(row.get('centesimas')):02}"


async def maybe_results_ready(event):
    rows=await api("list_participants",id_evento=event["id_evento"])
    users={str(r.get("id_usuario_discord")) for r in rows or [] if r.get("id_usuario_discord")}
    if not users:return False
    complete=all(any(str(r.get("id_usuario_discord"))==uid and r.get("estatus") in ("Conforme","Descalificado","No asistió") for r in rows or []) for uid in users)
    if not complete:return False
    current=await api("get_event",id_evento=event["id_evento"])
    if current.get("estado")=="resultados_en_captura":
        await api("update_event",id_evento=event["id_evento"],patch={"estado":"resultados_listos"})
        event={**current,"estado":"resultados_listos"}
    await ensure_final_review(event)
    return True


async def ensure_final_review(event):
    gid=int_field(event.get("id_servidor_creador"));cfg=await config(gid);channel=bot.get_channel(int_field(cfg.get("id_canal_admin_eventos")))
    if not channel:return
    footer=f"event_id:{event['id_evento']} kind:final-review"
    async for msg in channel.history(limit=100):
        if msg.author.id==bot.user.id and msg.embeds and (msg.embeds[0].footer.text or "")==footer:return
    rows=await api("list_participants",id_evento=event["id_evento"]);drift="drift" in str(event.get("modalidad"," ")).casefold()
    standings=best_per_participant(rows or [],drift)
    lines=[f"**{i}. {discord.utils.escape_markdown(str(r.get('nombre_usuario_juego') or '—'))}** · {discord.utils.escape_markdown(str(r.get('nombre_servidor') or ''))} · {display_score(r,drift)}" for i,r in enumerate(standings,1)]
    embed=discord.Embed(title=await tr(gid,"results.review.title","Resultados completos: {nombre_evento}",nombre_evento=event.get("nombre_evento"),lang=cfg.get("idioma")),description="\n".join(lines)[:4000],color=0xC63D4D);embed.set_footer(text=footer)
    await channel.send(embed=embed,view=FinalReviewView())


class ResultFlowView(OwnedView):
    def __init__(self,owner_id,guild_id,image_url,events,page=0):
        super().__init__(owner_id,600);self.owner_id,self.guild_id,self.image_url,self.events,self.page=owner_id,guild_id,image_url,events,page
        self.add_item(ResultEventSelect(self,events))


class ResultEventSelect(discord.ui.Select):
    def __init__(self,flow,events):
        self.flow=flow;start=flow.page*24;self.events=events[start:start+24];opts=[discord.SelectOption(label=str(e.get("nombre_evento") or "Evento")[:100],value=str(start+i),description=f"{e.get('modalidad')} · {e.get('mapa')}"[:100]) for i,e in enumerate(self.events)]
        if start+24<len(events):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        super().__init__(placeholder="Selecciona el evento",min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=ResultFlowView(self.flow.owner_id,self.flow.guild_id,self.flow.image_url,self.flow.events,self.flow.page+1))
        event=self.flow.events[int(self.values[0])]
        try:
            await interaction.response.defer()
            view=await make_result_participant_view(interaction.user.id,interaction.guild_id,self.flow.image_url,event)
            await interaction.message.edit(content=await tr(interaction.guild_id,"results.participant.prompt","Selecciona al participante de la evidencia.",user_id=interaction.user.id),view=view)
        except Exception:
            log.exception("No se pudieron cargar participantes del evento")
            await interaction_error(interaction,"results.empty","No se pudieron cargar los participantes inscritos.")


async def make_result_participant_view(owner_id,guild_id,image_url,event):
    rows=await api("list_participants",id_evento=event["id_evento"])
    unique={}
    for r in rows or []:
        uid=str(r.get("id_usuario_discord") or "")
        if uid and uid not in unique:unique[uid]=r
    return ResultParticipantView(owner_id,guild_id,image_url,event,list(unique.values()))


class ResultParticipantView(OwnedView):
    def __init__(self,owner_id,guild_id,image_url,event,rows,page=0):
        super().__init__(owner_id,600);self.owner_id,self.guild_id,self.image_url,self.event,self.rows,self.page=owner_id,guild_id,image_url,event,rows,page
        start=page*24;chunk=rows[start:start+24]
        opts=[discord.SelectOption(label=str(r.get("nombre_usuario_juego") or "Participante")[:100],value=str(start+i),description=str(r.get("nombre_servidor") or "")[:100]) for i,r in enumerate(chunk)]
        if start+24<len(rows):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        if opts:self.add_item(ResultParticipantSelectSimple(self,opts))


class ResultParticipantSelectSimple(discord.ui.Select):
    def __init__(self,flow,opts):self.flow=flow;super().__init__(placeholder="Nombre en el juego · servidor",min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=ResultParticipantView(self.flow.owner_id,self.flow.guild_id,self.flow.image_url,self.flow.event,self.flow.rows,self.flow.page+1))
        row=self.flow.rows[int(self.values[0])]
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"results.status.prompt","Participante: **{nombre}**. Selecciona el resultado.",nombre=row.get("nombre_usuario_juego"),user_id=interaction.user.id),view=ResultStatusView(self.flow.event,self.flow.image_url,row,interaction.user.id))


class ResultStatusView(OwnedView):
    def __init__(self,event,image_url,row,owner_id):
        super().__init__(owner_id,600);self.event,self.event_id,self.image_url,self.row=event,event["id_evento"],image_url,row
        for status,label in [("Conforme","Conforme"),("Descalificado","Descalificado"),("No asistió","No asistió")]:self.add_item(ResultStatusButton(self,status,label))


class ResultStatusButton(discord.ui.Button):
    def __init__(self,view,status,label):self.flow_view,self.status=view,status;super().__init__(label=label,style=discord.ButtonStyle.primary if status=="Conforme" else discord.ButtonStyle.secondary)
    async def callback(self,interaction):
        event=self.flow_view.event
        if self.status=="Conforme":
            await interaction.response.send_modal(ResultModal(self.flow_view,event,self.flow_view.row,self.flow_view.image_url))
        else:
            try:
                await interaction.response.defer(ephemeral=True,thinking=True)
                race=str(self.flow_view.row.get("numero_carrera") or "1");race="1" if race=="0" else race;payload={**self.flow_view.row,"id_evento":self.flow_view.event_id,"numero_carrera":race,"estatus":self.status,"url_imagen_respaldo":self.flow_view.image_url,"id_usuario_registro":str(interaction.user.id)}
                await api("save_result",result=payload)
                await interaction.message.edit(content=await tr(interaction.guild_id,"results.saved","Estado guardado: **{estado}**.",estado=self.status,user_id=interaction.user.id),view=None)
                await interaction.followup.send(await tr(interaction.guild_id,"results.saved","Estado guardado: **{estado}**.",estado=self.status,user_id=interaction.user.id),ephemeral=True)
                await maybe_results_ready(event)
            except Exception:
                log.exception("No se pudo guardar estado de resultado")
                await interaction_error(interaction,"results.save.error","No se pudo guardar el resultado.")


class ResultModal(discord.ui.Modal):
    def __init__(self,flow,event,row,image_url):
        drift="drift" in str(event.get("modalidad"," ")).casefold()
        super().__init__(title="Registrar resultado",timeout=300)
        self.flow,self.event,self.row,self.image_url,self.drift=flow,event,row,image_url,drift
        current_race=str(row.get("numero_carrera") or "1");current_race="1" if current_race=="0" else current_race
        self.race=discord.ui.TextInput(label="Número de carrera",max_length=3,default=current_race,required=True)
        self.add_item(self.race)
        if drift:
            self.score=discord.ui.TextInput(label="Puntaje de Drift",max_length=16,default=str(row.get("puntaje_drift") or ""),required=True);self.add_item(self.score)
        else:
            self.minutes=discord.ui.TextInput(label="Minutos",max_length=6,default=str(row.get("minutos") or "0"),required=True)
            self.seconds=discord.ui.TextInput(label="Segundos (0–59)",max_length=2,default=str(row.get("segundos") or "00"),required=True)
            self.hundredths=discord.ui.TextInput(label="Centésimas (0–99)",max_length=2,default=str(row.get("centesimas") or "00"),required=True)
            for item in (self.minutes,self.seconds,self.hundredths):self.add_item(item)
    async def on_submit(self,interaction):
        try:
            if not self.race.value.isdigit() or int(self.race.value)<1:raise ValueError("El número de carrera debe ser positivo.")
            payload={**self.row,"id_evento":self.flow.event_id,"numero_carrera":int(self.race.value),"estatus":"Conforme","url_imagen_respaldo":self.image_url,"id_usuario_registro":str(interaction.user.id)}
            if self.drift:
                score=float(self.score.value.replace(",","."))
                if score<0:raise ValueError("El puntaje no puede ser negativo.")
                payload["puntaje_drift"]=score
            else:
                vals=[int(self.minutes.value),int(self.seconds.value),int(self.hundredths.value)]
                if vals[0]<0 or not 0<=vals[1]<=59 or not 0<=vals[2]<=99:raise ValueError("Revisa minutos, segundos y centésimas.")
                payload.update(dict(zip(("minutos","segundos","centesimas"),vals)))
            await interaction.response.defer(ephemeral=True,thinking=True)
            await api("save_result",result=payload)
            await interaction.followup.send(await tr(interaction.guild_id,"results.saved","Resultado guardado para **{nombre}**.",nombre=self.row.get("nombre_usuario_juego"),user_id=interaction.user.id),ephemeral=True)
            await maybe_results_ready(self.event)
        except ValueError as exc:
            if interaction.response.is_done():await interaction.followup.send(str(exc),ephemeral=True)
            else:await interaction.response.send_message(str(exc),ephemeral=True)
        except Exception:
            log.exception("No se pudo guardar resultado");await interaction_error(interaction,"results.save.error","No se pudo guardar el resultado. Comprueba el formato y vuelve a intentarlo.")


@bot.event
async def on_message(message: discord.Message):
    await bot.process_commands(message)
    if message.author.bot or not message.guild or not message.attachments:return
    images=[a for a in message.attachments if (a.content_type or "").startswith("image/") or a.filename.lower().endswith((".png",".jpg",".jpeg",".webp"))]
    if not images:return
    try:
        cfg=await config(message.guild.id)
        if str(message.channel.id)!=str(cfg.get("id_canal_admin_eventos")):return
        if not isinstance(message.author,discord.Member) or not await is_admin_member(message.author,cfg):return
        events=await api("list_active_events")
        active=[e for e in events or [] if str(e.get("id_servidor_creador"))==str(message.guild.id) and e.get("estado")=="resultados_en_captura"]
        if not active:return
        first=images[0]
        prompt=await tr(message.guild.id,"results.image.received","Selecciona el evento para esta evidencia.",user_id=message.author.id)
        sent=await message.channel.send(content=prompt,view=ResultFlowView(message.author.id,message.guild.id,first.url,active))
        # Fill the server-authored result selector without creating additional prompt messages.
        if len(active)==1:
            view=await make_result_participant_view(message.author.id,message.guild.id,first.url,active[0])
            await sent.edit(content=await tr(message.guild.id,"results.participant.prompt","Selecciona al participante de esta evidencia."),view=view)
    except Exception:
        log.exception("No se pudo iniciar captura de resultado desde adjunto")


async def publish_closed_results(event):
    rows=await api("list_participants",id_evento=event["id_evento"])
    drift="drift" in str(event.get("modalidad"," ")).casefold();ordered=best_per_participant(rows or [],drift)
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    for part in parts or []:
        if part.get("estado_participacion") not in ("publicado","aceptado","cerrado"):continue
        gid=int_field(part.get("id_servidor"));guild=bot.get_guild(gid)
        if not guild:continue
        cfg=await config(gid);channel=guild.get_channel(int_field(cfg.get("id_canal_inscripciones")))
        if not channel:continue
        if await find_message(channel,part.get("id_mensaje_resultados")):continue
        lines=[]
        for i,r in enumerate(ordered,1):
            lines.append(f"**#{i} {discord.utils.escape_markdown(str(r.get('nombre_usuario_juego') or '—'))}** · {discord.utils.escape_markdown(str(r.get('nombre_servidor') or ''))} · {display_score(r,drift)}")
        embed=discord.Embed(title=await tr(gid,"results.published.title","Resultados: {nombre_evento}",nombre_evento=event.get("nombre_evento"),lang=cfg.get("idioma")),description="\n".join(lines)[:4000],color=0xC63D4D);embed.set_footer(text=f"event_id:{event['id_evento']} kind:results")
        msg=await channel.send(embed=embed)
        await api("update_clan_participation",id_evento=event["id_evento"],id_servidor=str(gid),patch={"id_mensaje_resultados":str(msg.id)})


class HistoryView(OwnedView):
    def __init__(self,owner_id,guild_id,root):
        super().__init__(owner_id,300);self.guild_id,self.root=guild_id,root
        options=[discord.SelectOption(label="General",value="general"),discord.SelectOption(label="Por fechas",value="dates"),discord.SelectOption(label="Por modalidad",value="mode"),discord.SelectOption(label="Por clan/servidor",value="server")]
        self.add_item(HistoryFilterSelect(self,options))


class HistoryFilterSelect(discord.ui.Select):
    def __init__(self,view,options):self.parent=view;super().__init__(placeholder="¿Qué historial quieres consultar?",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        choice=self.values[0]
        if choice=="dates":return await interaction.response.send_modal(HistoryDateModal(self.parent))
        if choice=="mode":
            await interaction.response.defer()
            rows=await catalog(interaction.guild_id,interaction.user.id,interaction.locale);modes=sorted(set(str(r.get("modalidad_es")) for r in rows))
            return await interaction.message.edit(content=await tr(interaction.guild_id,"history.mode.prompt","Selecciona una modalidad."),view=HistoryModeView(self.parent,modes))
        if choice=="server":
            await interaction.response.defer()
            try:servers=await api("list_servers")
            except ApiError:servers=[]
            return await interaction.message.edit(content=await tr(interaction.guild_id,"history.server.prompt","Selecciona un servidor."),view=HistoryServerView(self.parent,servers or [],0))
        await interaction.response.defer()
        await show_history(self.parent.root,interaction.guild_id,{})


class HistoryDateModal(discord.ui.Modal):
    def __init__(self,history_view):
        super().__init__(title="Filtrar historial por fechas");self.parent=history_view
        self.start=discord.ui.TextInput(label="Desde (DD/MM/AAAA)",max_length=10,required=True)
        self.end=discord.ui.TextInput(label="Hasta (DD/MM/AAAA)",max_length=10,required=True)
        self.add_item(self.start);self.add_item(self.end)
    async def on_submit(self,interaction):
        try:
            a=datetime.strptime(self.start.value,"%d/%m/%Y").replace(tzinfo=timezone.utc);b=datetime.strptime(self.end.value,"%d/%m/%Y").replace(tzinfo=timezone.utc)+timedelta(days=1)
            if b<a:raise ValueError()
            await interaction.response.defer()
            await show_history(self.parent.root,interaction.guild_id,{"fecha_desde":a.isoformat(),"fecha_hasta":b.isoformat()})
        except ValueError:await interaction.response.send_message(await tr(interaction.guild_id,"history.date.invalid","Usa DD/MM/AAAA y asegúrate de que la fecha inicial no sea posterior a la final."),ephemeral=True)


class HistoryModeView(OwnedView):
    def __init__(self,parent,modes):
        super().__init__(parent.owner_id,300);self.parent=parent
        self.add_item(HistoryModeSelect(parent,modes[:25]))


class HistoryModeSelect(discord.ui.Select):
    def __init__(self,parent,modes):self.parent=parent;super().__init__(placeholder="Modalidad",min_values=1,max_values=1,options=[discord.SelectOption(label=m[:100],value=m[:100]) for m in modes])
    async def callback(self,interaction):
        await interaction.response.defer()
        await show_history(self.parent.root,interaction.guild_id,{"modalidad":self.values[0]})


class HistoryServerView(OwnedView):
    def __init__(self,parent,servers,page):
        super().__init__(parent.owner_id,300);self.parent,self.servers,self.page=parent,servers,page;start=page*24;chunk=servers[start:start+24];opts=[discord.SelectOption(label=str(r.get("nombre_clan") or r.get("nombre_servidor") or "Servidor")[:100],value=str(r.get("id_servidor"))) for r in chunk]
        if start+24<len(servers):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        if opts:self.add_item(HistoryServerSelect(parent,servers,page,opts))


class HistoryServerSelect(discord.ui.Select):
    def __init__(self,parent,servers,page,options):self.parent,self.servers,self.page=parent,servers,page;super().__init__(placeholder="Servidor",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=HistoryServerView(self.parent,self.servers,self.page+1))
        await interaction.response.defer()
        await show_history(self.parent.root,interaction.guild_id,{"id_servidor_participante":self.values[0]})


async def show_history(root_interaction,guild_id,filters):
    try:
        events=await api("history",filters=filters)
        events=sorted(events or [],key=lambda e:str(e.get("fecha_hora_inicio") or ""),reverse=True)[:10]
        if not events:
            return await root_interaction.edit_original_response(content=await tr(guild_id,"history.empty","No hay eventos para ese filtro."),view=None)
        embeds=[]
        for event in events:
            embed=await event_embed(event,guild_id)
            drift="drift" in str(event.get("modalidad"," ")).casefold();rows=event.get("participantes") or [];ranking=best_per_participant(rows,drift)
            lines=[f"#{i} {r.get('nombre_usuario_juego')} · {display_score(r,drift)} · {r.get('nombre_servidor')}" for i,r in enumerate(ranking[:3],1)]
            if lines:embed.add_field(name=await tr(guild_id,"history.podium","Ranking"),value="\n".join(lines)[:1024],inline=False)
            embeds.append(embed)
        await root_interaction.edit_original_response(content=None,embeds=embeds,view=None)
    except Exception:
        log.exception("Error consultando historial");await root_interaction.edit_original_response(content=await tr(guild_id,"history.error","No se pudo consultar el historial. Inténtalo de nuevo."),view=None)


@bot.tree.command(name="historial-events",description="Browse public event history by dates, mode or server")
async def history_command(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    root=interaction
    await interaction.edit_original_response(content=await tr(interaction.guild_id,"history.filter.prompt","Elige un filtro para consultar eventos y resultados."),view=HistoryView(interaction.user.id,interaction.guild_id,root))


async def send_completion_prompt(event, *, reminder=False):
    gid=int_field(event.get("id_servidor_creador"));cfg=await config(gid);channel=bot.get_channel(int_field(cfg.get("id_canal_admin_eventos")))
    if not channel:return
    footer=f"event_id:{event['id_evento']} kind:completion"
    async for msg in channel.history(limit=100):
        if msg.author.id==bot.user.id and msg.embeds and (msg.embeds[0].footer.text or "")==footer and msg.components:
            return
    title=await tr(gid,"event.complete.question","¿Culminó este evento?",lang=cfg.get("idioma"))
    desc=await tr(gid,"event.complete.reminder" if reminder else "event.complete.instructions","Cuando hayan terminado las carreras, indica si el evento culminó.",lang=cfg.get("idioma"))
    embed=discord.Embed(title=title,description=desc,color=0xC63D4D);embed.set_footer(text=footer)
    await channel.send(embed=embed,view=CompletionView())


async def disable_signup_messages(event):
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    for part in parts or []:
        if not part.get("id_mensaje_evento"):continue
        guild=bot.get_guild(int_field(part.get("id_servidor")))
        channel=guild.get_channel(int_field(part.get("id_canal_inscripciones"))) if guild else None
        message=await find_message(channel,part.get("id_mensaje_evento"))
        if message:
            try:await message.edit(view=None)
            except discord.HTTPException:log.warning("Could not close signup message for event %s",event["id_evento"])


async def expire_invites(event):
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    for part in parts or []:
        if part.get("estado_participacion")!="pendiente":continue
        guild=bot.get_guild(int_field(part.get("id_servidor")))
        channel=guild.get_channel(int_field(part.get("id_canal_admin"))) if guild else None
        message=await find_message(channel,part.get("id_mensaje_invitacion"))
        if message:
            try:await message.edit(view=None)
            except discord.HTTPException:pass
        await api("update_clan_participation",id_evento=event["id_evento"],id_servidor=part["id_servidor"],patch={"estado_participacion":"expirado","fecha_hora_decision":datetime.now(timezone.utc).isoformat()})


async def delete_event_publications(event):
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    event_id=event["id_evento"]
    for part in parts or []:
        guild=bot.get_guild(int_field(part.get("id_servidor")))
        if not guild:continue
        for channel_key,message_key in (("id_canal_admin","id_mensaje_invitacion"),("id_canal_inscripciones","id_mensaje_evento"),("id_canal_inscripciones","id_mensaje_resultados")):
            channel=guild.get_channel(int_field(part.get(channel_key)))
            message=await find_message(channel,part.get(message_key))
            if message:
                try:await message.delete()
                except discord.HTTPException:pass
        # Also remove only bot messages carrying this event's marker, never member posts/evidence.
        admin_ch=guild.get_channel(int_field(part.get("id_canal_admin")))
        signup_ch=guild.get_channel(int_field(part.get("id_canal_inscripciones")))
        for channel in (admin_ch,signup_ch):
            if not channel:continue
            try:
                async for msg in channel.history(limit=500):
                    if msg.author.id==bot.user.id and event_id_from(msg)==event_id:
                        await msg.delete()
            except discord.HTTPException:log.warning("Could not sweep event messages in %s",channel.id)
    await api("update_event",id_evento=event_id,patch={"fecha_hora_eliminacion_publicaciones":datetime.now(timezone.utc).isoformat()})


async def lifecycle_tick():
    try:
        events=await api("list_active_events")
        now=datetime.now(timezone.utc)
        for event in events or []:
            start=as_datetime(event.get("fecha_hora_inicio"));closed=as_datetime(event.get("fecha_hora_cierre"));state=str(event.get("estado") or "")
            if not start:continue
            try:
                if state in ("publicado","esperando_inicio") and start-timedelta(hours=1)<=now<start:
                    await expire_invites(event)
                if state in ("publicado","esperando_inicio","en_curso") and start<=now:
                    await api("update_event",id_evento=event["id_evento"],patch={"estado":"esperando_confirmacion_culminacion"})
                    event["estado"]="esperando_confirmacion_culminacion";event["fecha_hora_actualizacion"]=now.isoformat()
                    await disable_signup_messages(event);await send_completion_prompt(event)
                    continue
                if state=="esperando_confirmacion_culminacion":
                    last=as_datetime(event.get("fecha_hora_actualizacion")) or start
                    if now-last>=timedelta(hours=1):
                        await send_completion_prompt(event,reminder=True)
                        await api("update_event",id_evento=event["id_evento"],patch={"fecha_hora_actualizacion":now.isoformat()})
                elif state=="resultados_listos":
                    await ensure_final_review(event)
                elif state=="cerrado":
                    await publish_closed_results(event)
                    if closed and now>=closed+timedelta(hours=24) and not event.get("fecha_hora_eliminacion_publicaciones"):
                        await delete_event_publications(event)
            except Exception:
                log.exception("Lifecycle step failed for event %s",event.get("id_evento"))
    except Exception:
        log.exception("Could not load event lifecycle data")


@tasks.loop(minutes=1)
async def lifecycle_loop():
    await lifecycle_tick()


@lifecycle_loop.before_loop
async def before_lifecycle():
    await bot.wait_until_ready()


@bot.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    if before.position==after.position:return
    try:
        cfg=await config(after.guild.id,fresh=True)
        valid=await hierarchy_valid(after.guild,cfg)
        if valid:
            hierarchy_alerted.discard(after.guild.id);return
        if after.guild.id in hierarchy_alerted:return
        channel=after.guild.get_channel(int_field(cfg.get("id_canal_admin_eventos")))
        if channel:
            await channel.send(await tr(after.guild.id,"roles.hierarchy.repair_required","Se necesita ejecutar el comando `/adjust-role` para restablecer la funcionalidad del sistema.",lang=cfg.get("idioma")))
            hierarchy_alerted.add(after.guild.id)
    except Exception:log.exception("Could not check role hierarchy after update")


async def health(_request):
    return web.json_response({"ok":True,"service":"Events.xyz","discord_ready":bot.is_ready()})


async def main():
    if not all((TOKEN,SHEETS_URL,SHEETS_SECRET)):
        raise RuntimeError("Configura DISCORD_TOKEN, SHEETS_API_URL y SHEETS_API_SECRET como variables de entorno.")
    app=web.Application();app.router.add_get("/",health);app.router.add_get("/healthz",health)
    runner=web.AppRunner(app);await runner.setup()
    port=int(os.getenv("PORT","10000"));site=web.TCPSite(runner,"0.0.0.0",port);await site.start()
    log.info("Health server listening on port %s",port)
    try:await bot.start(TOKEN)
    finally:
        await runner.cleanup()
        if session and not session.closed:await session.close()


if __name__=="__main__":
    asyncio.run(main())
"""Events.xyz Discord bot. Sheets are the source of configuration and state."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
LANGS = {"es", "en", "ru", "pt_br", "ro"}
LANG_NAMES = {"es": "Español", "en": "English", "ru": "Русский", "pt_br": "Português (Brasil)", "ro": "Română"}
ADMIN_ROLE = "Admin Eventos"
CATEGORY = "🏁 Eventos 🏁"
CHANNEL_INFO = "⚠️-info-importante"
CHANNEL_ADMIN = "⚙️-administrar-eventos"
CHANNEL_SIGNUPS = "✏️-inscripciones"
CACHE_SECONDS = 240
session: aiohttp.ClientSession | None = None
translation_rows: tuple[float, dict[str, dict]] = (0, {})
preference_cache: dict[str, tuple[float, dict]] = {}
server_cache: dict[str, tuple[float, dict]] = {}
hierarchy_alerted: set[int] = set()

TZ_GROUPS = {
    "north_america": [("Los Angeles", "America/Los_Angeles"), ("Vancouver", "America/Vancouver"), ("Ciudad de México", "America/Mexico_City"), ("Chicago", "America/Chicago"), ("San José", "America/Costa_Rica"), ("Washington D.C.", "America/New_York"), ("Ottawa", "America/Toronto"), ("La Habana", "America/Havana"), ("Panamá", "America/Panama")],
    "south_america": [("Bogotá", "America/Bogota"), ("Quito", "America/Guayaquil"), ("Lima", "America/Lima"), ("Santiago", "America/Santiago"), ("La Paz", "America/La_Paz"), ("Caracas", "America/Caracas"), ("Asunción", "America/Asuncion"), ("Buenos Aires", "America/Argentina/Buenos_Aires"), ("Brasilia", "America/Sao_Paulo"), ("Montevideo", "America/Montevideo")],
    "europe_africa": [("Londres", "Europe/London"), ("Dublín", "Europe/Dublin"), ("Lisboa", "Europe/Lisbon"), ("Reikiavik", "Atlantic/Reykjavik"), ("Rabat", "Africa/Casablanca"), ("Madrid", "Europe/Madrid"), ("París", "Europe/Paris"), ("Berlín", "Europe/Berlin"), ("Roma", "Europe/Rome"), ("Argel", "Africa/Algiers"), ("Atenas", "Europe/Athens"), ("Helsinki", "Europe/Helsinki"), ("El Cairo", "Africa/Cairo"), ("Johannesburgo", "Africa/Johannesburg")],
    "middle_east_africa": [("Moscú", "Europe/Moscow"), ("Riad", "Asia/Riyadh"), ("Nairobi", "Africa/Nairobi"), ("Bagdad", "Asia/Baghdad"), ("Abu Dabi", "Asia/Dubai"), ("Mascate", "Asia/Muscat")],
    "asia": [("Nueva Delhi", "Asia/Kolkata"), ("Colombo", "Asia/Colombo"), ("Bangkok", "Asia/Bangkok"), ("Yakarta", "Asia/Jakarta"), ("Hanói", "Asia/Ho_Chi_Minh"), ("Pekín", "Asia/Shanghai"), ("Singapur", "Asia/Singapore"), ("Manila", "Asia/Manila"), ("Taipéi", "Asia/Taipei"), ("Perth", "Australia/Perth"), ("Tokio", "Asia/Tokyo"), ("Seúl", "Asia/Seoul")],
    "oceania": [("Sídney", "Australia/Sydney"), ("Puerto Moresby", "Pacific/Port_Moresby"), ("Wellington", "Pacific/Auckland"), ("Suva", "Pacific/Fiji"), ("Apia", "Pacific/Apia"), ("Nuku'alofa", "Pacific/Tongatapu")],
}
TZ_REGION_LABELS = {
    "es": ["América del Norte y Central", "América del Sur", "Europa y África occidental/central", "Medio Oriente y África oriental", "Asia meridional, central y oriental", "Oceanía y Pacífico"],
    "en": ["North and Central America", "South America", "Europe and western/central Africa", "Middle East and eastern Africa", "South, Central and East Asia", "Oceania and the Pacific"],
    "ru": ["Северная и Центральная Америка", "Южная Америка", "Европа и Западная/Центральная Африка", "Ближний Восток и Восточная Африка", "Южная, Центральная и Восточная Азия", "Океания и Тихий океан"],
    "pt_br": ["América do Norte e Central", "América do Sul", "Europa e África Ocidental/Central", "Oriente Médio e África Oriental", "Sul, Centro e Leste da Ásia", "Oceania e Pacífico"],
    "ro": ["America de Nord și Centrală", "America de Sud", "Europa și Africa de Vest/Centrală", "Orientul Mijlociu și Africa de Est", "Asia de Sud, Centrală și de Est", "Oceania și Pacific"],
}
TZ_REGION_KEYS = list(TZ_GROUPS)


def lang_code(value: str | None) -> str:
    value = str(value or "es").lower().replace("-", "_")
    if value.startswith("pt"):
        return "pt_br"
    return value if value in LANGS else "es"


class ApiError(RuntimeError):
    pass


async def api(action: str, **payload):
    if not session or session.closed:
        raise ApiError("La conexión con la base de datos no está disponible.")
    try:
        async with session.post(SHEETS_URL, json={"token": SHEETS_SECRET, "action": action, **payload}, timeout=aiohttp.ClientTimeout(total=25)) as response:
            body = await response.json(content_type=None)
            if response.status >= 400 or not body.get("ok"):
                raise ApiError(str(body.get("error") or f"HTTP {response.status}"))
            return body.get("data")
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise ApiError("No se pudo conectar con la base de datos.") from exc


async def config(guild_id: int | str, fresh: bool = False) -> dict:
    key = str(guild_id)
    now = asyncio.get_running_loop().time()
    cached = server_cache.get(key)
    if not fresh and cached and cached[0] > now:
        return cached[1]
    result = await api("get_server", id_servidor=key)
    result = result or {}
    server_cache[key] = (now + CACHE_SECONDS, result)
    return result


async def preferences(user_id: int | str) -> dict:
    key = str(user_id)
    now = asyncio.get_running_loop().time()
    cached = preference_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    result = await api("get_user_preferences", id_usuario_discord=key)
    result = result or {}
    preference_cache[key] = (now + CACHE_SECONDS, result)
    return result


async def language(guild_id=None, user_id=None, locale=None) -> str:
    if user_id:
        pref = await preferences(user_id)
        if pref.get("idioma_preferido"):
            return lang_code(pref["idioma_preferido"])
    if locale:
        loc = str(locale).lower()
        for code in LANGS:
            if loc.startswith(code.split("_")[0]):
                return code
    if guild_id:
        cfg = await config(guild_id)
        return lang_code(cfg.get("idioma"))
    return "es"


def cached_language(guild_id=None, user_id=None, locale=None) -> str:
    if user_id:
        cached = preference_cache.get(str(user_id))
        if cached and cached[0] > asyncio.get_running_loop().time() and cached[1].get("idioma_preferido"):
            return lang_code(cached[1]["idioma_preferido"])
    if locale:
        raw = str(locale).lower().replace("-", "_")
        if raw.startswith("pt"):
            return "pt_br"
        short = raw.split("_")[0]
        if short in LANGS:
            return short
    if guild_id:
        cached = server_cache.get(str(guild_id))
        if cached and cached[0] > asyncio.get_running_loop().time():
            return lang_code(cached[1].get("idioma"))
    return "es"


async def translations(force=False) -> dict[str, dict]:
    global translation_rows
    now = asyncio.get_running_loop().time()
    if not force and translation_rows[0] > now:
        return translation_rows[1]
    rows = await api("list_translations")
    mapping = {str(row.get("clave")): row for row in rows or [] if row.get("clave")}
    translation_rows = (now + CACHE_SECONDS, mapping)
    return mapping


class FormatValues(dict):
    def __missing__(self, key):
        return "{" + key + "}"


async def tr(guild_id, key: str, fallback: str | None = None, *, user_id=None, locale=None, lang=None, **values) -> str:
    code = lang_code(lang) if lang else await language(guild_id, user_id, locale)
    try:
        row = (await translations()).get(key, {})
    except ApiError:
        row = {}
    value = row.get(code) or row.get("es") or fallback or key
    if row and not row.get(code):
        log.warning("Translation missing: key=%s language=%s", key, code)
    try:
        return str(value).format_map(FormatValues(values))
    except (ValueError, TypeError):
        return str(value)


async def catalog(guild_id=None, user_id=None, locale=None) -> list[dict]:
    rows = await api("list_maps")
    code = await language(guild_id, user_id, locale)
    modality_col = f"modalidad_{code}"
    cooked = []
    for row in rows or []:
        modality = str(row.get(modality_col) or row.get("modalidad_es") or "").strip()
        game = str(row.get("juego") or "").strip()
        map_general = str(row.get("mapa_general") or "").strip()
        if not modality or not game or not map_general:
            continue
        cooked.append({**row, "_mode": modality, "_map": str(row.get("mapa_cirílico") if code == "ru" else map_general), "_canonical_map": map_general})
    return cooked


def parse_event_datetime(date_text: str, time_text: str, zone_name: str) -> tuple[datetime, list[datetime]]:
    try:
        naive = datetime.strptime(f"{date_text.strip()} {time_text.strip()}", "%d/%m/%Y %H:%M")
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Usa fecha DD/MM/AAAA, hora HH:MM y una zona horaria válida.") from exc
    candidates = []
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=zone, fold=fold)
        roundtrip = candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if roundtrip == naive and all(candidate.utcoffset() != saved.utcoffset() for saved in candidates):
            candidates.append(candidate)
    if not candidates:
        raise ValueError("Esa hora local no existe por el cambio de horario. Elige otra hora.")
    if len(candidates) > 1:
        return naive, candidates
    if candidates[0].astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise ValueError("La fecha y hora deben ser futuras.")
    return candidates[0], []


def as_datetime(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def event_id_from(message: discord.Message) -> str | None:
    for embed in message.embeds:
        footer = embed.footer.text or ""
        match = re.search(r"event_id:([\w-]+)", footer)
        if match:
            return match.group(1)
    return None


def int_field(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return 0


async def interaction_error(interaction: discord.Interaction, key="error.generic", fallback="No se pudo completar la acción."):
    text = await tr(interaction.guild_id, key, fallback, user_id=interaction.user.id, locale=interaction.locale)
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


async def check_admin(interaction: discord.Interaction, *, channel=True) -> tuple[bool, dict]:
    if not interaction.guild or not interaction.guild_id:
        await interaction_error(interaction, "error.guild_only", "Este comando solo se usa dentro de un servidor.")
        return False, {}
    try:
        cfg = await config(interaction.guild_id)
    except ApiError:
        await interaction_error(interaction, "error.sheet_unavailable", "La configuración no está disponible. Intenta más tarde.")
        return False, {}
    role_id = int_field(cfg.get("id_rol_admin_eventos"))
    role = interaction.guild.get_role(role_id) if role_id else None
    if not cfg or not role or role not in getattr(interaction.user, "roles", []):
        await interaction_error(interaction, "admin.role.required", "Necesitas el rol **Admin Eventos**.")
        return False, cfg
    if channel and str(interaction.channel_id) != str(cfg.get("id_canal_admin_eventos")):
        await interaction_error(interaction, "admin.command.channel", f"Usa este comando en el canal {CHANNEL_ADMIN}.")
        return False, cfg
    return True, cfg


class EventsBot(commands.Bot):
    async def setup_hook(self):
        global session
        session = aiohttp.ClientSession()
        self.add_view(SignupView())
        self.add_view(InviteView())
        self.add_view(CompletionView())
        self.add_view(FinalReviewView())
        try:
            log.info("Sheet schema: %s", await api("health"))
            await translations(force=True)
        except Exception:
            log.exception("Events.xyz inició en modo seguro: no pudo validar la API de Apps Script")
        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        lifecycle_loop.start()

    async def close(self):
        if lifecycle_loop.is_running():
            lifecycle_loop.cancel()
        if session and not session.closed:
            await session.close()
        await super().close()


intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # Requerido para detectar imágenes de resultados en el canal admin.
bot = EventsBot(command_prefix="!", intents=intents)


class OwnedView(discord.ui.View):
    def __init__(self, owner_id: int, timeout=300):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(await tr(interaction.guild_id, "interaction.owner_only", "Este panel pertenece a otra persona.", user_id=interaction.user.id), ephemeral=True)
            return False
        return True


class LanguageSelect(discord.ui.Select):
    def __init__(self, owner_view, selected="es"):
        self.owner_view = owner_view
        super().__init__(placeholder="Idioma / Language / Язык", min_values=1, max_values=1, options=[discord.SelectOption(label=LANG_NAMES[c], value=c, default=c == selected) for c in ("es","en","ru","pt_br","ro")])

    async def callback(self, interaction):
        self.owner_view.selected_language = self.values[0]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "language.confirm", "Idioma seleccionado: **{idioma}**.", idioma=LANG_NAMES[self.values[0]], user_id=interaction.user.id), view=LanguageSaveView(interaction.user.id, self.values[0]))


class LanguageSaveView(OwnedView):
    def __init__(self, owner_id, selected):
        super().__init__(owner_id, 180)
        self.selected = selected

    @discord.ui.button(label="Guardar / Save", style=discord.ButtonStyle.success)
    async def save(self, interaction, _):
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            await api("upsert_user_preferences", preferences={"id_usuario_discord": str(interaction.user.id), "idioma_preferido": self.selected})
            preference_cache.pop(str(interaction.user.id), None)
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "language.saved", "Idioma guardado: **{idioma}**.", idioma=LANG_NAMES[self.selected], lang=self.selected), view=None)
        except ApiError:
            await interaction_error(interaction, "error.save_failed", "No se pudo guardar el idioma. No se modificó tu preferencia.")


@bot.tree.command(name="language", description="Choose the language for your private app messages")
async def language_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    try:
        code = await language(interaction.guild_id, interaction.user.id, interaction.locale)
    except ApiError:
        code = cached_language(interaction.guild_id, interaction.user.id, interaction.locale)
    await interaction.edit_original_response(content=await tr(interaction.guild_id, "language.prompt", "Selecciona tu idioma.", user_id=interaction.user.id), view=LanguageView(interaction.user.id, code))


class LanguageView(OwnedView):
    def __init__(self, owner_id, selected):
        super().__init__(owner_id, 180)
        self.add_item(LanguageSelect(self, selected))


class SignupModal(discord.ui.Modal):
    def __init__(self, event_id, language_code, current="", edit=False):
        super().__init__(title="Inscripción al evento" if not edit else "Editar inscripción", timeout=300)
        self.event_id, self.code, self.edit = event_id, language_code, edit
        self.name = discord.ui.TextInput(label="Nombre de inscripción (nombre en el juego)", max_length=80, required=True, default=current or None, placeholder="Nombre en el juego")
        self.add_item(self.name)

    async def on_submit(self, interaction):
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            event = await api("get_event", id_evento=self.event_id)
            if not event:
                return await interaction_error(interaction, "event.not_available", "Este evento ya no está disponible.")
            payload = {"id_evento": self.event_id, "id_servidor_participante": str(interaction.guild_id), "nombre_servidor": interaction.guild.name, "nombre_usuario_juego": self.name.value.strip(), "id_usuario_discord": str(interaction.user.id)}
            if self.edit:
                await api("update_signup", participant=payload)
            else:
                await api("register", participant=payload)
            await interaction.followup.send(await tr(interaction.guild_id, "signup.confirmed", "{nombre}, tu inscripción quedó registrada.", nombre=discord.utils.escape_markdown(self.name.value.strip()), user_id=interaction.user.id), view=SignupActionsView(interaction.user.id, self.event_id, self.name.value.strip(), self.code), ephemeral=True)
        except ApiError as exc:
            key = "signup.closed" if "inscripciones_cerradas" in str(exc) else "signup.error"
            await interaction_error(interaction, key, "No se pudo registrar la inscripción. Comprueba que el evento siga abierto e inténtalo otra vez.")
        except Exception:
            log.exception("Error registrando inscripción")
            await interaction_error(interaction, "signup.error", "No se pudo registrar la inscripción.")


class SignupView(discord.ui.View):
    def __init__(self, label="Inscribirme"):
        super().__init__(timeout=None)
        self.add_item(SignupButton(label))


class SignupButton(discord.ui.Button):
    def __init__(self, label="Inscribirme"):
        super().__init__(label=label[:80], style=discord.ButtonStyle.primary, custom_id="events:signup")

    async def callback(self, interaction):
        event_id = event_id_from(interaction.message)
        if not event_id:
            return await interaction_error(interaction, "signup.no_event_id", "No pude identificar el evento de esta publicación.")
        code = cached_language(interaction.guild_id, interaction.user.id, interaction.locale)
        await interaction.response.send_modal(SignupModal(event_id, code))


class SignupActionsView(OwnedView):
    def __init__(self, owner_id, event_id, current, code):
        super().__init__(owner_id, 600)
        self.event_id, self.current, self.code = event_id, current, code

    @discord.ui.button(label="Editar", style=discord.ButtonStyle.secondary)
    async def edit_signup(self, interaction, _):
        await interaction.response.send_modal(SignupModal(self.event_id, self.code, self.current, True))

    @discord.ui.button(label="Cancelar inscripción", style=discord.ButtonStyle.danger)
    async def cancel_signup(self, interaction, _):
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "signup.cancel.confirm", "¿Cancelar tu inscripción?", user_id=interaction.user.id), view=CancelSignupView(self.owner_id, self.event_id))


class CancelSignupView(OwnedView):
    def __init__(self, owner_id, event_id):
        super().__init__(owner_id, 180); self.event_id = event_id

    @discord.ui.button(label="Confirmar cancelación", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, _):
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            await api("unregister", id_evento=self.event_id, id_usuario_discord=str(interaction.user.id))
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "signup.cancelled", "Inscripción cancelada.", user_id=interaction.user.id), view=None)
        except ApiError:
            await interaction_error(interaction, "signup.error", "No se pudo cancelar; las inscripciones pueden haber cerrado.")

    @discord.ui.button(label="Volver", style=discord.ButtonStyle.secondary)
    async def back(self, interaction, _):
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "signup.confirmed", "Tu inscripción sigue activa.", user_id=interaction.user.id), view=None)


class InviteView(discord.ui.View):
    def __init__(self, lang="es"):
        super().__init__(timeout=None)
        self.add_item(InviteButton(True, lang)); self.add_item(InviteButton(False, lang))


class InviteButton(discord.ui.Button):
    def __init__(self, accept, lang="es"):
        self.accept = accept
        label = {"es": "Aceptar" if accept else "Rechazar", "en": "Accept" if accept else "Reject", "ru": "Принять" if accept else "Отклонить", "pt_br": "Aceitar" if accept else "Recusar", "ro": "Acceptă" if accept else "Respinge"}[lang_code(lang)]
        super().__init__(label=label, style=discord.ButtonStyle.success if accept else discord.ButtonStyle.danger, custom_id="events:invite:accept" if accept else "events:invite:reject")

    async def callback(self, interaction):
        event_id = event_id_from(interaction.message)
        if not event_id or not interaction.guild_id:
            return await interaction_error(interaction, "event.not_available", "Esta invitación ya no está disponible.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, cfg = await check_admin(interaction)
        if not ok: return
        try:
            event = await api("get_event", id_evento=event_id)
            parts = await api("list_clan_participations", id_evento=event_id)
            part = next((p for p in parts or [] if str(p.get("id_servidor")) == str(interaction.guild_id)), None)
            if not event or not part or part.get("estado_participacion") != "pendiente":
                return await interaction_error(interaction, "invite.no_longer_pending", "La invitación ya fue respondida o venció.")
            if not self.accept:
                await api("update_clan_participation", id_evento=event_id, id_servidor=str(interaction.guild_id), patch={"estado_participacion": "rechazado", "id_usuario_decision": str(interaction.user.id)})
                await interaction.message.edit(view=None)
                return await interaction.followup.send(await tr(interaction.guild_id, "invite.rejected", "Invitación rechazada.", user_id=interaction.user.id), ephemeral=True)
            signup = interaction.guild.get_channel(int_field(cfg.get("id_canal_inscripciones")))
            if not signup or not signup.permissions_for(interaction.guild.me).send_messages:
                return await interaction_error(interaction, "invite.signup_channel_missing", "No pude publicar el evento en el canal de inscripciones. Revisa el canal configurado y vuelve a intentarlo.")
            await api("update_clan_participation", id_evento=event_id, id_servidor=str(interaction.guild_id), patch={"estado_participacion": "aceptado", "id_usuario_decision": str(interaction.user.id), "fecha_hora_decision": datetime.now(timezone.utc).isoformat()})
            confirmed = json_list(event.get("servidores_confirmados_ids"))
            if str(interaction.guild_id) not in confirmed: confirmed.append(str(interaction.guild_id))
            await api("update_event", id_evento=event_id, patch={"servidores_confirmados_ids": confirmed, "estado": "publicado"})
            try:
                await publish_to_server(event, interaction.guild, cfg)
            except Exception:
                await api("update_clan_participation", id_evento=event_id, id_servidor=str(interaction.guild_id), patch={"estado_participacion": "pendiente", "id_usuario_decision": "", "fecha_hora_decision": ""})
                confirmed = [x for x in confirmed if x != str(interaction.guild_id)]
                await api("update_event", id_evento=event_id, patch={"servidores_confirmados_ids": confirmed})
                raise
            await interaction.message.edit(view=None)
            await interaction.followup.send(await tr(interaction.guild_id, "invite.accepted", "Invitación aceptada y evento publicado en Inscripciones.", user_id=interaction.user.id), ephemeral=True)
        except Exception:
            log.exception("Error procesando invitación %s en servidor %s", event_id, interaction.guild_id)
            await interaction_error(interaction, "invite.accept.error", "No se pudo procesar la invitación; puedes reintentar si sigue pendiente.")


def json_list(value) -> list[str]:
    if isinstance(value, list): return [str(v) for v in value]
    try: return [str(v) for v in json.loads(value or "[]")]
    except (ValueError, TypeError): return []


async def event_embed(event: dict, guild_id: int, *, language_code_override=None) -> discord.Embed:
    code = lang_code(language_code_override) if language_code_override else await language(guild_id)
    rows = await api("list_maps")
    row = next((r for r in rows or [] if str(r.get("juego")) == str(event.get("juego")) and str(r.get("mapa_general")) == str(event.get("mapa")) and str(r.get("modalidad_es")) == str(event.get("modalidad"))), {})
    modality = row.get(f"modalidad_{code}") or row.get("modalidad_es") or event.get("modalidad")
    map_name = row.get("mapa_cirílico") if code == "ru" else row.get("mapa_general")
    embed = discord.Embed(title=str(event.get("nombre_evento") or "Evento")[:256], color=0xC63D4D)
    kind = await tr(guild_id, "event.type.internal" if event.get("tipo_evento") == "interno" else "event.type.clans", "Evento Interno" if event.get("tipo_evento") == "interno" else "Evento Entre Clanes", lang=code)
    embed.set_author(name=kind)
    embed.add_field(name=await tr(guild_id, "event.field.mode", "Modalidad", lang=code), value=str(modality or "—"), inline=True)
    embed.add_field(name=await tr(guild_id, "event.field.map", "Mapa", lang=code), value=f"{map_name or event.get('mapa')} ({event.get('juego')})", inline=True)
    dt = as_datetime(event.get("fecha_hora_inicio"))
    if dt:
        ts = int(dt.timestamp()); embed.add_field(name=await tr(guild_id, "event.field.start", "Fecha y hora", lang=code), value=f"<t:{ts}:F> · <t:{ts}:R>", inline=False)
    if event.get("descripcion"):
        embed.add_field(name=await tr(guild_id, "event.field.description", "Descripción", lang=code), value=str(event["descripcion"])[:1024], inline=False)
    if event.get("nombre_servidor_creador"):
        embed.add_field(name=await tr(guild_id, "event.field.management", "Servidor organizador", lang=code), value=str(event["nombre_servidor_creador"]), inline=False)
    embed.set_footer(text=f"event_id:{event.get('id_evento')}")
    return embed


async def find_message(channel, message_id):
    if not channel or not message_id: return None
    try: return await channel.fetch_message(int(message_id))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError): return None


async def publish_to_server(event: dict, guild: discord.Guild, cfg: dict):
    parts = await api("list_clan_participations", id_evento=event["id_evento"])
    part = next((p for p in parts or [] if str(p.get("id_servidor")) == str(guild.id)), {})
    channel = guild.get_channel(int_field(cfg.get("id_canal_inscripciones")))
    if not channel: raise ApiError("El canal de inscripciones no está configurado.")
    old = await find_message(channel, part.get("id_mensaje_evento"))
    if old:
        await old.edit(embed=await event_embed(event, guild.id), view=SignupView(await tr(guild.id, "signup.button.signup", "Inscribirme", lang=cfg.get("idioma"))))
        message = old
    else:
        message = await channel.send(embed=await event_embed(event, guild.id), view=SignupView(await tr(guild.id, "signup.button.signup", "Inscribirme", lang=cfg.get("idioma"))))
    await api("upsert_clan_participation", participation={**part, "id_evento": event["id_evento"], "id_servidor": str(guild.id), "nombre_servidor": guild.name, "estado_participacion": "publicado", "id_canal_inscripciones": str(channel.id), "id_mensaje_evento": str(message.id), "fecha_hora_publicacion": datetime.now(timezone.utc).isoformat()})


async def find_or_send_manual(channel: discord.TextChannel, key: str, body: str):
    footer = f"manual:{key}"
    async for msg in channel.history(limit=100):
        if msg.author.id == bot.user.id and msg.embeds and (msg.embeds[0].footer.text or "") == footer:
            embed = discord.Embed(description=body[:4000], color=0xC63D4D); embed.set_footer(text=footer)
            await msg.edit(embed=embed); return msg
    embed = discord.Embed(description=body[:4000], color=0xC63D4D); embed.set_footer(text=footer)
    return await channel.send(embed=embed)


async def build_server_resources(guild: discord.Guild, actor: discord.Member, code: str, zone: str, protected_ids: list[str]):
    me = guild.me
    if not me or not me.guild_permissions.manage_channels or not me.guild_permissions.manage_roles:
        raise ApiError("Faltan permisos Gestionar canales y Gestionar roles.")
    role = discord.utils.get(guild.roles, name=ADMIN_ROLE) or await guild.create_role(name=ADMIN_ROLE, reason="Events.xyz")
    if role >= me.top_role: raise ApiError("El rol de la app debe estar por encima de Admin Eventos en la lista de roles.")
    protected = [guild.get_role(int_field(rid)) for rid in protected_ids]
    protected = [r for r in protected if r and r != guild.default_role and r != role]
    floor = min([r.position for r in protected], default=me.top_role.position)
    target = min(me.top_role.position - 1, floor - 1)
    if target <= guild.default_role.position: raise ApiError("No hay espacio para ubicar Admin Eventos encima de los miembros. Ajusta la jerarquía y vuelve a ejecutar /setting-app.")
    if role.position != target: await role.edit(position=target, reason="Events.xyz: ordenar Admin Eventos")
    if role not in me.roles: await me.add_roles(role, reason="Events.xyz: permitir acceso a la configuración")
    if role < actor and role not in actor.roles: await actor.add_roles(role, reason="Events.xyz: administrador inicial")

    category_name = await tr(guild.id, "setup.category.name", CATEGORY, lang=code)
    info_name = await tr(guild.id, "setup.channel.info.name", CHANNEL_INFO, lang=code)
    admin_name = await tr(guild.id, "setup.channel.admin.name", CHANNEL_ADMIN, lang=code)
    signups_name = await tr(guild.id, "setup.channel.signups.name", CHANNEL_SIGNUPS, lang=code)
    category = discord.utils.get(guild.categories, id=int_field((await config(guild.id)).get("id_categoria_eventos")))
    category = category or discord.utils.get(guild.categories, name=category_name)
    everyone = guild.default_role
    cat_overwrites = {everyone: discord.PermissionOverwrite(view_channel=True), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True, manage_messages=True)}
    if category: await category.edit(name=category_name, overwrites=cat_overwrites)
    else: category = await guild.create_category(category_name, overwrites=cat_overwrites)
    admin_ow = {everyone: discord.PermissionOverwrite(view_channel=True, send_messages=False), role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True)}
    public_ow = {everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True, embed_links=True)}
    signup_ow = {everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False), me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True, embed_links=True)}
    async def ensure_channel(name, overwrites, current_id):
        channel = guild.get_channel(int_field(current_id)) if current_id else None
        if not isinstance(channel, discord.TextChannel): channel = discord.utils.get(category.text_channels, name=name)
        if channel: await channel.edit(name=name, category=category, overwrites=overwrites)
        else: channel = await guild.create_text_channel(name, category=category, overwrites=overwrites)
        return channel
    previous = await config(guild.id)
    info = await ensure_channel(info_name, public_ow, previous.get("id_canal_info_importante"))
    admin = await ensure_channel(admin_name, admin_ow, previous.get("id_canal_admin_eventos"))
    signups = await ensure_channel(signups_name, signup_ow, previous.get("id_canal_inscripciones"))
    # Persist only after all Discord resources and permissions have succeeded.
    cfg = await api("upsert_server", server={"id_servidor": str(guild.id), "nombre_servidor": guild.name, "nombre_clan": previous.get("nombre_clan") or guild.name, "idioma": code, "zona_horaria": zone, "id_categoria_eventos": str(category.id), "id_canal_info_importante": str(info.id), "id_canal_admin_eventos": str(admin.id), "id_canal_inscripciones": str(signups.id), "id_rol_admin_eventos": str(role.id), "id_usuario_instalador": str(actor.id), "id_usuario_editor": str(actor.id), "administradores_iniciales_ids": json.dumps(sorted(set(json_list(previous.get("administradores_iniciales_ids")) + [str(actor.id)]))), "permisos_confirmados": True, "estado_configuracion": "completado", "activo": True, "roles_protegidos_ids": json.dumps([str(r.id) for r in protected])})
    server_cache[str(guild.id)] = (asyncio.get_running_loop().time() + CACHE_SECONDS, cfg)
    for key, fallback in [("info.manual.setup", "Instalación y permisos"), ("info.manual.events", "Crear eventos e inscripciones"), ("info.manual.results", "Resultados e historial")]:
        text = await tr(guild.id, key, fallback, lang=code)
        await find_or_send_manual(info, key, text)
    return {"category": category, "info": info, "admin": admin, "signups": signups, "role": role}


class SetupWizard(OwnedView):
    def __init__(self, interaction, current_language="es", current_zone="America/Santiago", protected_ids=None):
        super().__init__(interaction.user.id, 300)
        self.root = interaction; self.guild = interaction.guild; self.code = lang_code(current_language); self.zone = current_zone; self.region = "south_america"; self.protected_ids = protected_ids or []
        self.add_item(SetupLanguageSelect(self))
        self.add_item(RegionSelectForSetup(self))
        self.add_item(ZoneSelectForSetup(self))
        self.add_item(SetupProtectedSelect(self))
        self.add_item(SetupConfirmButton(self))


class SetupLanguageSelect(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard = wizard
        super().__init__(placeholder="Idioma predeterminado del servidor", min_values=1, max_values=1, options=[discord.SelectOption(label=LANG_NAMES[c], value=c, default=c == wizard.code) for c in ("es","en","ru","pt_br","ro")], row=0)
    async def callback(self, interaction):
        self.wizard.code = self.values[0]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "setup.prompt", "Elige idioma y zona horaria de referencia para este servidor; luego confirma la configuración.", lang=self.wizard.code), view=self.wizard)


class RegionSelectForSetup(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard=wizard
        labels=TZ_REGION_LABELS[wizard.code]
        super().__init__(placeholder="Región horaria", min_values=1, max_values=1, options=[discord.SelectOption(label=labels[i], value=TZ_REGION_KEYS[i], default=TZ_REGION_KEYS[i]==wizard.region) for i in range(len(labels))], row=1)
    async def callback(self, interaction):
        self.wizard.region=self.values[0]
        self.wizard.remove_item(self.wizard.children[2]); self.wizard.add_item(ZoneSelectForSetup(self.wizard))
        await interaction.response.edit_message(view=self.wizard)


class ZoneSelectForSetup(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard=wizard
        zones=TZ_GROUPS[wizard.region]
        now=datetime.now(timezone.utc)
        options=[]
        for city, zone in zones:
            offset=now.astimezone(ZoneInfo(zone)).strftime("UTC%z")
            offset=f"UTC{offset[3:6]}:{offset[6:8]}" if len(offset)>=9 else offset
            options.append(discord.SelectOption(label=f"{city} · {offset}"[:100], value=zone, description=zone[:100], default=zone==wizard.zone))
        super().__init__(placeholder="Ciudad de referencia / zona IANA", min_values=1, max_values=1, options=options, row=2)
    async def callback(self, interaction):
        self.wizard.zone=self.values[0]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "setup.prompt", "Elige idioma y zona horaria de referencia para este servidor; luego confirma la configuración.", zona=self.wizard.zone, lang=self.wizard.code), view=self.wizard)


class SetupConfirmButton(discord.ui.Button):
    def __init__(self, wizard): super().__init__(label="Configurar / actualizar", style=discord.ButtonStyle.success, row=4); self.wizard=wizard
    async def callback(self, interaction):
        if self.wizard.zone not in {z for group in TZ_GROUPS.values() for _,z in group}:
            return await interaction_error(interaction, "timezone.invalid", "Selecciona una zona horaria de la lista.")
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            result=await build_server_resources(interaction.guild, interaction.user, self.wizard.code, self.wizard.zone, self.wizard.protected_ids)
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "admin.configure.done", "Configuración completada. Categoría: {categoria}; canal de administración: {admin}; inscripciones: {inscripciones}.", categoria=result["category"].name, admin=result["admin"].mention, inscripciones=result["signups"].mention, lang=self.wizard.code), view=None)
        except Exception:
            log.exception("No se pudo configurar el servidor %s", interaction.guild_id)
            await interaction.edit_original_response(content=await tr(interaction.guild_id, "setup.failed", "No se completó la configuración. Revisa permisos y jerarquía, corrige el punto indicado y vuelve a ejecutar /setting-app.", lang=self.wizard.code), view=None)


class SetupProtectedSelect(discord.ui.RoleSelect):
    def __init__(self,wizard):
        super().__init__(placeholder="Jerarquía · roles que deben quedar sobre Admin Eventos",min_values=0,max_values=25,row=3)
        self.wizard=wizard
    async def callback(self,interaction):
        self.wizard.protected_ids=[str(r.id) for r in self.values if r != interaction.guild.default_role]
        roles=", ".join(r.name for r in self.values) or "(ninguno)"
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"setup.roles.selected","Roles protegidos seleccionados: {roles}. Confirma cuando termines.",roles=roles,lang=self.wizard.code),view=self.wizard)


@bot.tree.command(name="setting-app", description="Configure or update the Events.xyz channels, role and server language")
@app_commands.guild_only()
async def setting_app(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild and interaction.user.id != interaction.guild.owner_id:
        return await interaction_error(interaction, "admin.manage_server.required", "Necesitas el permiso Gestionar servidor para configurar la app.")
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        saved=await config(interaction.guild_id)
    except ApiError:
        saved={}
    view=SetupWizard(interaction, saved.get("idioma","es"), saved.get("zona_horaria","America/Santiago"), json_list(saved.get("roles_protegidos_ids")))
    await interaction.edit_original_response(content=await tr(interaction.guild_id, "setup.prompt", "Confirma permisos, elige idioma, región, zona horaria y jerarquía antes de configurar."), view=view)


class HierarchyRoleSelect(discord.ui.RoleSelect):
    def __init__(self, owner_id, guild_id):
        super().__init__(placeholder="Roles protegidos sobre Admin Eventos", min_values=0, max_values=25)
        self.owner_id, self.guild_id = owner_id, guild_id
    async def callback(self, interaction):
        selected=[str(r.id) for r in self.values if r != interaction.guild.default_role and r != interaction.guild.me.top_role]
        await interaction.response.edit_message(content=await tr(interaction.guild_id, "roles.hierarchy.preview", "Roles protegidos sobre Admin Eventos: {roles}. Confirma para ordenar.", roles=", ".join(r.name for r in self.values) or "(ninguno)", user_id=interaction.user.id), view=HierarchyConfirmView(interaction.user.id, selected))


class HierarchyConfirmView(OwnedView):
    def __init__(self, owner_id, protected): super().__init__(owner_id, 180); self.protected=protected
    @discord.ui.button(label="Confirmar jerarquía", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, _):
        await interaction.response.defer(ephemeral=True,thinking=True)
        ok,cfg=await check_admin(interaction)
        if not ok:return
        try:
            guild=interaction.guild; role=guild.get_role(int_field(cfg.get("id_rol_admin_eventos"))); me=guild.me
            if not role or not me or role >= me.top_role:
                return await interaction_error(interaction, "roles.hierarchy.manual_fix", "Mueve manualmente el rol de la app por encima de Admin Eventos y vuelve a ejecutar /adjust-role.")
            p=[guild.get_role(int(x)) for x in self.protected if guild.get_role(int(x))]
            target=min([r.position for r in p],default=me.top_role.position)-1
            target=min(target,me.top_role.position-1)
            if target<=guild.default_role.position: raise ApiError("No existe un lugar válido debajo de la jerarquía del bot.")
            if role.position!=target: await role.edit(position=target,reason="Events.xyz /adjust-role")
            await api("upsert_server",server={**cfg,"id_usuario_editor":str(interaction.user.id),"roles_protegidos_ids":json.dumps(self.protected)})
            server_cache.pop(str(guild.id),None)
            await interaction.message.edit(content=await tr(guild.id,"roles.hierarchy.repaired","Jerarquía de roles actualizada."),view=None)
            await interaction.followup.send(await tr(guild.id,"roles.hierarchy.repaired","Jerarquía de roles actualizada.",user_id=interaction.user.id),ephemeral=True)
        except Exception:
            log.exception("Falló ajuste de roles en %s",interaction.guild_id)
            await interaction_error(interaction,"roles.hierarchy.manual_fix","Mueve manualmente el rol de la app por encima de Admin Eventos y vuelve a ejecutar /adjust-role.")


@bot.tree.command(name="adjust-role", description="Review and repair the Events.xyz role hierarchy")
@app_commands.guild_only()
async def adjust_role(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,_=await check_admin(interaction)
    if not ok:return
    view=discord.ui.View(timeout=180); view.add_item(HierarchyRoleSelect(interaction.user.id,interaction.guild_id))
    await interaction.edit_original_response(content=await tr(interaction.guild_id,"roles.hierarchy.select","Selecciona los roles que deben quedar sobre Admin Eventos."),view=view)


async def hierarchy_valid(guild, cfg):
    bot_member=guild.me; admin_role=guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    if not bot_member or not admin_role or admin_role >= bot_member.top_role: return False
    return all(not guild.get_role(int_field(rid)) or guild.get_role(int_field(rid)).position > admin_role.position for rid in json_list(cfg.get("roles_protegidos_ids")))


async def is_admin_member(member: discord.Member, cfg: dict) -> bool:
    role=guild_role=member.guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    return bool(role and role in member.roles)


async def require_admin_channel_command(interaction):
    return await check_admin(interaction, channel=True)


@bot.tree.command(name="add-admin", description="Assign the Events Admin role to a member")
@app_commands.guild_only()
async def add_admin(interaction: discord.Interaction, miembro: discord.Member):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,cfg=await require_admin_channel_command(interaction)
    if not ok:return
    role=interaction.guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    if not role:return await interaction_error(interaction,"admin.role.missing","Ejecuta /setting-app para crear o reparar el rol Admin Eventos.")
    if miembro.id==interaction.guild.owner_id or miembro.top_role.position>=role.position:
        return await interaction_error(interaction,"roles.member.too_high","No se puede asignar Admin Eventos: ese miembro tiene un rol igual o superior.")
    try:
        if role not in miembro.roles: await miembro.add_roles(role,reason=f"Events.xyz asignado por {interaction.user}")
        await interaction.edit_original_response(content=await tr(interaction.guild_id,"admin.add.success","Rol Admin Eventos asignado a {miembro}.",miembro=miembro.mention,user_id=interaction.user.id))
    except discord.Forbidden:
        await interaction_error(interaction,"roles.hierarchy.repair_required","Se necesita ejecutar el comando `/adjust-role` para restablecer la funcionalidad del sistema.")


@bot.tree.command(name="null-admin", description="Remove the Events Admin role from a member")
@app_commands.guild_only()
async def null_admin(interaction: discord.Interaction, miembro: discord.Member):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,cfg=await require_admin_channel_command(interaction)
    if not ok:return
    role=interaction.guild.get_role(int_field(cfg.get("id_rol_admin_eventos")))
    if not role:return await interaction_error(interaction,"admin.role.missing","Ejecuta /setting-app para crear o reparar el rol Admin Eventos.")
    if miembro.id==interaction.guild.owner_id:
        return await interaction_error(interaction,"roles.owner.protected","El propietario del servidor no puede ser gestionado por la app.")
    try:
        if role in miembro.roles: await miembro.remove_roles(role,reason=f"Events.xyz retirado por {interaction.user}")
        await interaction.edit_original_response(content=await tr(interaction.guild_id,"admin.remove.success","Rol Admin Eventos retirado a {miembro}.",miembro=miembro.mention,user_id=interaction.user.id))
    except discord.Forbidden:
        await interaction_error(interaction,"roles.hierarchy.repair_required","Se necesita ejecutar el comando `/adjust-role` para restablecer la funcionalidad del sistema.")


@bot.tree.command(name="servers", description="List servers connected to Events.xyz")
@app_commands.guild_only()
async def servers_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,_=await require_admin_channel_command(interaction)
    if not ok:return
    try:
        rows=await api("list_servers",filters={"exclude_id":str(interaction.guild_id)})
        text="\n".join(f"• {discord.utils.escape_markdown(r.get('nombre_clan') or r.get('nombre_servidor') or 'Servidor')}" for r in rows or [])
        await interaction.edit_original_response(content=text or await tr(interaction.guild_id,"servers.none","No hay otros servidores configurados.",user_id=interaction.user.id),view=None)
    except ApiError:
        await interaction_error(interaction,"error.sheet_unavailable","No se pudo leer la lista de servidores.")


class EventDraft:
    def __init__(self, interaction):
        self.root=interaction; self.guild=interaction.guild; self.guild_id=interaction.guild_id; self.owner_id=interaction.user.id; self.locale=interaction.locale; self.code="es"; self.cfg={}; self.kind="interno"; self.invited=[]; self.invite_rows=[]; self.catalog=[]; self.modes=[]; self.mode=None; self.map=None; self.name=""; self.date=""; self.time="21:35"; self.description=""; self.when=None; self.ambiguous=[]; self.id=str(uuid.uuid4()); self.busy=False
    async def edit(self, content=None, *, embed=None, view=None):
        await self.root.edit_original_response(content=content,embed=embed,view=view)


class WizardView(OwnedView):
    def __init__(self,draft,timeout=300):super().__init__(draft.owner_id,timeout); self.draft=draft


class EventTypeView(WizardView):
    @discord.ui.button(label="Evento interno",style=discord.ButtonStyle.primary)
    async def internal(self,interaction,_):
        self.draft.kind="interno"; await next_to_modes(interaction,self.draft)
    @discord.ui.button(label="Evento entre clanes",style=discord.ButtonStyle.primary)
    async def clans(self,interaction,_):
        self.draft.kind="entre_clanes"
        try:
            await interaction.response.defer()
            rows=await api("list_servers",filters={"exclude_id":str(self.draft.guild_id)})
            self.draft.invite_rows=[r for r in rows or [] if str(r.get("id_servidor"))!=str(self.draft.guild_id)]
            if not self.draft.invite_rows: return await interaction_error(interaction,"servers.none","No hay otros servidores activos para invitar.")
            await self.draft.edit(content=await tr(interaction.guild_id,"events.servers.prompt","Selecciona uno o más servidores para invitar.",user_id=interaction.user.id),embed=None,view=ServerPicker(self.draft,0))
        except ApiError:
            await interaction_error(interaction,"error.sheet_unavailable","No se pudo cargar la lista de servidores.")


class ServerSelect(discord.ui.Select):
    def __init__(self,draft,page):
        self.draft,self.page=draft,page; self.page_size=24; start=page*self.page_size; self.rows=draft.invite_rows[start:start+self.page_size]
        opts=[discord.SelectOption(label=(r.get("nombre_servidor") or "Servidor")[:100],value=str(r["id_servidor"]),description=(r.get("nombre_clan") or "")[:100],default=str(r["id_servidor"]) in draft.invited) for r in self.rows]
        if start+self.page_size<len(draft.invite_rows): opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__",description="Siguientes 24 servidores"))
        super().__init__(placeholder=f"Servidores · {start+1}–{start+len(self.rows)} de {len(draft.invite_rows)}",min_values=0,max_values=max(1,len(opts)),options=opts)
    async def callback(self,interaction):
        page_ids={str(r["id_servidor"]) for r in self.rows}; chosen=set(self.draft.invited)-page_ids
        more="__more__" in self.values
        chosen.update(v for v in self.values if v!="__more__")
        self.draft.invited=sorted(chosen)
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.servers.selected","Servidores seleccionados: {cantidad}.",cantidad=len(chosen),user_id=interaction.user.id),view=ServerPicker(self.draft,self.page+1 if more else self.page))


class ServerPicker(WizardView):
    def __init__(self,draft,page):
        super().__init__(draft); self.page=page; self.add_item(ServerSelect(draft,page))
    @discord.ui.button(label="◀ Anterior",style=discord.ButtonStyle.secondary,row=1)
    async def previous(self,interaction,_):
        await interaction.response.edit_message(view=ServerPicker(self.draft,max(0,self.page-1)))
    @discord.ui.button(label="Siguiente",style=discord.ButtonStyle.success,row=1)
    async def next(self,interaction,_):
        if not self.draft.invited:return await interaction_error(interaction,"events.servers.required","Selecciona al menos un servidor invitado.")
        await next_to_modes(interaction,self.draft)
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.danger,row=1)
    async def cancel(self,interaction,_): await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.discarded","Creación cancelada.",user_id=interaction.user.id),view=None)


async def next_to_modes(interaction,draft):
    try:
        if not interaction.response.is_done(): await interaction.response.defer()
        draft.cfg=await config(draft.guild_id)
        draft.code=await language(draft.guild_id,draft.owner_id,draft.locale)
        draft.catalog=await catalog(draft.guild_id,draft.owner_id,draft.locale)
        modes={}
        for row in draft.catalog:
            key=str(row.get("modalidad_es")); visible=str(row.get("_mode"))
            if key and key not in modes:modes[key]=visible
        draft.modes=list(modes.items())
        if not draft.modes:return await interaction_error(interaction,"events.catalog.empty","No hay mapas activos en Parametros para crear eventos.")
        await draft.edit(content=await tr(interaction.guild_id,"events.mode.prompt","Selecciona una modalidad.",user_id=draft.owner_id),embed=None,view=ModePicker(draft))
    except Exception:
        log.exception("No se pudo cargar Parametros"); await interaction_error(interaction,"events.catalog.error","No pude cargar las opciones de Parametros. Revisa la hoja y vuelve a intentarlo.")


class ModePicker(WizardView):
    def __init__(self,draft):
        super().__init__(draft)
        opts=[discord.SelectOption(label=visible[:100],value=canonical[:100]) for canonical,visible in draft.modes[:25]]
        self.add_item(ModeSelect(draft,opts))
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.danger,row=1)
    async def cancel(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.discarded","Creación cancelada."),view=None)


class ModeSelect(discord.ui.Select):
    def __init__(self,draft,opts):super().__init__(placeholder="Modalidad",min_values=1,max_values=1,options=opts);self.draft=draft
    async def callback(self,interaction):
        self.draft.mode=self.values[0]
        options=[r for r in self.draft.catalog if str(r.get("modalidad_es"))==self.draft.mode]
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.map.prompt","Modalidad seleccionada: **{modalidad}**. Elige un mapa; la opción 25 permite ver los siguientes.",modalidad=next((v for k,v in self.draft.modes if k==self.draft.mode),self.draft.mode),user_id=self.draft.owner_id),view=MapPicker(self.draft,options,0))


class MapPicker(WizardView):
    def __init__(self,draft,rows,page):
        super().__init__(draft); self.rows=rows; self.page=page; start=page*24; chunk=rows[start:start+24]
        opts=[discord.SelectOption(label=f"{r['_map']} ({r['juego']})"[:100],value=str(i),description=str(r['_mode'])[:100]) for i,r in enumerate(chunk)]
        if start+24<len(rows):opts.append(discord.SelectOption(label="➡️ Ver más mapas",value="__more__"))
        self.add_item(MapSelect(draft,rows,page,chunk,opts))
    @discord.ui.button(label="◀ Modalidad",style=discord.ButtonStyle.secondary,row=1)
    async def back(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.mode.prompt","Selecciona una modalidad."),view=ModePicker(self.draft))
    @discord.ui.button(label="Cancelar",style=discord.ButtonStyle.danger,row=1)
    async def cancel(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.discarded","Creación cancelada."),view=None)


class MapSelect(discord.ui.Select):
    def __init__(self,draft,rows,page,chunk,options):
        self.draft,self.rows,self.page,self.chunk=draft,rows,page,chunk
        super().__init__(placeholder=f"Mapas {page*24+1}–{page*24+len(chunk)} de {len(rows)}",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=MapPicker(self.draft,self.rows,self.page+1))
        self.draft.map=self.chunk[int(self.values[0])]
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.map.selected","Mapa: **{mapa} ({juego})**. Continúa con los datos del evento.",mapa=self.draft.map["_map"],juego=self.draft.map["juego"],user_id=self.draft.owner_id),view=MapContinueView(self.draft,self.rows,self.page))


class MapContinueView(WizardView):
    def __init__(self,draft,rows,page):super().__init__(draft);self.rows,self.page=rows,page
    @discord.ui.button(label="Siguiente",style=discord.ButtonStyle.success)
    async def next(self,interaction,_):await open_event_modal(interaction,self.draft)
    @discord.ui.button(label="Atrás",style=discord.ButtonStyle.secondary)
    async def back(self,interaction,_):await interaction.response.edit_message(view=MapPicker(self.draft,self.rows,self.page))


async def open_event_modal(interaction,draft,edit=False):
    if interaction.response.is_done():
        return await interaction_error(interaction,"event.create.error","No se pudo abrir el formulario. Vuelve a pulsar Siguiente.")
    await interaction.response.send_modal(EventDataModal(draft,edit))


class EventDataModal(discord.ui.Modal):
    def __init__(self,draft,edit=False):
        super().__init__(title="Datos del evento" if not edit else "Editar datos del evento",timeout=300)
        self.draft=draft
        self.name=discord.ui.TextInput(label="Nombre del evento",max_length=100,default=draft.name or None,required=True)
        self.date=discord.ui.TextInput(label="Fecha (DD/MM/AAAA)",max_length=10,default=draft.date or None,placeholder="31/12/2026",required=True)
        self.time=discord.ui.TextInput(label="Hora 24 h (HH:MM)",max_length=5,default=draft.time or "21:35",placeholder="21:35",required=True)
        self.description=discord.ui.TextInput(label="Descripción punto por punto",style=discord.TextStyle.paragraph,max_length=1500,default=draft.description or None,required=True)
        for item in (self.name,self.date,self.time,self.description):self.add_item(item)
    async def on_submit(self,interaction):
        self.draft.name=self.name.value.strip();self.draft.date=self.date.value.strip();self.draft.time=self.time.value.strip();self.draft.description=self.description.value.strip()
        try:
            cfg=await config(self.draft.guild_id)
            dt,candidates=parse_event_datetime(self.draft.date,self.draft.time,cfg.get("zona_horaria") or "UTC")
            if candidates:
                self.draft.ambiguous=candidates
                await interaction.response.defer(ephemeral=True)
                return await self.draft.edit(content=await tr(self.draft.guild_id,"event.time.ambiguous","Esta hora ocurre dos veces por el cambio horario. Selecciona cuál usar."),embed=None,view=DSTResolveView(self.draft))
            self.draft.when=dt
            await interaction.response.defer(ephemeral=True)
            await show_preview(self.draft)
        except ValueError as exc:
            await interaction.response.send_message(str(exc),ephemeral=True)
        except Exception:
            log.exception("No se pudo validar datos de evento"); await interaction.response.send_message(await tr(self.draft.guild_id,"event.create.error","No se pudo validar el evento. Revisa los datos e inténtalo otra vez.",user_id=interaction.user.id),ephemeral=True)


class DSTResolveView(WizardView):
    @discord.ui.button(label="Usar primera hora",style=discord.ButtonStyle.primary)
    async def first(self,interaction,_):self.draft.when=self.draft.ambiguous[0];await interaction.response.defer(ephemeral=True);await show_preview(self.draft)
    @discord.ui.button(label="Usar segunda hora",style=discord.ButtonStyle.primary)
    async def second(self,interaction,_):self.draft.when=self.draft.ambiguous[1];await interaction.response.defer(ephemeral=True);await show_preview(self.draft)


def draft_embed(draft):
    embed=discord.Embed(title=draft.name[:256],color=0xC63D4D)
    embed.add_field(name="Tipo",value="Evento Interno" if draft.kind=="interno" else "Evento Entre Clanes",inline=True)
    if draft.invited:
        names=[r.get("nombre_clan") or r.get("nombre_servidor") for r in draft.invite_rows if str(r.get("id_servidor")) in draft.invited]
        embed.add_field(name="Servidores invitados",value=", ".join(names)[:1024],inline=False)
    embed.add_field(name="Juego",value=draft.map.get("juego","—"),inline=True)
    embed.add_field(name="Modalidad",value=draft.map.get("_mode",draft.mode),inline=True)
    embed.add_field(name="Mapa",value=draft.map.get("_map",draft.map.get("mapa_general","—")),inline=True)
    if draft.when:
        ts=int(draft.when.timestamp());embed.add_field(name="Fecha y hora",value=f"<t:{ts}:F> · <t:{ts}:R>",inline=False)
    embed.add_field(name="Descripción",value=draft.description[:1024],inline=False)
    return embed


async def show_preview(draft):
    await draft.edit(content=await tr(draft.guild_id,"event.create.review","Revisa los datos del evento antes de publicarlo. Elige **Seguir editando** o **Confirmar**.",user_id=draft.owner_id),embed=draft_embed(draft),view=EventPreviewView(draft))


class EventPreviewView(WizardView):
    @discord.ui.button(label="Seguir editando",style=discord.ButtonStyle.secondary)
    async def edit(self,interaction,_):
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"event.create.edit_menu","Elige qué parte quieres corregir.",user_id=interaction.user.id),embed=None,view=EventEditView(self.draft))
    @discord.ui.button(label="Confirmar",style=discord.ButtonStyle.success)
    async def confirm(self,interaction,_):
        if self.draft.busy:return await interaction.response.send_message(await tr(interaction.guild_id,"event.create.processing","El evento ya se está guardando.",user_id=interaction.user.id),ephemeral=True)
        self.draft.busy=True
        try:
            await interaction.response.defer(ephemeral=True,thinking=True)
            cfg=await config(self.draft.guild_id)
            event={"id_evento":self.draft.id,"tipo_evento":self.draft.kind,"estado":"publicado","id_servidor_creador":str(self.draft.guild_id),"nombre_servidor_creador":self.draft.guild.name,"id_usuario_creador":str(self.draft.owner_id),"nombre_evento":self.draft.name,"juego":self.draft.map["juego"],"modalidad":self.draft.map["modalidad_es"],"mapa":self.draft.map["_canonical_map"],"fecha_hora_inicio":self.draft.when.astimezone(timezone.utc).isoformat(),"fecha_hora_cierre_inscripciones":self.draft.when.astimezone(timezone.utc).isoformat(),"zona_horaria_creador":cfg["zona_horaria"],"descripcion":self.draft.description,"servidores_invitados_ids":self.draft.invited,"servidores_confirmados_ids":[str(self.draft.guild_id)]}
            await api("create_event",event=event)
            await api("upsert_clan_participation",participation={"id_evento":self.draft.id,"id_servidor":str(self.draft.guild_id),"nombre_servidor":self.draft.guild.name,"estado_participacion":"publicado","id_canal_admin":str(cfg["id_canal_admin_eventos"]),"id_canal_inscripciones":str(cfg["id_canal_inscripciones"])})
            await publish_to_server(event,self.draft.guild,cfg)
            if self.draft.kind=="entre_clanes":
                for server_id in self.draft.invited:
                    row=next(r for r in self.draft.invite_rows if str(r.get("id_servidor"))==server_id)
                    invite_cfg=await config(server_id); guild=bot.get_guild(int(server_id))
                    if not guild or invite_cfg.get("estado_configuracion") not in ("completado","activo"):continue
                    channel=guild.get_channel(int_field(invite_cfg.get("id_canal_admin_eventos")))
                    if not channel:continue
                    parts=await api("list_clan_participations",id_evento=self.draft.id)
                    oldpart=next((p for p in parts or [] if str(p.get("id_servidor"))==server_id),None)
                    if oldpart and oldpart.get("id_mensaje_invitacion"):continue
                    await api("upsert_clan_participation",participation={"id_evento":self.draft.id,"id_servidor":server_id,"nombre_servidor":row.get("nombre_servidor"),"estado_participacion":"pendiente","id_canal_admin":str(channel.id),"fecha_hora_invitacion":datetime.now(timezone.utc).isoformat()})
                    emb=await event_embed(event,int(server_id)); emb.title=await tr(server_id,"invite.title","Invitación a evento entre clanes: {nombre_evento}",nombre_evento=event["nombre_evento"],lang=invite_cfg.get("idioma"));
                    message=await channel.send(embed=emb,view=InviteView(invite_cfg.get("idioma","es")))
                    await api("update_clan_participation",id_evento=self.draft.id,id_servidor=server_id,patch={"id_mensaje_invitacion":str(message.id),"id_canal_admin":str(channel.id)})
            await self.draft.edit(content=await tr(interaction.guild_id,"event.create.confirm","Evento creado.",user_id=interaction.user.id),embed=None,view=None)
        except Exception:
            self.draft.busy=False;log.exception("No se pudo publicar evento %s",self.draft.id)
            await interaction_error(interaction,"event.create.error","No pude guardar o publicar el evento. Puedes reintentar Confirmar; se conservará el mismo borrador.")


class EventEditView(WizardView):
    @discord.ui.button(label="Editar datos escritos",style=discord.ButtonStyle.primary)
    async def edit_data(self,interaction,_):await interaction.response.send_modal(EventDataModal(self.draft,True))
    @discord.ui.button(label="Cambiar modalidad o mapa",style=discord.ButtonStyle.secondary)
    async def edit_map(self,interaction,_):await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.mode.prompt","Selecciona una modalidad."),embed=None,view=ModePicker(self.draft))
    @discord.ui.button(label="Cambiar servidores",style=discord.ButtonStyle.secondary)
    async def edit_servers(self,interaction,_):
        if self.draft.kind!="entre_clanes":return await interaction.response.send_message(await tr(interaction.guild_id,"events.servers.internal","Los eventos internos no tienen servidores invitados."),ephemeral=True)
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"events.servers.prompt","Selecciona los servidores invitados."),embed=None,view=ServerPicker(self.draft,0))
    @discord.ui.button(label="Volver a la vista previa",style=discord.ButtonStyle.success)
    async def back_preview(self,interaction,_):await interaction.response.edit_message(embed=draft_embed(self.draft),view=EventPreviewView(self.draft))


@bot.tree.command(name="events",description="Create an internal or inter-clan event")
@app_commands.guild_only()
async def events_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True,thinking=True)
    ok,cfg=await check_admin(interaction)
    if not ok:return
    if not cfg.get("permisos_confirmados") or cfg.get("estado_configuracion") not in ("completado","activo"):
        return await interaction_error(interaction,"setup.required","Primero ejecuta /setting-app y completa la configuración.")
    draft=EventDraft(interaction);draft.cfg=cfg;draft.code=await language(interaction.guild_id,interaction.user.id,interaction.locale)
    await interaction.edit_original_response(content=await tr(interaction.guild_id,"events.type.prompt","¿Qué tipo de evento deseas crear?",user_id=interaction.user.id),view=EventTypeView(draft))


class CompletionView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(CompletionButton(True)); self.add_item(CompletionButton(False))


class CompletionButton(discord.ui.Button):
    def __init__(self, completed):
        self.completed=completed
        super().__init__(label="Sí" if completed else "No",style=discord.ButtonStyle.success if completed else discord.ButtonStyle.secondary,custom_id="events:complete:yes" if completed else "events:complete:no")
    async def callback(self,interaction):
        eid=event_id_from(interaction.message);await interaction.response.defer(ephemeral=True,thinking=True);ok,cfg=await check_admin(interaction)
        if not ok:return
        try:
            event=await api("get_event",id_evento=eid)
            if not event or str(event.get("id_servidor_creador"))!=str(interaction.guild_id) or event.get("estado")!="esperando_confirmacion_culminacion":
                return await interaction_error(interaction,"event.not_available","La pregunta ya no está activa para este evento.")
            if self.completed:
                await api("update_event",id_evento=eid,patch={"estado":"resultados_en_captura","fecha_hora_actualizacion":datetime.now(timezone.utc).isoformat()})
                await interaction.message.edit(view=None)
                text=await tr(interaction.guild_id,"results.capture.instructions","Evento marcado como culminado. Envía una imagen de evidencia en este canal para iniciar el registro de resultados.",user_id=interaction.user.id)
            else:
                await api("update_event",id_evento=eid,patch={"fecha_hora_actualizacion":datetime.now(timezone.utc).isoformat()})
                await interaction.message.edit(view=None)
                text=await tr(interaction.guild_id,"event.complete.no","El evento sigue abierto. Se volverá a consultar en una hora.",user_id=interaction.user.id)
            await interaction.followup.send(text,ephemeral=True)
        except Exception:
            log.exception("No se pudo cambiar el estado de culminación del evento %s",eid)
            await interaction_error(interaction,"error.save_failed","No se pudo guardar la respuesta. No se modificó el evento.")


class FinalReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(FinalReviewButton(True)); self.add_item(FinalReviewButton(False))


class FinalReviewButton(discord.ui.Button):
    def __init__(self, edit):
        self.edit=edit
        super().__init__(label="Editar registros" if edit else "Cerrar evento",style=discord.ButtonStyle.secondary if edit else discord.ButtonStyle.success,custom_id="events:final:edit" if edit else "events:final:close")
    async def callback(self,interaction):
        eid=event_id_from(interaction.message);await interaction.response.defer(ephemeral=True,thinking=True);ok,cfg=await check_admin(interaction)
        if not ok:return
        try:
            event=await api("get_event",id_evento=eid)
            if not event or event.get("estado")!="resultados_listos":return await interaction_error(interaction,"event.not_available","Este evento no está listo para revisión.")
            if self.edit:
                rows=await api("list_participants",id_evento=eid)
                options=editable_result_rows(rows or [])
                if not options:return await interaction_error(interaction,"results.empty","No hay resultados que editar.")
                await interaction.message.edit(content=await tr(interaction.guild_id,"results.edit.select","Selecciona el registro que quieres editar.",user_id=interaction.user.id),embed=None,view=ResultEditView(eid,options,interaction.user.id))
            else:
                result=await api("finalize_event",id_evento=eid,id_usuario_registro=str(interaction.user.id))
                final_event=result.get("event") or event
                await publish_closed_results(final_event)
                await interaction.message.edit(view=None)
                await interaction.followup.send(await tr(interaction.guild_id,"event.closed","Evento cerrado y resultados publicados.",user_id=interaction.user.id),ephemeral=True)
        except Exception:
            log.exception("No se pudo cerrar/revisar resultados del evento %s",eid)
            await interaction_error(interaction,"results.close.error","No se pudo cerrar el evento. Revisa si falta algún participante y vuelve a intentarlo.")


def editable_result_rows(rows):
    out=[]
    for r in rows:
        if r.get("estatus") in ("Conforme","Descalificado","No asistió"):
            out.append(r)
    return sorted(out,key=lambda r:(str(r.get("nombre_usuario_juego","" )).casefold(),int_field(r.get("numero_carrera"))))


class ResultEditView(OwnedView):
    def __init__(self,event_id,rows,owner_id,page=0):
        super().__init__(owner_id);self.event_id,self.rows,self.page=event_id,rows,page
        start=page*24;chunk=rows[start:start+24];opts=[]
        for i,r in enumerate(chunk):
            label=f"{r.get('nombre_usuario_juego','Participante')} · Carrera {r.get('numero_carrera','1')}"
            opts.append(discord.SelectOption(label=label[:100],value=str(start+i),description=str(r.get("nombre_servidor") or "")[:100]))
        if start+24<len(rows):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        self.add_item(ResultEditSelect(self,chunk,opts,start))


class ResultEditSelect(discord.ui.Select):
    def __init__(self,view,chunk,options,start):self.flow_view,self.chunk,self.start=view,chunk,start;super().__init__(placeholder="Participante · carrera",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=ResultEditView(self.flow_view.event_id,self.flow_view.rows,self.flow_view.owner_id,self.flow_view.page+1))
        row=self.flow_view.rows[int(self.values[0])]
        try:
            await interaction.response.defer()
            event=await api("get_event",id_evento=self.flow_view.event_id)
            await interaction.message.edit(content=await tr(interaction.guild_id,"results.edit.current","Registro actual: {nombre} · {estatus}. Selecciona el nuevo estado.",nombre=row.get("nombre_usuario_juego"),estatus=row.get("estatus"),user_id=interaction.user.id),embed=None,view=ResultStatusView(event,row.get("url_imagen_respaldo",""),row,interaction.user.id))
        except Exception:
            log.exception("No se pudo cargar evento para editar el resultado")
            await interaction_error(interaction,"results.edit.error","No se pudo abrir la edición del resultado.")


def score_metric(row, drift):
    if row.get("estatus")!="Conforme":return None
    if drift:
        try:return float(row.get("puntaje_drift"))
        except (TypeError,ValueError):return None
    return int_field(row.get("minutos"))*6000+int_field(row.get("segundos"))*100+int_field(row.get("centesimas"))


def best_per_participant(rows, drift):
    by={}
    for row in rows:
        uid=str(row.get("id_usuario_discord") or "")
        if not uid:continue
        by.setdefault(uid,[]).append(row)
    result=[]
    for uid,attempts in by.items():
        valid=[r for r in attempts if r.get("estatus")=="Conforme" and score_metric(r,drift) is not None]
        if valid:
            valid.sort(key=lambda r:score_metric(r,drift),reverse=drift)
            chosen=valid[0]
        else:
            finals=[r for r in attempts if r.get("estatus") in ("Descalificado","No asistió")]
            chosen=finals[0] if finals else attempts[0]
        result.append(chosen)
    result.sort(key=lambda r:(r.get("estatus")!="Conforme",-score_metric(r,drift) if drift and score_metric(r,drift) is not None else score_metric(r,drift) if score_metric(r,drift) is not None else 0,str(r.get("nombre_usuario_juego","" )).casefold()))
    return result


def display_score(row, drift):
    if row.get("estatus")!="Conforme":return str(row.get("estatus") or "Inscrito")
    return f"{float(row.get('puntaje_drift')):g} pts" if drift else f"{int_field(row.get('minutos')):02}:{int_field(row.get('segundos')):02}.{int_field(row.get('centesimas')):02}"


async def maybe_results_ready(event):
    rows=await api("list_participants",id_evento=event["id_evento"])
    users={str(r.get("id_usuario_discord")) for r in rows or [] if r.get("id_usuario_discord")}
    if not users:return False
    complete=all(any(str(r.get("id_usuario_discord"))==uid and r.get("estatus") in ("Conforme","Descalificado","No asistió") for r in rows or []) for uid in users)
    if not complete:return False
    current=await api("get_event",id_evento=event["id_evento"])
    if current.get("estado")=="resultados_en_captura":
        await api("update_event",id_evento=event["id_evento"],patch={"estado":"resultados_listos"})
        event={**current,"estado":"resultados_listos"}
    await ensure_final_review(event)
    return True


async def ensure_final_review(event):
    gid=int_field(event.get("id_servidor_creador"));cfg=await config(gid);channel=bot.get_channel(int_field(cfg.get("id_canal_admin_eventos")))
    if not channel:return
    footer=f"event_id:{event['id_evento']} kind:final-review"
    async for msg in channel.history(limit=100):
        if msg.author.id==bot.user.id and msg.embeds and (msg.embeds[0].footer.text or "")==footer:return
    rows=await api("list_participants",id_evento=event["id_evento"]);drift="drift" in str(event.get("modalidad"," ")).casefold()
    standings=best_per_participant(rows or [],drift)
    lines=[f"**{i}. {discord.utils.escape_markdown(str(r.get('nombre_usuario_juego') or '—'))}** · {discord.utils.escape_markdown(str(r.get('nombre_servidor') or ''))} · {display_score(r,drift)}" for i,r in enumerate(standings,1)]
    embed=discord.Embed(title=await tr(gid,"results.review.title","Resultados completos: {nombre_evento}",nombre_evento=event.get("nombre_evento"),lang=cfg.get("idioma")),description="\n".join(lines)[:4000],color=0xC63D4D);embed.set_footer(text=footer)
    await channel.send(embed=embed,view=FinalReviewView())


class ResultFlowView(OwnedView):
    def __init__(self,owner_id,guild_id,image_url,events,page=0):
        super().__init__(owner_id,600);self.owner_id,self.guild_id,self.image_url,self.events,self.page=owner_id,guild_id,image_url,events,page
        self.add_item(ResultEventSelect(self,events))


class ResultEventSelect(discord.ui.Select):
    def __init__(self,flow,events):
        self.flow=flow;start=flow.page*24;self.events=events[start:start+24];opts=[discord.SelectOption(label=str(e.get("nombre_evento") or "Evento")[:100],value=str(start+i),description=f"{e.get('modalidad')} · {e.get('mapa')}"[:100]) for i,e in enumerate(self.events)]
        if start+24<len(events):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        super().__init__(placeholder="Selecciona el evento",min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=ResultFlowView(self.flow.owner_id,self.flow.guild_id,self.flow.image_url,self.flow.events,self.flow.page+1))
        event=self.flow.events[int(self.values[0])]
        try:
            await interaction.response.defer()
            view=await make_result_participant_view(interaction.user.id,interaction.guild_id,self.flow.image_url,event)
            await interaction.message.edit(content=await tr(interaction.guild_id,"results.participant.prompt","Selecciona al participante de la evidencia.",user_id=interaction.user.id),view=view)
        except Exception:
            log.exception("No se pudieron cargar participantes del evento")
            await interaction_error(interaction,"results.empty","No se pudieron cargar los participantes inscritos.")


async def make_result_participant_view(owner_id,guild_id,image_url,event):
    rows=await api("list_participants",id_evento=event["id_evento"])
    unique={}
    for r in rows or []:
        uid=str(r.get("id_usuario_discord") or "")
        if uid and uid not in unique:unique[uid]=r
    return ResultParticipantView(owner_id,guild_id,image_url,event,list(unique.values()))


class ResultParticipantView(OwnedView):
    def __init__(self,owner_id,guild_id,image_url,event,rows,page=0):
        super().__init__(owner_id,600);self.owner_id,self.guild_id,self.image_url,self.event,self.rows,self.page=owner_id,guild_id,image_url,event,rows,page
        start=page*24;chunk=rows[start:start+24]
        opts=[discord.SelectOption(label=str(r.get("nombre_usuario_juego") or "Participante")[:100],value=str(start+i),description=str(r.get("nombre_servidor") or "")[:100]) for i,r in enumerate(chunk)]
        if start+24<len(rows):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        if opts:self.add_item(ResultParticipantSelectSimple(self,opts))


class ResultParticipantSelectSimple(discord.ui.Select):
    def __init__(self,flow,opts):self.flow=flow;super().__init__(placeholder="Nombre en el juego · servidor",min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=ResultParticipantView(self.flow.owner_id,self.flow.guild_id,self.flow.image_url,self.flow.event,self.flow.rows,self.flow.page+1))
        row=self.flow.rows[int(self.values[0])]
        await interaction.response.edit_message(content=await tr(interaction.guild_id,"results.status.prompt","Participante: **{nombre}**. Selecciona el resultado.",nombre=row.get("nombre_usuario_juego"),user_id=interaction.user.id),view=ResultStatusView(self.flow.event,self.flow.image_url,row,interaction.user.id))


class ResultStatusView(OwnedView):
    def __init__(self,event,image_url,row,owner_id):
        super().__init__(owner_id,600);self.event,self.event_id,self.image_url,self.row=event,event["id_evento"],image_url,row
        for status,label in [("Conforme","Conforme"),("Descalificado","Descalificado"),("No asistió","No asistió")]:self.add_item(ResultStatusButton(self,status,label))


class ResultStatusButton(discord.ui.Button):
    def __init__(self,view,status,label):self.flow_view,self.status=view,status;super().__init__(label=label,style=discord.ButtonStyle.primary if status=="Conforme" else discord.ButtonStyle.secondary)
    async def callback(self,interaction):
        event=self.flow_view.event
        if self.status=="Conforme":
            await interaction.response.send_modal(ResultModal(self.flow_view,event,self.flow_view.row,self.flow_view.image_url))
        else:
            try:
                await interaction.response.defer(ephemeral=True,thinking=True)
                race=str(self.flow_view.row.get("numero_carrera") or "1");race="1" if race=="0" else race;payload={**self.flow_view.row,"id_evento":self.flow_view.event_id,"numero_carrera":race,"estatus":self.status,"url_imagen_respaldo":self.flow_view.image_url,"id_usuario_registro":str(interaction.user.id)}
                await api("save_result",result=payload)
                await interaction.message.edit(content=await tr(interaction.guild_id,"results.saved","Estado guardado: **{estado}**.",estado=self.status,user_id=interaction.user.id),view=None)
                await interaction.followup.send(await tr(interaction.guild_id,"results.saved","Estado guardado: **{estado}**.",estado=self.status,user_id=interaction.user.id),ephemeral=True)
                await maybe_results_ready(event)
            except Exception:
                log.exception("No se pudo guardar estado de resultado")
                await interaction_error(interaction,"results.save.error","No se pudo guardar el resultado.")


class ResultModal(discord.ui.Modal):
    def __init__(self,flow,event,row,image_url):
        drift="drift" in str(event.get("modalidad"," ")).casefold()
        super().__init__(title="Registrar resultado",timeout=300)
        self.flow,self.event,self.row,self.image_url,self.drift=flow,event,row,image_url,drift
        current_race=str(row.get("numero_carrera") or "1");current_race="1" if current_race=="0" else current_race
        self.race=discord.ui.TextInput(label="Número de carrera",max_length=3,default=current_race,required=True)
        self.add_item(self.race)
        if drift:
            self.score=discord.ui.TextInput(label="Puntaje de Drift",max_length=16,default=str(row.get("puntaje_drift") or ""),required=True);self.add_item(self.score)
        else:
            self.minutes=discord.ui.TextInput(label="Minutos",max_length=6,default=str(row.get("minutos") or "0"),required=True)
            self.seconds=discord.ui.TextInput(label="Segundos (0–59)",max_length=2,default=str(row.get("segundos") or "00"),required=True)
            self.hundredths=discord.ui.TextInput(label="Centésimas (0–99)",max_length=2,default=str(row.get("centesimas") or "00"),required=True)
            for item in (self.minutes,self.seconds,self.hundredths):self.add_item(item)
    async def on_submit(self,interaction):
        try:
            if not self.race.value.isdigit() or int(self.race.value)<1:raise ValueError("El número de carrera debe ser positivo.")
            payload={**self.row,"id_evento":self.flow.event_id,"numero_carrera":int(self.race.value),"estatus":"Conforme","url_imagen_respaldo":self.image_url,"id_usuario_registro":str(interaction.user.id)}
            if self.drift:
                score=float(self.score.value.replace(",","."))
                if score<0:raise ValueError("El puntaje no puede ser negativo.")
                payload["puntaje_drift"]=score
            else:
                vals=[int(self.minutes.value),int(self.seconds.value),int(self.hundredths.value)]
                if vals[0]<0 or not 0<=vals[1]<=59 or not 0<=vals[2]<=99:raise ValueError("Revisa minutos, segundos y centésimas.")
                payload.update(dict(zip(("minutos","segundos","centesimas"),vals)))
            await interaction.response.defer(ephemeral=True,thinking=True)
            await api("save_result",result=payload)
            await interaction.followup.send(await tr(interaction.guild_id,"results.saved","Resultado guardado para **{nombre}**.",nombre=self.row.get("nombre_usuario_juego"),user_id=interaction.user.id),ephemeral=True)
            await maybe_results_ready(self.event)
        except ValueError as exc:
            if interaction.response.is_done():await interaction.followup.send(str(exc),ephemeral=True)
            else:await interaction.response.send_message(str(exc),ephemeral=True)
        except Exception:
            log.exception("No se pudo guardar resultado");await interaction_error(interaction,"results.save.error","No se pudo guardar el resultado. Comprueba el formato y vuelve a intentarlo.")


@bot.event
async def on_message(message: discord.Message):
    await bot.process_commands(message)
    if message.author.bot or not message.guild or not message.attachments:return
    images=[a for a in message.attachments if (a.content_type or "").startswith("image/") or a.filename.lower().endswith((".png",".jpg",".jpeg",".webp"))]
    if not images:return
    try:
        cfg=await config(message.guild.id)
        if str(message.channel.id)!=str(cfg.get("id_canal_admin_eventos")):return
        if not isinstance(message.author,discord.Member) or not await is_admin_member(message.author,cfg):return
        events=await api("list_active_events")
        active=[e for e in events or [] if str(e.get("id_servidor_creador"))==str(message.guild.id) and e.get("estado")=="resultados_en_captura"]
        if not active:return
        first=images[0]
        prompt=await tr(message.guild.id,"results.image.received","Selecciona el evento para esta evidencia.",user_id=message.author.id)
        sent=await message.channel.send(content=prompt,view=ResultFlowView(message.author.id,message.guild.id,first.url,active))
        # Fill the server-authored result selector without creating additional prompt messages.
        if len(active)==1:
            view=await make_result_participant_view(message.author.id,message.guild.id,first.url,active[0])
            await sent.edit(content=await tr(message.guild.id,"results.participant.prompt","Selecciona al participante de esta evidencia."),view=view)
    except Exception:
        log.exception("No se pudo iniciar captura de resultado desde adjunto")


async def publish_closed_results(event):
    rows=await api("list_participants",id_evento=event["id_evento"])
    drift="drift" in str(event.get("modalidad"," ")).casefold();ordered=best_per_participant(rows or [],drift)
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    for part in parts or []:
        if part.get("estado_participacion") not in ("publicado","aceptado","cerrado"):continue
        gid=int_field(part.get("id_servidor"));guild=bot.get_guild(gid)
        if not guild:continue
        cfg=await config(gid);channel=guild.get_channel(int_field(cfg.get("id_canal_inscripciones")))
        if not channel:continue
        if await find_message(channel,part.get("id_mensaje_resultados")):continue
        lines=[]
        for i,r in enumerate(ordered,1):
            lines.append(f"**#{i} {discord.utils.escape_markdown(str(r.get('nombre_usuario_juego') or '—'))}** · {discord.utils.escape_markdown(str(r.get('nombre_servidor') or ''))} · {display_score(r,drift)}")
        embed=discord.Embed(title=await tr(gid,"results.published.title","Resultados: {nombre_evento}",nombre_evento=event.get("nombre_evento"),lang=cfg.get("idioma")),description="\n".join(lines)[:4000],color=0xC63D4D);embed.set_footer(text=f"event_id:{event['id_evento']} kind:results")
        msg=await channel.send(embed=embed)
        await api("update_clan_participation",id_evento=event["id_evento"],id_servidor=str(gid),patch={"id_mensaje_resultados":str(msg.id)})


class HistoryView(OwnedView):
    def __init__(self,owner_id,guild_id,root):
        super().__init__(owner_id,300);self.guild_id,self.root=guild_id,root
        options=[discord.SelectOption(label="General",value="general"),discord.SelectOption(label="Por fechas",value="dates"),discord.SelectOption(label="Por modalidad",value="mode"),discord.SelectOption(label="Por clan/servidor",value="server")]
        self.add_item(HistoryFilterSelect(self,options))


class HistoryFilterSelect(discord.ui.Select):
    def __init__(self,view,options):self.parent=view;super().__init__(placeholder="¿Qué historial quieres consultar?",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        choice=self.values[0]
        if choice=="dates":return await interaction.response.send_modal(HistoryDateModal(self.parent))
        if choice=="mode":
            await interaction.response.defer()
            rows=await catalog(interaction.guild_id,interaction.user.id,interaction.locale);modes=sorted(set(str(r.get("modalidad_es")) for r in rows))
            return await interaction.message.edit(content=await tr(interaction.guild_id,"history.mode.prompt","Selecciona una modalidad."),view=HistoryModeView(self.parent,modes))
        if choice=="server":
            await interaction.response.defer()
            try:servers=await api("list_servers")
            except ApiError:servers=[]
            return await interaction.message.edit(content=await tr(interaction.guild_id,"history.server.prompt","Selecciona un servidor."),view=HistoryServerView(self.parent,servers or [],0))
        await interaction.response.defer()
        await show_history(self.parent.root,interaction.guild_id,{})


class HistoryDateModal(discord.ui.Modal):
    def __init__(self,history_view):
        super().__init__(title="Filtrar historial por fechas");self.parent=history_view
        self.start=discord.ui.TextInput(label="Desde (DD/MM/AAAA)",max_length=10,required=True)
        self.end=discord.ui.TextInput(label="Hasta (DD/MM/AAAA)",max_length=10,required=True)
        self.add_item(self.start);self.add_item(self.end)
    async def on_submit(self,interaction):
        try:
            a=datetime.strptime(self.start.value,"%d/%m/%Y").replace(tzinfo=timezone.utc);b=datetime.strptime(self.end.value,"%d/%m/%Y").replace(tzinfo=timezone.utc)+timedelta(days=1)
            if b<a:raise ValueError()
            await interaction.response.defer()
            await show_history(self.parent.root,interaction.guild_id,{"fecha_desde":a.isoformat(),"fecha_hasta":b.isoformat()})
        except ValueError:await interaction.response.send_message(await tr(interaction.guild_id,"history.date.invalid","Usa DD/MM/AAAA y asegúrate de que la fecha inicial no sea posterior a la final."),ephemeral=True)


class HistoryModeView(OwnedView):
    def __init__(self,parent,modes):
        super().__init__(parent.owner_id,300);self.parent=parent
        self.add_item(HistoryModeSelect(parent,modes[:25]))


class HistoryModeSelect(discord.ui.Select):
    def __init__(self,parent,modes):self.parent=parent;super().__init__(placeholder="Modalidad",min_values=1,max_values=1,options=[discord.SelectOption(label=m[:100],value=m[:100]) for m in modes])
    async def callback(self,interaction):
        await interaction.response.defer()
        await show_history(self.parent.root,interaction.guild_id,{"modalidad":self.values[0]})


class HistoryServerView(OwnedView):
    def __init__(self,parent,servers,page):
        super().__init__(parent.owner_id,300);self.parent,self.servers,self.page=parent,servers,page;start=page*24;chunk=servers[start:start+24];opts=[discord.SelectOption(label=str(r.get("nombre_clan") or r.get("nombre_servidor") or "Servidor")[:100],value=str(r.get("id_servidor"))) for r in chunk]
        if start+24<len(servers):opts.append(discord.SelectOption(label="➡️ Ver más",value="__more__"))
        if opts:self.add_item(HistoryServerSelect(parent,servers,page,opts))


class HistoryServerSelect(discord.ui.Select):
    def __init__(self,parent,servers,page,options):self.parent,self.servers,self.page=parent,servers,page;super().__init__(placeholder="Servidor",min_values=1,max_values=1,options=options)
    async def callback(self,interaction):
        if self.values[0]=="__more__":return await interaction.response.edit_message(view=HistoryServerView(self.parent,self.servers,self.page+1))
        await interaction.response.defer()
        await show_history(self.parent.root,interaction.guild_id,{"id_servidor_participante":self.values[0]})


async def show_history(root_interaction,guild_id,filters):
    try:
        events=await api("history",filters=filters)
        events=sorted(events or [],key=lambda e:str(e.get("fecha_hora_inicio") or ""),reverse=True)[:10]
        if not events:
            return await root_interaction.edit_original_response(content=await tr(guild_id,"history.empty","No hay eventos para ese filtro."),view=None)
        embeds=[]
        for event in events:
            embed=await event_embed(event,guild_id)
            drift="drift" in str(event.get("modalidad"," ")).casefold();rows=event.get("participantes") or [];ranking=best_per_participant(rows,drift)
            lines=[f"#{i} {r.get('nombre_usuario_juego')} · {display_score(r,drift)} · {r.get('nombre_servidor')}" for i,r in enumerate(ranking[:3],1)]
            if lines:embed.add_field(name=await tr(guild_id,"history.podium","Ranking"),value="\n".join(lines)[:1024],inline=False)
            embeds.append(embed)
        await root_interaction.edit_original_response(content=None,embeds=embeds,view=None)
    except Exception:
        log.exception("Error consultando historial");await root_interaction.edit_original_response(content=await tr(guild_id,"history.error","No se pudo consultar el historial. Inténtalo de nuevo."),view=None)


@bot.tree.command(name="historial-events",description="Browse public event history by dates, mode or server")
async def history_command(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    root=interaction
    await interaction.edit_original_response(content=await tr(interaction.guild_id,"history.filter.prompt","Elige un filtro para consultar eventos y resultados."),view=HistoryView(interaction.user.id,interaction.guild_id,root))


async def send_completion_prompt(event, *, reminder=False):
    gid=int_field(event.get("id_servidor_creador"));cfg=await config(gid);channel=bot.get_channel(int_field(cfg.get("id_canal_admin_eventos")))
    if not channel:return
    footer=f"event_id:{event['id_evento']} kind:completion"
    async for msg in channel.history(limit=100):
        if msg.author.id==bot.user.id and msg.embeds and (msg.embeds[0].footer.text or "")==footer and msg.components:
            return
    title=await tr(gid,"event.complete.question","¿Culminó este evento?",lang=cfg.get("idioma"))
    desc=await tr(gid,"event.complete.reminder" if reminder else "event.complete.instructions","Cuando hayan terminado las carreras, indica si el evento culminó.",lang=cfg.get("idioma"))
    embed=discord.Embed(title=title,description=desc,color=0xC63D4D);embed.set_footer(text=footer)
    await channel.send(embed=embed,view=CompletionView())


async def disable_signup_messages(event):
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    for part in parts or []:
        if not part.get("id_mensaje_evento"):continue
        guild=bot.get_guild(int_field(part.get("id_servidor")))
        channel=guild.get_channel(int_field(part.get("id_canal_inscripciones"))) if guild else None
        message=await find_message(channel,part.get("id_mensaje_evento"))
        if message:
            try:await message.edit(view=None)
            except discord.HTTPException:log.warning("Could not close signup message for event %s",event["id_evento"])


async def expire_invites(event):
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    for part in parts or []:
        if part.get("estado_participacion")!="pendiente":continue
        guild=bot.get_guild(int_field(part.get("id_servidor")))
        channel=guild.get_channel(int_field(part.get("id_canal_admin"))) if guild else None
        message=await find_message(channel,part.get("id_mensaje_invitacion"))
        if message:
            try:await message.edit(view=None)
            except discord.HTTPException:pass
        await api("update_clan_participation",id_evento=event["id_evento"],id_servidor=part["id_servidor"],patch={"estado_participacion":"expirado","fecha_hora_decision":datetime.now(timezone.utc).isoformat()})


async def delete_event_publications(event):
    parts=await api("list_clan_participations",id_evento=event["id_evento"])
    event_id=event["id_evento"]
    for part in parts or []:
        guild=bot.get_guild(int_field(part.get("id_servidor")))
        if not guild:continue
        for channel_key,message_key in (("id_canal_admin","id_mensaje_invitacion"),("id_canal_inscripciones","id_mensaje_evento"),("id_canal_inscripciones","id_mensaje_resultados")):
            channel=guild.get_channel(int_field(part.get(channel_key)))
            message=await find_message(channel,part.get(message_key))
            if message:
                try:await message.delete()
                except discord.HTTPException:pass
        # Also remove only bot messages carrying this event's marker, never member posts/evidence.
        admin_ch=guild.get_channel(int_field(part.get("id_canal_admin")))
        signup_ch=guild.get_channel(int_field(part.get("id_canal_inscripciones")))
        for channel in (admin_ch,signup_ch):
            if not channel:continue
            try:
                async for msg in channel.history(limit=500):
                    if msg.author.id==bot.user.id and event_id_from(msg)==event_id:
                        await msg.delete()
            except discord.HTTPException:log.warning("Could not sweep event messages in %s",channel.id)
    await api("update_event",id_evento=event_id,patch={"fecha_hora_eliminacion_publicaciones":datetime.now(timezone.utc).isoformat()})


async def lifecycle_tick():
    try:
        events=await api("list_active_events")
        now=datetime.now(timezone.utc)
        for event in events or []:
            start=as_datetime(event.get("fecha_hora_inicio"));closed=as_datetime(event.get("fecha_hora_cierre"));state=str(event.get("estado") or "")
            if not start:continue
            try:
                if state in ("publicado","esperando_inicio") and start-timedelta(hours=1)<=now<start:
                    await expire_invites(event)
                if state in ("publicado","esperando_inicio","en_curso") and start<=now:
                    await api("update_event",id_evento=event["id_evento"],patch={"estado":"esperando_confirmacion_culminacion"})
                    event["estado"]="esperando_confirmacion_culminacion";event["fecha_hora_actualizacion"]=now.isoformat()
                    await disable_signup_messages(event);await send_completion_prompt(event)
                    continue
                if state=="esperando_confirmacion_culminacion":
                    last=as_datetime(event.get("fecha_hora_actualizacion")) or start
                    if now-last>=timedelta(hours=1):
                        await send_completion_prompt(event,reminder=True)
                        await api("update_event",id_evento=event["id_evento"],patch={"fecha_hora_actualizacion":now.isoformat()})
                elif state=="resultados_listos":
                    await ensure_final_review(event)
                elif state=="cerrado":
                    await publish_closed_results(event)
                    if closed and now>=closed+timedelta(hours=24) and not event.get("fecha_hora_eliminacion_publicaciones"):
                        await delete_event_publications(event)
            except Exception:
                log.exception("Lifecycle step failed for event %s",event.get("id_evento"))
    except Exception:
        log.exception("Could not load event lifecycle data")


@tasks.loop(minutes=1)
async def lifecycle_loop():
    await lifecycle_tick()


@lifecycle_loop.before_loop
async def before_lifecycle():
    await bot.wait_until_ready()


@bot.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    if before.position==after.position:return
    try:
        cfg=await config(after.guild.id,fresh=True)
        valid=await hierarchy_valid(after.guild,cfg)
        if valid:
            hierarchy_alerted.discard(after.guild.id);return
        if after.guild.id in hierarchy_alerted:return
        channel=after.guild.get_channel(int_field(cfg.get("id_canal_admin_eventos")))
        if channel:
            await channel.send(await tr(after.guild.id,"roles.hierarchy.repair_required","Se necesita ejecutar el comando `/adjust-role` para restablecer la funcionalidad del sistema.",lang=cfg.get("idioma")))
            hierarchy_alerted.add(after.guild.id)
    except Exception:log.exception("Could not check role hierarchy after update")


async def health(_request):
    return web.json_response({"ok":True,"service":"Events.xyz","discord_ready":bot.is_ready()})


async def main():
    if not all((TOKEN,SHEETS_URL,SHEETS_SECRET)):
        raise RuntimeError("Configura DISCORD_TOKEN, SHEETS_API_URL y SHEETS_API_SECRET como variables de entorno.")
    app=web.Application();app.router.add_get("/",health);app.router.add_get("/healthz",health)
    runner=web.AppRunner(app);await runner.setup()
    port=int(os.getenv("PORT","10000"));site=web.TCPSite(runner,"0.0.0.0",port);await site.start()
    log.info("Health server listening on port %s",port)
    try:await bot.start(TOKEN)
    finally:
        await runner.cleanup()
        if session and not session.closed:await session.close()


if __name__=="__main__":
    asyncio.run(main())
