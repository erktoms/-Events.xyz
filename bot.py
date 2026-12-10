# Events.xyz Discord bot. Secrets are read only from environment variables.
import asyncio, json, logging, os, re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones
import aiohttp, discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

logging.basicConfig(level=os.getenv('LOG_LEVEL', 'INFO'))
log = logging.getLogger('events_xyz')
TOKEN = os.getenv('DISCORD_TOKEN', '').strip()
SHEETS_URL = os.getenv('SHEETS_API_URL', '').strip()
SHEETS_SECRET = os.getenv('SHEETS_API_SECRET', '').strip()
TEST_GUILD_ID = int(os.getenv('TEST_GUILD_ID', '0') or 0)
if not all((TOKEN, SHEETS_URL, SHEETS_SECRET)):
    raise RuntimeError('Configura DISCORD_TOKEN, SHEETS_API_URL y SHEETS_API_SECRET')

CATEGORY, INFO, ADMIN, SIGNUPS = '🏁 Eventos 🏁', '⚠️ Info Importante', '⚙️ Administrar Eventos', '✏️ Inscripciones'
ADMIN_ROLE = 'Admin Eventos'
LANG_COLUMNS = {'es': 'modalidad_es', 'en': 'modalidad_en', 'ru': 'modalidad_ru', 'pt-BR': 'modalidad_pt_br', 'pt_br': 'modalidad_pt_br', 'ro': 'modalidad_ro'}
session = None
translation_cache = {}
server_cache = {}
user_timezone_cache = {}
user_preferences_cache = {}
CACHE_SECONDS = 300

TIMEZONE_REGIONS = {
    'Africa': 'África', 'America': 'América', 'Antarctica': 'Antártida',
    'Arctic': 'Ártico', 'Asia': 'Asia', 'Atlantic': 'Atlántico',
    'Australia': 'Australia', 'Europe': 'Europa', 'Indian': 'Índico',
    'Pacific': 'Pacífico', 'Etc': 'Otras zonas / UTC',
}


class EventsBot(commands.Bot):
    async def setup_hook(self):
        global session
        session = aiohttp.ClientSession()
        self.add_view(SignupView())
        self.add_view(InviteView())
        try:
            await api('health')
            log.info('Apps Script disponible')
        except Exception:
            log.exception('No se pudo verificar Apps Script')
        if TEST_GUILD_ID:
            guild = discord.Object(id=TEST_GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def close(self):
        if session and not session.closed:
            await session.close()
        await super().close()


bot = EventsBot(command_prefix='!', intents=discord.Intents.default())

async def api(action, **payload):
    async with session.post(SHEETS_URL, json={'token': SHEETS_SECRET, 'action': action, **payload}, timeout=25) as res:
        data = await res.json(content_type=None)
        if res.status >= 400 or not data.get('ok'):
            raise RuntimeError(data.get('error', f'HTTP {res.status}'))
        return data.get('data')

async def config(guild_id):
    now = asyncio.get_running_loop().time()
    cached = server_cache.get(str(guild_id))
    if cached and cached[0] > now:
        return cached[1]
    result = await api('get_server', id_servidor=str(guild_id))
    server_cache[str(guild_id)] = (now + 60, result)
    return result

async def is_admin_channel(interaction):
    """Match the configured admin channel by ID; tolerate Discord's slugified name as fallback."""
    channel_id = None
    try:
        cfg = await config(interaction.guild_id)
        channel_id = (cfg or {}).get('id_canal_admin_eventos') or (cfg or {}).get('id_canal_admin')
    except Exception:
        log.exception('No pude leer el canal Administrar Eventos desde la Sheet; probaré el nombre normalizado.')
    if channel_id and str(channel_id) == str(interaction.channel_id):
        return True
    channel_name = getattr(interaction.channel, 'name', '') or ''
    normalize = lambda value: re.sub(r'[^a-z0-9]', '', str(value).casefold())
    return bool(channel_name and normalize(channel_name) == normalize(ADMIN))

async def user_preferences(user_id):
    uid = str(user_id)
    now = asyncio.get_running_loop().time()
    cached = user_timezone_cache.get(uid)
    cached = user_preferences_cache.get(uid)
    if cached and cached[0] > now:
        return cached[1]
    result = await api('get_user_preferences', id_usuario_discord=uid)
    user_timezone_cache[uid] = (now + CACHE_SECONDS, result)
    user_preferences_cache[uid] = (now + CACHE_SECONDS, result)
    return result

async def user_timezone(user_id):
    preferences = await user_preferences(user_id)
    return (preferences or {}).get('zona_horaria')

async def user_language(user_id, guild_id=None):
    """Preferencia individual; si aún no existe, usa el idioma del servidor."""
    preferences = await user_preferences(user_id)
    selected = (preferences or {}).get('idioma_preferido')
    if selected:
        return language_code(selected)
    cfg = await config(guild_id) if guild_id else None
    return language_code((cfg or {}).get('idioma'))

def parse_local_datetime(value, timezone_name):
    text = str(value or '').strip()
    if not text:
        raise ValueError('Fecha vacía')
    tz = ZoneInfo(timezone_name)
    normalized = text.replace('T', ' ')
    if normalized.endswith('Z'):
        return datetime.fromisoformat(text[:-1] + '+00:00').astimezone(tz)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = datetime.strptime(normalized, '%Y-%m-%d %H:%M')
    return parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed.astimezone(tz)

def language_code(value):
    value = str(value or 'es').lower().replace('-', '_')
    return value if value in ('es', 'en', 'ru', 'pt_br', 'ro') else 'es'

async def tr(guild_id, key, fallback=None, **variables):
    """Obtiene el texto traducido para el idioma configurado en el servidor."""
    cfg = await config(guild_id) if guild_id else None
    language = language_code((cfg or {}).get('idioma'))
async def tr(guild_id, key, fallback=None, user_id=None, **variables):
    """Obtiene traducción individual cuando se conoce al usuario; si no, la del servidor."""
    if user_id is not None:
        language = await user_language(user_id, guild_id)
    else:
        cfg = await config(guild_id) if guild_id else None
        language = language_code((cfg or {}).get('idioma'))
    now = asyncio.get_running_loop().time()
    cached = translation_cache.get(language)
    if not cached or cached[0] <= now:
        try:
            rows = await api('list_translations')
            texts = {}
            for row in rows or []:
                value = row.get(language) or row.get('es')
                if row.get('clave') and value:
                    texts[str(row['clave'])] = str(value)
            translation_cache[language] = (now + CACHE_SECONDS, texts)
            cached = translation_cache[language]
        except Exception:
            log.exception('No se pudo leer la hoja Traducciones')
            cached = (now + 30, {})
            translation_cache[language] = cached
    value = cached[1].get(key) or fallback or key
    try:
        return value.format_map(DefaultFormat(variables))
    except (ValueError, KeyError):
        return value

class DefaultFormat(dict):
    def __missing__(self, key):
        return '{' + key + '}'

async def catalog(guild_id, **filters):
async def catalog(guild_id, user_id=None, **filters):
    """Lee el catálogo editable de Parametros; los mapas no están codificados aquí."""
    rows = await api('list_maps', **filters)
    if user_id is not None:
        language = await user_language(user_id, guild_id)
    else:
    cfg = await config(guild_id)
    language = language_code((cfg or {}).get('idioma'))
        cfg = await config(guild_id)
        language = language_code((cfg or {}).get('idioma'))
    column = LANG_COLUMNS.get(language, 'modalidad_es')
    for row in rows:
        row['_modalidad_visible'] = row.get(column) or row.get('modalidad_es') or ''
    return rows

def unique_choices(rows, key, display_key=None, current=''):
    seen, choices = set(), []
    current = (current or '').casefold()
    for row in rows:
        value = str(row.get(key, '')).strip()
        label = str(row.get(display_key or key, value)).strip()
        if not value or value.casefold() in seen or (current and current not in label.casefold()):
            continue
        seen.add(value.casefold())
        choices.append(app_commands.Choice(name=label[:100], value=value[:100]))
        if len(choices) == 25:
            break
    return choices

async def is_event_admin(i):
    role = discord.utils.get(i.guild.roles, name=ADMIN_ROLE) if i.guild else None
    ok = isinstance(i.user, discord.Member) and role in i.user.roles if role else False
    if not ok:
        await i.response.send_message(
            await tr(i.guild_id, 'admin.role.required', 'Necesitas el rol **Admin Eventos**.'),
            ephemeral=True,
        )
    return ok

def event_id(message):
    for e in (message.embeds if message else []):
        if (e.footer.text or '').startswith('event_id:'):
            return e.footer.text.split(':', 1)[1].strip()
    return None

async def embed_event(e, guild_id):
    internal = e.get('tipo_evento') == 'interno'
    em = discord.Embed(title=e.get('nombre_evento', 'Evento'), color=0xD62828)
    type_key = 'event.type.internal' if internal else 'event.type.clans'
    type_fallback = 'Evento Interno' if internal else 'Evento Entre Clanes'
    em.set_author(name=await tr(guild_id, type_key, type_fallback))

    modality = e.get('modalidad', '—')
    if e.get('juego') and e.get('mapa'):
        try:
            catalog_rows = await api('list_maps', juego=e.get('juego'))
            lang = language_code((await config(guild_id) or {}).get('idioma'))
            column = LANG_COLUMNS.get(lang, 'modalidad_es')
            catalog_row = next((r for r in catalog_rows if str(r.get('mapa')) == str(e.get('mapa')) and str(r.get('modalidad_es'))), None)
            if catalog_row:
                modality = catalog_row.get(column) or catalog_row.get('modalidad_es') or modality
        except Exception:
            log.exception('No se pudo localizar la modalidad traducida del evento')

    if not internal:
        clan_template = await tr(guild_id, 'event.clan_prefix', 'Clan {nombre_clan}', nombre_clan=e.get('nombre_servidor_creador', '—'))
        em.add_field(name=await tr(guild_id, 'event.field.management', 'Gestión de evento'), value=clan_template, inline=False)
    em.add_field(name=await tr(guild_id, 'event.field.mode', 'Modalidad'), value=modality)
    map_text = str(e.get('mapa') or '—')
    if e.get('juego'):
        map_text += f" ({e['juego']})"
    em.add_field(name=await tr(guild_id, 'event.field.map', 'Mapa'), value=map_text)
    em.add_field(name=await tr(guild_id, 'event.field.laps', 'Cantidad de vueltas'), value=str(e.get('cantidad_vueltas') or await tr(guild_id, 'event.laps.not_applicable', 'No aplica')))
    labels = [
        (await tr(guild_id, 'event.field.start', 'Fecha y hora'), 'fecha_hora_inicio'),
        (await tr(guild_id, 'event.field.signup_deadline', 'Inscripciones hasta'), 'fecha_hora_cierre_inscripciones'),
    ]
    for label, key in labels:
        try:
            ts = int(datetime.fromisoformat(str(e[key]).replace('Z', '+00:00')).timestamp())
            em.add_field(name=label, value=f'<t:{ts}:F> (<t:{ts}:R>)', inline=False)
        except (KeyError, ValueError, TypeError): pass
    if not internal:
        try: clans = json.loads(e.get('servidores_confirmados_ids') or '[]')
        except (TypeError, ValueError): clans = []
        try:
            server_rows = await api('list_servers')
        except Exception:
            server_rows = []
            log.exception('No se pudieron cargar los nombres de los clanes confirmados')
        clan_names = {str(server.get('id_servidor')): server.get('nombre_clan') or server.get('nombre_servidor') or str(server.get('id_servidor')) for server in server_rows}
        confirmed_names = [clan_names.get(str(server_id), str(server_id)) for server_id in clans]
        em.add_field(name=await tr(guild_id, 'event.field.confirmed_clans', 'Clanes confirmados'), value=', '.join(confirmed_names) or await tr(guild_id, 'event.confirmed.none', 'Ningún clan confirmado todavía'), inline=False)
    if e.get('estado') == 'pausado':
        warning = await tr(guild_id, 'event.pause.warning', '⚠️EVENTO PAUSADO, NO BORRAR ESTE MENSAJE SIN QUE SEA CANCELADO EL EVENTO PREVIAMENTE ⚠️')
        note = await tr(guild_id, 'event.pause.note', '(O que los administradores acuerden Fecha / hora)')
        em.add_field(name='⚠️ ' + await tr(guild_id, 'event.status.paused', 'Evento pausado'), value=f'**{warning}**\n\n_*{note}_*', inline=False)
    em.set_footer(text=f"event_id:{e.get('id_evento')}")
    return em

async def send_event_post(channel, event, signup=True, invite=False):
    guild_id = channel.guild.id
    if signup:
        view = SignupView(await tr(guild_id, 'signup.button.signup', 'Inscribirme'))
    elif invite:
        view = InviteView(
            await tr(guild_id, 'invite.button.accept', 'Aceptar invitación'),
            await tr(guild_id, 'invite.button.reject', 'Rechazar invitación'),
        )
    else:
        view = None
    message = await channel.send(embed=await embed_event(event, guild_id), view=view)
    description = str(event.get('descripcion') or '')
    if description:
        title = await tr(guild_id, 'event.description.title', 'Descripción - {nombre_evento}', nombre_evento=event.get('nombre_evento', 'Evento'))
        prefix = f"**{title}**\n"
        while description:
            part, description = description[:1800], description[1800:]
            await channel.send((prefix if part else '') + part)
            prefix = ''
    return message

class SignupModal(discord.ui.Modal):
    def __init__(self, eid, default, title, prompt, placeholder):
        super().__init__(title=title, timeout=300)
        self.eid = eid
        self.username = discord.ui.TextInput(label=prompt[:45], placeholder=placeholder[:100], max_length=80)
        self.username.default = default[:80]
        self.add_item(self.username)
    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            e = await api('get_event', id_evento=self.eid)
            if not e or e.get('estado') != 'publicado': return await i.edit_original_response(content=await tr(i.guild_id, 'signup.unavailable', 'Inscripciones no disponibles.'), view=None)
            if e.get('tipo_evento') == 'entre_clanes':
                confirmed = json.loads(e.get('servidores_confirmados_ids') or '[]')
                if str(i.guild_id) not in {str(x) for x in confirmed}:
                    return await i.edit_original_response(content=await tr(i.guild_id, 'signup.server_unconfirmed', 'Este servidor todavía no confirmó su participación.'), view=None)
            name = self.username.value.strip()
            if not name:
                return await i.edit_original_response(content='El nombre de usuario en el juego es obligatorio.', view=None)
            await i.edit_original_response(
                content=f'Confirma tu inscripción con el nombre de usuario en el juego **{discord.utils.escape_markdown(name)}**. Este nombre se usará para los récords y el ranking.',
                view=ConfirmSignupView(self.eid, i.guild_id, i.guild.name, i.user.id, name),
            )
        except Exception as ex: await i.edit_original_response(content=await tr(i.guild_id, 'signup.error', 'No se pudo inscribir: {error}', error=ex), view=None)


class ConfirmSignupView(discord.ui.View):
    def __init__(self, event_id_value, guild_id, guild_name, user_id, game_name):
        super().__init__(timeout=300)
        self.event_id_value = str(event_id_value)
        self.guild_id = str(guild_id)
        self.guild_name = guild_name
        self.user_id = str(user_id)
        self.game_name = game_name

    async def interaction_check(self, interaction):
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message('Esta confirmación pertenece a otra persona.', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='Confirmar inscripción', style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        await interaction.response.defer()
        try:
            event = await api('get_event', id_evento=self.event_id_value)
            if not event or event.get('estado') != 'publicado':
                return await interaction.edit_original_response(content='Las inscripciones ya no están disponibles.', view=None)
            if event.get('tipo_evento') == 'entre_clanes':
                confirmed = json.loads(event.get('servidores_confirmados_ids') or '[]')
                if self.guild_id not in {str(x) for x in confirmed}:
                    return await interaction.edit_original_response(content='Este servidor todavía no confirmó su participación.', view=None)
            await api('register', participant={
                'id_evento': self.event_id_value,
                'id_servidor_participante': self.guild_id,
                'nombre_servidor': self.guild_name,
                'nombre_usuario_juego': self.game_name,
                'id_usuario_discord': self.user_id,
            })
            await interaction.edit_original_response(content='Inscripción confirmada.', view=CancelSignup(self.event_id_value, 'Cancelar inscripción'))
        except Exception as ex:
            log.exception('No se pudo confirmar la inscripción')
            await interaction.edit_original_response(content=f'No se pudo confirmar la inscripción: {ex}', view=None)

    @discord.ui.button(label='Cancelar', style=discord.ButtonStyle.secondary)
    async def discard(self, interaction, button):
        await interaction.response.edit_message(content='Inscripción cancelada; no se guardó ningún registro.', view=None)

class SignupView(discord.ui.View):
    def __init__(self, label='Inscribirme'):
        super().__init__(timeout=None)
        self.children[0].label = label
    @discord.ui.button(label='Inscribirme', style=discord.ButtonStyle.success, custom_id='events:signup')
    async def signup(self, i, button):
        eid = event_id(i.message)
        if not eid: return await i.response.send_message(await tr(i.guild_id, 'signup.no_event_id', 'No pude identificar el evento.'), ephemeral=True)
        await i.response.send_modal(SignupModal(
            eid,
            i.user.name,
            await tr(i.guild_id, 'signup.modal.title', 'Inscripción al evento'),
            await tr(i.guild_id, 'signup.prompt.username', 'Digite su nombre de usuario en el juego'),
            await tr(i.guild_id, 'signup.prompt.username.placeholder', 'Obligatorio para récords y ranking'),
        ))

class CancelSignup(discord.ui.View):
    def __init__(self, eid, label='Cancelar inscripción'):
        super().__init__(timeout=600)
        self.eid = eid
        self.children[0].label = label
    @discord.ui.button(label='Cancelar inscripción', style=discord.ButtonStyle.danger)
    async def cancel(self, i, button):
        await i.response.defer()
        await api('unregister', id_evento=self.eid, id_usuario_discord=str(i.user.id))
        await i.edit_original_response(content=await tr(i.guild_id, 'signup.cancelled', 'Inscripción cancelada.'), view=None)

class InviteView(discord.ui.View):
    def __init__(self, accept_label='Aceptar invitación', reject_label='Rechazar invitación'):
        super().__init__(timeout=None)
        self.children[0].label = accept_label
        self.children[1].label = reject_label
    @discord.ui.button(label='Aceptar invitación', style=discord.ButtonStyle.success, custom_id='events:accept')
    async def accept(self, i, button):
        if not await is_event_admin(i): return
        eid=event_id(i.message)
        try:
            e=await api('get_event', id_evento=eid)
            if not e: return await i.response.send_message(await tr(i.guild_id, 'event.not_available', 'El evento ya no está disponible.'), ephemeral=True)
            cfg=await config(i.guild_id)
            if not cfg: return await i.response.send_message(await tr(i.guild_id, 'invite.server_unconfigured', 'Este servidor no está configurado en Events.xyz.'), ephemeral=True)
            await api('update_clan_participation', id_evento=eid, id_servidor=str(i.guild_id), patch={'estado_participacion':'aceptado','id_usuario_decision':str(i.user.id)})
            ids=json.loads(e.get('servidores_confirmados_ids') or '[]')
            if str(i.guild_id) not in map(str, ids): ids.append(str(i.guild_id))
            await api('update_event', id_evento=eid, patch={'servidores_confirmados_ids':ids,'estado':'publicado'})
            e['servidores_confirmados_ids'] = json.dumps(ids)
            e['estado'] = 'publicado'
            ch=i.guild.get_channel(int(cfg['id_canal_inscripciones'])) if cfg.get('id_canal_inscripciones') else None
            if not ch: return await i.response.send_message(await tr(i.guild_id, 'invite.signup_channel_missing', 'Falta configurar Inscripciones.'), ephemeral=True)
            await send_event_post(ch, e)
            await i.response.send_message(await tr(i.guild_id, 'invite.accepted', 'Invitación aceptada y publicada.'), ephemeral=True)
        except Exception as ex: await i.response.send_message(await tr(i.guild_id, 'invite.accept.error', 'No se pudo aceptar: {error}', error=ex), ephemeral=True)
    @discord.ui.button(label='Rechazar invitación', style=discord.ButtonStyle.danger, custom_id='events:reject')
    async def reject(self, i, button):
        if await is_event_admin(i):
            eid=event_id(i.message)
            try:
                await api('update_clan_participation', id_evento=eid, id_servidor=str(i.guild_id), patch={'estado_participacion':'rechazado','id_usuario_decision':str(i.user.id)})
                await i.response.send_message(await tr(i.guild_id, 'invite.rejected', 'Invitación rechazada para este servidor.'), ephemeral=True)
            except Exception as ex:
                await i.response.send_message(await tr(i.guild_id, 'invite.reject.error', 'No se pudo guardar el rechazo: {error}', error=ex), ephemeral=True)

class ConfirmCreate(discord.ui.View):
    def __init__(self, data, invite_ids, confirm_label='Confirmar evento', discard_label='Descartar'):
        super().__init__(timeout=300)
        self.data = data
        self.invite_ids = invite_ids
        self.children[0].label = confirm_label
        self.children[1].label = discard_label
    @discord.ui.button(label='Confirmar evento', style=discord.ButtonStyle.primary)
    async def confirm(self, i, button):
        if not await is_event_admin(i): return
        # Acknowledge as a deferred update; all branches replace this preview message.
        await i.response.defer()
        try:
            d={**self.data, 'id_servidor_creador':str(i.guild_id), 'nombre_servidor_creador':i.guild.name, 'id_usuario_creador':str(i.user.id)}
            if d['tipo_evento']=='interno':
                d['estado']='publicado'; e=await api('create_event', event=d)
                cfg=await config(i.guild_id); ch=i.guild.get_channel(int(cfg['id_canal_inscripciones'])) if cfg else None
                if not ch: return await i.edit_original_response(content=await tr(i.guild_id, 'event.create.no_signup_channel', 'No existe canal Inscripciones configurado.'), embed=None, view=None)
                await send_event_post(ch, e)
                await i.edit_original_response(content=await tr(i.guild_id, 'event.create.internal_published', 'Evento interno publicado.'), embed=None, view=None)
            else:
                # El evento queda publicado para el creador; cada invitado se habilita
                # individualmente solo después de aceptar.
                d['estado']='publicado'; d['servidores_invitados_ids']=self.invite_ids
                d['servidores_confirmados_ids']=[str(i.guild_id)]
                e=await api('create_event', event=d); sent=0
                # El servidor creador ya confirmó su participación y publica su propio evento.
                creator_cfg=await config(i.guild_id)
                creator_channel=i.guild.get_channel(int(creator_cfg['id_canal_inscripciones'])) if creator_cfg and creator_cfg.get('id_canal_inscripciones') else None
                if creator_channel:
                    await send_event_post(creator_channel, e)
                for s in await api('list_servers'):
                    if str(s['id_servidor']) not in self.invite_ids: continue
                    await api('upsert_clan_participation', participation={'id_evento':e['id_evento'],'id_servidor':str(s['id_servidor']),'nombre_servidor':s.get('nombre_clan') or s.get('nombre_servidor'),'estado_participacion':'invitado'})
                    g=bot.get_guild(int(s['id_servidor']))
                    channel_id=s.get('id_canal_admin_eventos') or s.get('id_canal_admin')
                    ch=g.get_channel(int(channel_id)) if g and channel_id else None
                    if ch:
                        msg=await send_event_post(ch, e, signup=False, invite=True)
                        await api('update_clan_participation', id_evento=e['id_evento'], id_servidor=str(s['id_servidor']), patch={'id_canal_admin':str(ch.id),'id_mensaje_invitacion':str(msg.id)})
                        sent+=1
                await i.edit_original_response(content=await tr(i.guild_id, 'event.create.published_invites', 'Invitaciones enviadas a {cantidad} servidor(es).', cantidad=sent), embed=None, view=None)
        except Exception as ex:
            log.exception('Error creando evento'); await i.edit_original_response(content=await tr(i.guild_id, 'event.create.error', 'No se pudo crear el evento: {error}', error=ex), embed=None, view=None)
    @discord.ui.button(label='Descartar', style=discord.ButtonStyle.secondary)
    async def discard(self, i, button): await i.response.edit_message(content=await tr(i.guild_id, 'event.create.discarded', 'Creación descartada.'), embed=None, view=None)

def timezone_rows(region):
    if region == 'Etc':
        return sorted(['UTC'] + [z for z in available_timezones() if z.startswith('Etc/')])
    return sorted(z for z in available_timezones() if z.startswith(region + '/') and not z.startswith(('Etc/', 'SystemV/')))

class TimezoneOwnerView(discord.ui.View):
    def __init__(self, owner_id, timeout=600):
        super().__init__(timeout=timeout)
        self.owner_id = int(owner_id)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message('Este menú pertenece a otra persona.', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='Cancelar', style=discord.ButtonStyle.secondary, row=4)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content='Selección cancelada.', view=None)

class RegionSelect(discord.ui.Select):
    def __init__(self):
        opts = [discord.SelectOption(label=label, value=key) for key, label in TIMEZONE_REGIONS.items()]
        super().__init__(placeholder='1/3 · Selecciona una región', min_values=1, max_values=1, options=opts)

    async def callback(self, interaction):
        region = self.values[0]
        zones = timezone_rows(region)
        view = TimezoneGroupView(self.view.owner_id, region, zones) if len(zones) > 25 else TimezonePickerView(self.view.owner_id, region, zones)
        next_hint = 'Selecciona un grupo de zonas' if len(zones) > 25 else 'Selecciona tu zona horaria'
        await interaction.response.edit_message(content=f'**{TIMEZONE_REGIONS[region]}** · {next_hint}', view=view)

class RegionPickerView(TimezoneOwnerView):
    def __init__(self, owner_id):
        super().__init__(owner_id)
        self.add_item(RegionSelect())

class TimezoneGroupSelect(discord.ui.Select):
    def __init__(self, owner_id, region, zones):
        self.owner_id, self.region, self.zones = owner_id, region, zones
        self.chunks = [zones[i:i+25] for i in range(0, len(zones), 25)]
        base = TIMEZONE_REGIONS[region]
        opts = [discord.SelectOption(label=f'{base} {i+1}', value=str(i), description=f'{len(chunk)} zonas horarias') for i, chunk in enumerate(self.chunks)]
        super().__init__(placeholder='2/3 · Selecciona el grupo', min_values=1, max_values=1, options=opts)

    async def callback(self, interaction):
        chunk = self.chunks[int(self.values[0])]
        view = TimezonePickerView(self.owner_id, self.region, chunk)
        await interaction.response.edit_message(content=f'**{TIMEZONE_REGIONS[self.region]}** · Selecciona una zona horaria', view=view)

class TimezoneGroupView(TimezoneOwnerView):
    def __init__(self, owner_id, region, zones):
        super().__init__(owner_id)
        self.add_item(TimezoneGroupSelect(owner_id, region, zones))

class TimezoneSelect(discord.ui.Select):
    def __init__(self, owner_id, region, zones):
        self.owner_id = owner_id
        opts = [discord.SelectOption(label=z[:100], value=z) for z in zones[:25]]
        super().__init__(placeholder='3/3 · Selecciona la zona horaria', min_values=1, max_values=1, options=opts)

    async def callback(self, interaction):
        zone = self.values[0]
        try:
            ZoneInfo(zone)
            await interaction.response.defer()
            await api('upsert_user_preferences', preferences={'id_usuario_discord': str(interaction.user.id), 'zona_horaria': zone})
            user_timezone_cache.pop(str(interaction.user.id), None)
            user_preferences_cache.pop(str(interaction.user.id), None)
            await interaction.edit_original_response(content=f'Zona horaria guardada para ti: **{zone}**. Las fechas que ingreses para tus eventos usarán esta zona; Discord mostrará cada fecha según la hora local de cada lector.', view=None)
        except Exception as ex:
            log.exception('No se pudo guardar la zona horaria del usuario')
            if interaction.response.is_done():
                await interaction.edit_original_response(content=f'No se pudo guardar la zona horaria: {ex}', view=None)
            else:
                await interaction.response.edit_message(content=f'No se pudo guardar la zona horaria: {ex}', view=None)

class TimezonePickerView(TimezoneOwnerView):
    def __init__(self, owner_id, region, zones):
        super().__init__(owner_id)
        self.add_item(TimezoneSelect(owner_id, region, zones))

class LanguageSelect(discord.ui.Select):
    LANGUAGES = [
        ('Español', 'es'), ('English', 'en'), ('Русский', 'ru'),
        ('Português (Brasil)', 'pt_br'), ('Română', 'ro'),
    ]

    def __init__(self, owner_id):
        self.owner_id = int(owner_id)
        options = [discord.SelectOption(label=label, value=code) for label, code in self.LANGUAGES]
        super().__init__(placeholder='Selecciona tu idioma', min_values=1, max_values=1, options=options)

    async def callback(self, interaction):
        code = self.values[0]
        try:
            await interaction.response.defer(ephemeral=True)
            await api('upsert_user_preferences', preferences={
                'id_usuario_discord': str(interaction.user.id),
                'idioma_preferido': code,
            })
            user_preferences_cache.pop(str(interaction.user.id), None)
            label = dict((code, name) for name, code in self.LANGUAGES)[code]
            await interaction.edit_original_response(content=f'Idioma personal guardado: **{label}**. Esta preferencia es independiente del idioma y la zona horaria del servidor.', view=None)
        except Exception as ex:
            log.exception('No se pudo guardar el idioma personal')
            if interaction.response.is_done():
                await interaction.edit_original_response(content=f'No se pudo guardar el idioma: {ex}', view=None)
            else:
                await interaction.response.edit_message(content=f'No se pudo guardar el idioma: {ex}', view=None)

class LanguagePickerView(TimezoneOwnerView):
    def __init__(self, owner_id):
        super().__init__(owner_id)
        self.add_item(LanguageSelect(owner_id))

class ProtectedRolesSelect(discord.ui.RoleSelect):
    def __init__(self, view_owner, default_roles):
        self.view_owner = view_owner
        super().__init__(
            placeholder='Roles que deben quedar sobre Admin Eventos',
            min_values=0,
            max_values=25,
            default_values=default_roles[:25],
        )

    async def callback(self, interaction):
        selected_roles = [role for role in self.values if role != interaction.guild.default_role]
        self.view_owner.protected_role_ids = [str(role.id) for role in selected_roles]
        selected = ', '.join(role.mention for role in selected_roles) or 'ninguno (solo se conservarán por encima los roles que ya estén sobre el rol del bot)'
        await interaction.response.edit_message(
            content=f'Roles protegidos seleccionados: {selected}\n\nConfirma para crear o reconfigurar los canales y colocar **Admin Eventos** sobre los demás roles de miembros. Discord exige que el rol propio de la app esté por encima de los roles que administrará y tenga Gestionar roles.',
            view=self.view_owner,
        )


class SetupRolesView(discord.ui.View):
    def __init__(self, owner_id, guild, saved_role_ids=None):
        super().__init__(timeout=300)
        self.owner_id = int(owner_id)
        self.protected_role_ids = [str(x) for x in (saved_role_ids or [])]
        default_roles = [guild.get_role(int(role_id)) for role_id in self.protected_role_ids]
        default_roles = [role for role in default_roles if role and role != guild.default_role]
        self.add_item(ProtectedRolesSelect(self, default_roles))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message('Solo quien inició la configuración y tiene Gestionar servidor puede continuar.', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='Aplicar configuración', style=discord.ButtonStyle.primary, row=1)
    async def apply(self, interaction, button):
        await interaction.response.defer()
        try:
            await configure_server(interaction, self.protected_role_ids)
        except Exception as ex:
            log.exception('No se pudo configurar el servidor')
            await interaction.edit_original_response(content=f'No se completó la configuración: {ex}', view=None)

    @discord.ui.button(label='Cancelar', style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content='Configuración cancelada.', view=None)


async def configure_server(i: discord.Interaction, protected_role_ids):
    g=i.guild
    me = g.me
    if me is None or not me.guild_permissions.manage_roles:
        raise RuntimeError('La app necesita el permiso Gestionar roles para asignarse Admin Eventos y mantener la jerarquía.')
    role=discord.utils.get(g.roles,name=ADMIN_ROLE) or await g.create_role(name=ADMIN_ROLE,reason='Events.xyz')
    protected_roles = [g.get_role(int(rid)) for rid in protected_role_ids]
    protected_roles = [r for r in protected_roles if r and r != g.default_role and r.id != role.id]
    bot_ceiling = max((r for r in me.roles if r.id != role.id and r != g.default_role), key=lambda r: r.position, default=None)
    if bot_ceiling is None:
        raise RuntimeError('Discord no permite ubicar Admin Eventos: sube primero el rol propio de la app sobre los roles que administrará.')
    ceiling = min([bot_ceiling.position] + [r.position for r in protected_roles])
    target_position = ceiling - 1
    if target_position <= g.default_role.position:
        raise RuntimeError('No hay espacio jerárquico para Admin Eventos. Sube el rol propio de la app por encima de los roles de miembros y vuelve a ejecutar /configurar-app.')
    if role.position != target_position:
        await role.edit(position=target_position, reason='Events.xyz: aplicar jerarquía de Admin Eventos')
    # The bot must hold Admin Eventos too, while its managed bot role remains above it.
    me = g.me
    if role not in me.roles:
        await me.add_roles(role, reason='Events.xyz: asignar Admin Eventos al bot')
    cat=discord.utils.get(g.categories,name=CATEGORY) or await g.create_category(CATEGORY,overwrites={g.default_role:discord.PermissionOverwrite(view_channel=True,read_message_history=True)})
    me=g.me; everyone=g.default_role
    ow_admin={everyone:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=False),role:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=True),me:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=True,manage_messages=True)}
    ow_info={everyone:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=False),me:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=True)}
    ow_sign={everyone:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=True,embed_links=True),me:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=True,manage_messages=True,embed_links=True)}
    info=discord.utils.get(cat.text_channels,name=INFO) or await g.create_text_channel(INFO,category=cat,overwrites=ow_info)
    admin_topic='Comandos: /evento, /add-admin, /null-admin y /zona-horaria.'
    sign_topic='Inscripciones públicas y /historial-events.'
    admin=discord.utils.get(cat.text_channels,name=ADMIN) or await g.create_text_channel(ADMIN,category=cat,overwrites=ow_admin,topic=admin_topic)
    sign=discord.utils.get(cat.text_channels,name=SIGNUPS) or await g.create_text_channel(SIGNUPS,category=cat,overwrites=ow_sign,topic=sign_topic)
    await api('upsert_server',server={'id_servidor':str(g.id),'nombre_servidor':g.name,'nombre_clan':g.name,'idioma':'es','zona_horaria':'','id_categoria_eventos':str(cat.id),'id_canal_info_importante':str(info.id),'id_canal_admin_eventos':str(admin.id),'id_canal_inscripciones':str(sign.id),'id_rol_admin_eventos':str(role.id),'id_usuario_instalador':str(i.user.id),'roles_protegidos_ids':json.dumps([str(rid) for rid in protected_role_ids]),'permisos_confirmados':True,'estado_configuracion':'activo','activo':True})
    server_cache.pop(str(g.id), None)
    await admin.edit(topic=admin_topic); await sign.edit(topic=sign_topic)
    info_posts = [
        ('**⚙️ Administrar Eventos**', '**⚙️ Administrar Eventos**\nEn este canal se crean y administran eventos, se aceptan o rechazan invitaciones y se registran resultados. Comandos: `/evento`, `/add-admin`, `/null-admin` y `/zona-horaria`.'),
        ('**✏️ Inscripciones**', '**✏️ Inscripciones**\nAquí se publican eventos aceptados. Todos pueden inscribirse y consultar `/historial-events`. El nombre de usuario en el juego es obligatorio para el registro de récords y ranking.'),
        ('Configura tu zona horaria personal', 'Configura tu zona horaria personal con `/zona-horaria`. Discord mostrará las horas según la configuración local de cada lector. Borrar una publicación no cancela el evento.'),
        ('Configura tu zona horaria personal', 'Configura tu idioma personal con `/idioma` y tu zona horaria con `/zona-horaria`. Son preferencias independientes. Discord mostrará las horas según la configuración local de cada lector. Borrar una publicación no cancela el evento.'),
    ]
    existing_info_messages = [m async for m in info.history(limit=100) if bot.user and m.author.id == bot.user.id]
    for prefix, text in info_posts:
        existing = next((m for m in existing_info_messages if m.content.startswith(prefix)), None)
        if existing:
            await existing.edit(content=text)
        else:
            created = await info.send(text)
            existing_info_messages.append(created)
    await i.edit_original_response(content=f'Configuración lista: {info.mention}, {admin.mention}, {sign.mention}. **Admin Eventos** quedó sobre los roles de miembros y se asignó a la app. Configura tu zona horaria con `/zona-horaria`.', view=None)
    await i.edit_original_response(content=f'Configuración lista: {info.mention}, {admin.mention}, {sign.mention}. **Admin Eventos** quedó sobre los roles de miembros y se asignó a la app. Configura tu idioma con `/idioma` y tu zona horaria con `/zona-horaria`.', view=None)


@bot.tree.command(name='configurar-app', description='Configura Events.xyz en este servidor')
@app_commands.guild_only()
async def configure(i: discord.Interaction):
    if not i.user.guild_permissions.manage_guild:
        return await i.response.send_message('Solo alguien con el permiso Gestionar servidor puede configurar la app.', ephemeral=True)
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        cfg = await config(i.guild_id)
        try:
            saved_role_ids = json.loads((cfg or {}).get('roles_protegidos_ids') or '[]')
        except (TypeError, ValueError):
            saved_role_ids = []
        view = SetupRolesView(i.user.id, i.guild, saved_role_ids)
        await i.edit_original_response(
            content='Selecciona los roles de líderes o responsables que deben permanecer por encima de **Admin Eventos**. La selección se guardará para futuras reconfiguraciones. Si no eliges roles, se conservarán por encima los que ya estén sobre el rol de la app. Discord exige que el rol propio de la app esté por encima de los roles que administrará y tenga Gestionar roles.',
            view=view,
        )
    except Exception as ex:
        log.exception('No se pudo abrir la configuración del servidor')
        await i.edit_original_response(content=f'No pude cargar la configuración: {ex}', view=None)

class AdminRoleConfirmView(discord.ui.View):
    def __init__(self, owner_id, member_id, add):
        super().__init__(timeout=180)
        self.owner_id, self.member_id, self.add = int(owner_id), int(member_id), bool(add)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message('Este control pertenece a otra persona.', ephemeral=True)
            return False
        return await is_event_admin(interaction)

    @discord.ui.button(label='Confirmar', style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        await interaction.response.defer()
        if not await is_admin_channel(interaction):
            return await interaction.edit_original_response(content=f'Usa este comando en el canal {ADMIN}.', view=None)
        role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
        member = interaction.guild.get_member(self.member_id)
        if member is None:
            try:
                member = await interaction.guild.fetch_member(self.member_id)
            except discord.NotFound:
                return await interaction.edit_original_response(content='No encontré a esa persona en el servidor.', view=None)
        if role is None:
            return await interaction.edit_original_response(content='No existe el rol Admin Eventos. Ejecuta /configurar-app primero.', view=None)
        if self.add:
            await member.add_roles(role, reason=f'Asignado por {interaction.user}')
            text = f'Rol Admin Eventos asignado a {member.mention}.'
        else:
            await member.remove_roles(role, reason=f'Retirado por {interaction.user}')
            text = f'Rol Admin Eventos retirado a {member.mention}.'
        await interaction.edit_original_response(content=text, view=None)

    @discord.ui.button(label='Cancelar', style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content='Acción cancelada.', view=None)


class AdminMemberSelect(discord.ui.UserSelect):
    def __init__(self, owner_id, add):
        super().__init__(placeholder='Selecciona a una persona del servidor', min_values=1, max_values=1)
        self.owner_id, self.add = int(owner_id), bool(add)

    async def callback(self, interaction):
        target = self.values[0]
        action = 'asignar' if self.add else 'quitar'
        await interaction.response.edit_message(
            content=f'¿Confirmas {action} el rol **Admin Eventos** a {target.mention}?',
            view=AdminRoleConfirmView(self.owner_id, target.id, self.add),
        )


class AdminMemberPicker(discord.ui.View):
    def __init__(self, owner_id, add):
        super().__init__(timeout=180)
        self.add_item(AdminMemberSelect(owner_id, add))


async def start_admin_member_action(i, add):
    if not await is_event_admin(i):
        return
    await i.response.defer(ephemeral=True, thinking=True)
    if not await is_admin_channel(i):
        return await i.edit_original_response(content=f'Usa este comando en el canal {ADMIN}.', view=None)
    verb = 'asignar' if add else 'quitar'
    await i.edit_original_response(content=f'Selecciona a quién quieres {verb} el rol **Admin Eventos**:', view=AdminMemberPicker(i.user.id, add))


@bot.tree.command(name='add-admin', description='Selecciona a quién asignar Admin Eventos')
@app_commands.guild_only()
async def add_admin(i: discord.Interaction):
    await start_admin_member_action(i, True)


@bot.tree.command(name='null-admin', description='Selecciona a quién quitar Admin Eventos')
@app_commands.guild_only()
async def null_admin(i: discord.Interaction):
    await start_admin_member_action(i, False)

@bot.tree.command(name='zona-horaria',description='Configura tu zona horaria personal por región')
@app_commands.guild_only()
async def set_timezone(i:discord.Interaction):
    await i.response.send_message('Selecciona tu región horaria:',view=RegionPickerView(i.user.id),ephemeral=True)

@bot.tree.command(name='idioma', description='Configura tu idioma personal para Events.xyz')
@app_commands.guild_only()
async def set_language(i: discord.Interaction):
    await i.response.send_message('Selecciona tu idioma personal:', view=LanguagePickerView(i.user.id), ephemeral=True)

@bot.tree.command(name='servidores-eventos',description='Muestra servidores conectados disponibles para invitar')
@app_commands.guild_only()
async def servers(i:discord.Interaction):
    if not await is_event_admin(i): return
    await i.response.defer(ephemeral=True, thinking=True)
    rows=await api('list_servers',exclude_id=str(i.guild_id))
    rows = rows or []
    if not rows:
        return await i.edit_original_response(content=await tr(i.guild_id, 'servers.none', 'No hay otros servidores configurados.'), view=None)
    view = ServerDirectoryView(i.user.id, rows)
    await i.edit_original_response(content='Servidores conectados que puedes invitar:', embed=view.embed, view=view)


class ServerDirectoryView(discord.ui.View):
    def __init__(self, owner_id, rows, page=0):
        super().__init__(timeout=300)
        self.owner_id, self.rows, self.page = int(owner_id), rows, page
        self.pages = max(1, (len(rows) + 9) // 10)
        chunk = rows[page * 10:(page + 1) * 10]
        labels = [f"{s.get('nombre_clan') or s.get('nombre_servidor') or 'Servidor'} · {s['id_servidor']}" for s in chunk]
        embed = discord.Embed(title='Servidores conectados', description='\n'.join(labels), color=0x5865F2)
        embed.set_footer(text=f'Página {page + 1} de {self.pages}')
        self.embed = embed
        if page > 0:
            prev = discord.ui.Button(label='◀ Anterior', style=discord.ButtonStyle.secondary)
            prev.callback = self.previous
            self.add_item(prev)
        if page < self.pages - 1:
            nxt = discord.ui.Button(label='Siguiente ▶', style=discord.ButtonStyle.secondary)
            nxt.callback = self.next
            self.add_item(nxt)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message('Este listado pertenece a otra persona.', ephemeral=True)
            return False
        return True

    async def previous(self, interaction):
        view = ServerDirectoryView(self.owner_id, self.rows, self.page - 1)
        await interaction.response.edit_message(embed=view.embed, view=view)

    async def next(self, interaction):
        view = ServerDirectoryView(self.owner_id, self.rows, self.page + 1)
        await interaction.response.edit_message(embed=view.embed, view=view)

class EventDraft:
    def __init__(self, interaction, event_type=None, name='', start=None, cutoff=None, description='', timezone_name=None):
        self.owner_id = interaction.user.id
        self.guild_id = interaction.guild_id
        self.event_type = event_type
        self.name = name.strip()
        self.start = start
        self.cutoff = cutoff
        self.description = description.strip()
        self.timezone_name = timezone_name
        self.catalog_rows = []
        self.mode_id = None
        self.mode_label = None
        self.map_row = None
        self.laps = None
        self.servers = []
        self.invite_ids = set()

class DraftView(discord.ui.View):
    def __init__(self, draft, timeout=600):
        super().__init__(timeout=timeout)
        self.draft = draft

    async def interaction_check(self, interaction):
        if interaction.user.id != self.draft.owner_id:
            await interaction.response.send_message('Solo quien inició este evento puede continuar esta selección.', ephemeral=True)
            return False
        return True

    @discord.ui.button(label='Cancelar', style=discord.ButtonStyle.secondary, row=4)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content='Creación del evento descartada.', embed=None, view=None)


class EventTypeSelect(discord.ui.Select):
    def __init__(self, draft):
        self.draft = draft
        options = [
            discord.SelectOption(label='Evento Interno', value='interno', description='Solo participan miembros de este servidor.'),
            discord.SelectOption(label='Evento Entre Clanes', value='entre_clanes', description='Invita a servidores seleccionados.'),
        ]
        super().__init__(placeholder='1 · Selecciona el tipo de evento', min_values=1, max_values=1, options=options)

    async def callback(self, interaction):
        # Keep the selection flow on this same ephemeral message.
        await interaction.response.defer()
        try:
            zone = await user_timezone(interaction.user.id)
            if not zone:
                return await interaction.edit_original_response(content='Antes de crear un evento, configura tu zona horaria personal con `/zona-horaria`.', view=None)
            rows = await catalog(interaction.guild_id)
            rows = await catalog(interaction.guild_id, user_id=interaction.user.id)
            if not rows:
                return await interaction.edit_original_response(content='No hay modalidades o mapas activos en la hoja Parametros.', view=None)
            self.draft.event_type = self.values[0]
            self.draft.timezone_name = zone
            self.draft.catalog_rows = rows
            await interaction.edit_original_response(
                content='2 · Selecciona la modalidad. Después elegirás un mapa; cada opción indica también el juego.',
                view=ModePickerView(self.draft),
            )
        except Exception as ex:
            log.exception('No se pudo cargar la configuración de evento')
            await interaction.edit_original_response(content=f'No pude preparar las opciones del evento: {ex}', view=None)


class EventTypePickerView(DraftView):
    def __init__(self, draft):
        super().__init__(draft)
        self.add_item(EventTypeSelect(draft))

class ModeSelect(discord.ui.Select):
    def __init__(self, draft):
        self.draft = draft
        seen = set(); opts = []
        for row in draft.catalog_rows:
            mid = str(row.get('modalidad_id') or '')
            label = str(row.get('_modalidad_visible') or row.get('modalidad_es') or mid)
            if mid and mid not in seen:
                seen.add(mid); opts.append(discord.SelectOption(label=label[:100], value=mid))
        super().__init__(placeholder='1/4 · Selecciona la modalidad', min_values=1, max_values=1, options=opts[:25])

    async def callback(self, interaction):
        self.draft.mode_id = self.values[0]
        match = next((r for r in self.draft.catalog_rows if str(r.get('modalidad_id')) == self.draft.mode_id), None)
        self.draft.mode_label = (match or {}).get('_modalidad_visible') or (match or {}).get('modalidad_es') or self.draft.mode_id
        maps = [r for r in self.draft.catalog_rows if str(r.get('modalidad_id')) == self.draft.mode_id]
        await interaction.response.edit_message(content=f'Modalidad: **{self.draft.mode_label}**\n2 · Selecciona un mapa (cada opción incluye el juego):', view=MapPickerView(self.draft, maps))

class ModePickerView(DraftView):
    def __init__(self, draft):
        super().__init__(draft); self.add_item(ModeSelect(draft))

class MapSelect(discord.ui.Select):
    def __init__(self, draft, rows, page):
        self.draft, self.rows = draft, rows
        self.page = page; self.chunk = rows[page*25:(page+1)*25]
        opts=[]
        for n,row in enumerate(self.chunk):
            label=f"{row.get('mapa','')} ({row.get('juego','')})".strip()
            opts.append(discord.SelectOption(label=label[:100], value=str(n)))
        super().__init__(placeholder=f'2/4 · Mapa · página {page+1}/{max(1,(len(rows)+24)//25)}', min_values=1, max_values=1, options=opts)

    async def callback(self, interaction):
        self.draft.map_row = self.chunk[int(self.values[0])]
        await interaction.response.edit_message(content=f"{self.draft.mode_label} · **{self.draft.map_row.get('mapa')} ({self.draft.map_row.get('juego')})**\n3 · Selecciona las vueltas:", view=LapsPickerView(self.draft))

class MapPickerView(DraftView):
    def __init__(self, draft, rows, page=0):
        super().__init__(draft); self.rows=rows; self.page=page
        self.add_item(MapSelect(draft, rows, page))
        pages=max(1,(len(rows)+24)//25)
        if pages>1:
            prev=discord.ui.Button(label='◀ Anterior',style=discord.ButtonStyle.secondary,disabled=page==0,row=1)
            nxt=discord.ui.Button(label='Siguiente ▶',style=discord.ButtonStyle.secondary,disabled=page>=pages-1,row=1)
            prev.callback=lambda inter: self.turn_page(inter,-1)
            nxt.callback=lambda inter: self.turn_page(inter,1)
            self.add_item(prev); self.add_item(nxt)
    async def turn_page(self, interaction, delta):
        await interaction.response.edit_message(view=MapPickerView(self.draft,self.rows,self.page+delta))

class LapsSelect(discord.ui.Select):
    def __init__(self,draft):
        self.draft=draft
        opts=[discord.SelectOption(label='No aplica',value='No aplica')]+[discord.SelectOption(label=f'{n} vuelta'+('s' if n>1 else ''),value=str(n)) for n in range(1,21)]
        super().__init__(placeholder='3/4 · Cantidad de vueltas',min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        self.draft.laps=self.values[0]
        if self.draft.event_type=='interno':
            return await interaction.response.send_modal(EventDetailsModal(self.draft))
        await interaction.response.defer()
        servers=await api('list_servers',exclude_id=str(self.draft.guild_id))
        self.draft.servers=servers or []
        if not self.draft.servers:
            return await interaction.edit_original_response(content='No hay otros servidores conectados para invitar. Descarta y configura al menos otro servidor.',view=None)
        await interaction.edit_original_response(content=f'Vueltas: **{self.draft.laps}**\n4 · Selecciona los servidores que recibirán la invitación y pulsa Continuar:',view=ServerPickerView(self.draft))

class LapsPickerView(DraftView):
    def __init__(self,draft):
        super().__init__(draft); self.add_item(LapsSelect(draft))

class ServerSelect(discord.ui.Select):
    def __init__(self,draft,page):
        self.draft=draft; self.page=page; self.chunk=draft.servers[page*25:(page+1)*25]
        opts=[discord.SelectOption(label=str(s.get('nombre_clan') or s.get('nombre_servidor') or s['id_servidor'])[:100],value=str(s['id_servidor']),default=str(s['id_servidor']) in draft.invite_ids) for s in self.chunk]
        super().__init__(placeholder=f'Servidores · página {page+1}/{max(1,(len(draft.servers)+24)//25)}',min_values=0,max_values=max(1,len(opts)),options=opts)
    async def callback(self,interaction):
        page_ids={str(s['id_servidor']) for s in self.chunk}
        self.draft.invite_ids.difference_update(page_ids)
        self.draft.invite_ids.update(self.values)
        await interaction.response.edit_message(view=ServerPickerView(self.draft,self.page))

class ServerPickerView(DraftView):
    def __init__(self,draft,page=0):
        super().__init__(draft); self.page=page
        self.add_item(ServerSelect(draft,page))
        pages=max(1,(len(draft.servers)+24)//25)
        if pages>1:
            prev=discord.ui.Button(label='◀ Anterior',style=discord.ButtonStyle.secondary,disabled=page==0,row=1)
            nxt=discord.ui.Button(label='Siguiente ▶',style=discord.ButtonStyle.secondary,disabled=page>=pages-1,row=1)
            prev.callback=lambda inter:self.turn_page(inter,-1)
            nxt.callback=lambda inter:self.turn_page(inter,1)
            self.add_item(prev); self.add_item(nxt)
        cont=discord.ui.Button(label='Continuar',style=discord.ButtonStyle.primary,row=2)
        cont.callback=self.continue_to_preview
        self.add_item(cont)
    async def turn_page(self,interaction,delta):
        await interaction.response.edit_message(view=ServerPickerView(self.draft,self.page+delta))
    async def continue_to_preview(self,interaction):
        if not self.draft.invite_ids:
            return await interaction.response.send_message('Selecciona al menos un servidor para continuar.',ephemeral=True)
        await interaction.response.send_modal(EventDetailsModal(self.draft))


class EventDetailsModal(discord.ui.Modal, title='Datos del evento'):
    def __init__(self, draft):
        super().__init__(timeout=300)
        self.draft = draft
        self.name_input = discord.ui.TextInput(label='Nombre del evento', max_length=100)
        self.start_input = discord.ui.TextInput(label='Inicio · AAAA-MM-DD HH:MM', placeholder=f'Zona: {draft.timezone_name}', max_length=16)
        self.cutoff_input = discord.ui.TextInput(label='Cierre de inscripción · AAAA-MM-DD HH:MM', placeholder=f'Zona: {draft.timezone_name}', max_length=16)
        self.description_input = discord.ui.TextInput(label='Descripción', style=discord.TextStyle.paragraph, required=False, max_length=4000)
        for item in (self.name_input, self.start_input, self.cutoff_input, self.description_input):
            self.add_item(item)

    async def on_submit(self, interaction):
        try:
            self.draft.name = self.name_input.value.strip()
            self.draft.start = parse_local_datetime(self.start_input.value, self.draft.timezone_name)
            self.draft.cutoff = parse_local_datetime(self.cutoff_input.value, self.draft.timezone_name)
            self.draft.description = self.description_input.value.strip()
            if not self.draft.name:
                raise ValueError('El nombre del evento es obligatorio.')
            if self.draft.cutoff >= self.draft.start:
                raise ValueError('El cierre de inscripciones debe ser anterior al inicio del evento.')
            if self.draft.start <= datetime.now(self.draft.start.tzinfo):
                raise ValueError('La fecha y hora de inicio deben estar en el futuro.')
        except (ValueError, ZoneInfoNotFoundError) as ex:
            return await interaction.response.send_message(
                f'No pude validar los datos. Usa el formato AAAA-MM-DD HH:MM en {self.draft.timezone_name}. Detalle: {ex}',
                ephemeral=True,
            )
        await show_event_preview(interaction, self.draft)

async def show_event_preview(interaction,draft):
    row=draft.map_row or {}
    data={'tipo_evento':draft.event_type,'nombre_evento':draft.name,'juego':row.get('juego',''),'modalidad':draft.mode_label,'mapa':row.get('mapa',''),'cantidad_vueltas':draft.laps,'fecha_hora_inicio':draft.start.isoformat(),'fecha_hora_cierre_inscripciones':draft.cutoff.isoformat(),'zona_horaria_creador':draft.timezone_name,'descripcion':draft.description,'servidores_invitados_ids':sorted(draft.invite_ids),'servidores_confirmados_ids':[]}
    type_label='Evento Interno' if draft.event_type=='interno' else 'Evento Entre Clanes'
    map_label=f"{row.get('mapa','')} ({row.get('juego','')})"
    body=(f'**{type_label}**\n{draft.mode_label} · {map_label}\n'
          f'**Inicio:** <t:{int(draft.start.timestamp())}:F>\n'
          f'**Inscripciones hasta:** <t:{int(draft.cutoff.timestamp())}:F>\n'
          f'**Cantidad de vueltas:** {draft.laps}\n\n'
          'Recuerda elegir una fecha y hora adecuadas para todos los participantes.\n\n'
          '**Descripción:**\n'+(draft.description or '—'))
    em=discord.Embed(title=draft.name,description=body[:4000],color=0xD62828)
    await interaction.response.send_message(content='Revisa la información antes de confirmar.',embed=em,view=ConfirmCreate(data,sorted(draft.invite_ids)),ephemeral=True)

@bot.tree.command(name='evento',description='Crea un evento con selecciones y formularios interactivos')
@app_commands.guild_only()
async def create_event(i:discord.Interaction):
    if not await is_event_admin(i): return
    await i.response.defer(ephemeral=True, thinking=True)
    if not await is_admin_channel(i): return await i.edit_original_response(content=f'Usa este comando en el canal {ADMIN}.', view=None)
    draft = EventDraft(i)
    await i.edit_original_response(content='Selecciona qué tipo de evento quieres crear:', view=EventTypePickerView(draft))

class HistoryBaseView(discord.ui.View):
    def __init__(self, owner_id, timeout=600):
        super().__init__(timeout=timeout); self.owner_id=int(owner_id)
    async def interaction_check(self, interaction):
        if interaction.user.id!=self.owner_id:
            await interaction.response.send_message('Este menú pertenece a otra persona.',ephemeral=True); return False
        return True

class HistoryFilterSelect(discord.ui.Select):
    def __init__(self):
        opts=[discord.SelectOption(label=n,value=v) for n,v in [('General','general'),('Servidor','servidor'),('Modalidad','modalidad'),('Fechas','fechas')]]
        super().__init__(placeholder='Filtrar historial de eventos por…',min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        choice=self.values[0]
        if choice=='general': return await publish_history(interaction,{})
        if choice=='fechas': return await interaction.response.send_modal(HistoryDateModal())
        await interaction.response.defer()
        if choice=='modalidad':
            events=await api('list_events')
            modes=sorted({str(e.get('modalidad')) for e in events or [] if e.get('modalidad')})
            if not modes: return await publish_history(interaction,{'modalidad':'__none__'}, already_deferred=True)
            await interaction.edit_original_response(content='Selecciona la modalidad para filtrar:',view=HistoryModeView(self.view.owner_id,modes))
            return
        servers=await api('list_servers')
        if not servers: return await publish_history(interaction,{'id_servidor_creador':str(interaction.guild_id)}, already_deferred=True)
        await interaction.edit_original_response(content='Selecciona el servidor del historial:',view=HistoryServerView(self.view.owner_id,servers))

class HistoryStartView(HistoryBaseView):
    def __init__(self,owner_id):
        super().__init__(owner_id); self.add_item(HistoryFilterSelect())

class HistoryModeSelect(discord.ui.Select):
    def __init__(self,modes):
        self.modes=modes
        opts=[discord.SelectOption(label=m[:100],value=str(idx)) for idx,m in enumerate(modes[:25])]
        super().__init__(placeholder='Selecciona modalidad',min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        await publish_history(interaction,{'modalidad':self.modes[int(self.values[0])]})

class HistoryModeView(HistoryBaseView):
    def __init__(self,owner_id,modes):
        super().__init__(owner_id); self.add_item(HistoryModeSelect(modes))

class HistoryServerSelect(discord.ui.Select):
    def __init__(self,servers,page):
        self.servers=servers; self.page=page; self.chunk=servers[page*25:(page+1)*25]
        opts=[discord.SelectOption(label=str(s.get('nombre_clan') or s.get('nombre_servidor') or s['id_servidor'])[:100],value=str(s['id_servidor'])) for s in self.chunk]
        super().__init__(placeholder=f'Servidor · página {page+1}/{max(1,(len(servers)+24)//25)}',min_values=1,max_values=1,options=opts)
    async def callback(self,interaction):
        await publish_history(interaction,{'id_servidor_creador':self.values[0]})

class HistoryServerView(HistoryBaseView):
    def __init__(self,owner_id,servers,page=0):
        super().__init__(owner_id); self.servers=servers; self.page=page
        self.add_item(HistoryServerSelect(servers,page)); pages=(len(servers)+24)//25
        if pages>1:
            prev=discord.ui.Button(label='◀ Anterior',style=discord.ButtonStyle.secondary,disabled=page==0,row=1)
            nxt=discord.ui.Button(label='Siguiente ▶',style=discord.ButtonStyle.secondary,disabled=page>=pages-1,row=1)
            prev.callback=lambda inter:self.turn(inter,-1); nxt.callback=lambda inter:self.turn(inter,1)
            self.add_item(prev); self.add_item(nxt)
    async def turn(self,interaction,delta):
        await interaction.response.edit_message(view=HistoryServerView(self.owner_id,self.servers,self.page+delta))

class HistoryDateModal(discord.ui.Modal,title='Filtrar historial por fechas'):
    def __init__(self):
        super().__init__(timeout=300)
        self.desde=discord.ui.TextInput(label='Desde (AAAA-MM-DD)',required=False,max_length=10)
        self.hasta=discord.ui.TextInput(label='Hasta (AAAA-MM-DD)',required=False,max_length=10)
        self.add_item(self.desde); self.add_item(self.hasta)
    async def on_submit(self,interaction):
        filters={}
        try:
            if self.desde.value:
                datetime.strptime(self.desde.value,'%Y-%m-%d'); filters['fecha_desde']=self.desde.value+'T00:00:00'
            if self.hasta.value:
                datetime.strptime(self.hasta.value,'%Y-%m-%d'); filters['fecha_hasta']=self.hasta.value+'T23:59:59'
            if filters.get('fecha_desde') and filters.get('fecha_hasta') and filters['fecha_desde']>filters['fecha_hasta']:
                raise ValueError('La fecha inicial debe ser anterior a la final.')
            await publish_history(interaction,filters, from_component=False)
        except ValueError as ex:
            await interaction.response.send_message(f'Formato de fecha inválido: {ex}',ephemeral=True)

async def publish_history(interaction,filters,from_component=True,already_deferred=False):
    if not already_deferred and from_component:
        # Acknowledge with a deferred message update to keep this menu in place.
        await interaction.response.defer()
    elif not already_deferred:
        # Modal submissions have no source component message to update.
        await interaction.response.defer(ephemeral=True,thinking=True)
    try:
        events=await api('history',filters=filters)
        blocks=[]
        for e in events or []:
            start=e.get('fecha_hora_inicio') or ''
            try: start_text=f"<t:{int(datetime.fromisoformat(start.replace('Z','+00:00')).timestamp())}:F>"
            except (ValueError,TypeError): start_text=start or 'Sin fecha'
            map_text=f"{e.get('mapa','')} ({e.get('juego','')})".strip(' ()')
            parts=[f"**{e.get('nombre_evento','Evento')}** · {e.get('modalidad','')} · {map_text}",f"{e.get('estado','')} · {start_text}"]
            participants=e.get('participantes') or []
            if participants:
                parts.append('Ranking:')
                for p in participants:
                    place=p.get('puesto_general') or '—'; result=p.get('estatus') or ''
                    if p.get('puntaje_drift') not in ('',None): result=f"{p.get('puntaje_drift')} pts"
                    elif p.get('minutos') not in ('',None): result=f"{int(float(p.get('minutos') or 0)):02d}:{int(float(p.get('segundos') or 0)):02d}.{int(float(p.get('centesimas') or 0)):02d}"
                    parts.append(f"#{place} {p.get('nombre_usuario_juego') or 'Participante'} ({p.get('nombre_servidor') or 'Servidor'}) · {result}")
            blocks.append('\n'.join(parts))
        if not blocks: blocks=['No hay eventos para ese filtro.']
        await interaction.edit_original_response(content='Consulta lista; el resultado se publicó en este canal.',view=None)
        chunk=''
        for block in blocks:
            addition=block+'\n\n'
            if len(chunk)+len(addition)>1850:
                await interaction.channel.send(chunk); chunk=''
            chunk+=addition
        if chunk: await interaction.channel.send(chunk)
    except Exception as ex:
        log.exception('Error consultando historial')
        await interaction.edit_original_response(content=f'No se pudo consultar el historial: {ex}',view=None)

@bot.tree.command(name='historial-events',description='Consulta el historial público de eventos')
@app_commands.guild_only()
async def history(i:discord.Interaction):
    await i.response.send_message('Filtrar historial de eventos por:',view=HistoryStartView(i.user.id),ephemeral=True)

async def health(_request):
    return web.json_response({'ok': True, 'service': 'Events.xyz'})


async def main():
    app = web.Application()
    app.router.add_get('/', health)
    app.router.add_get('/healthz', health)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv('PORT', '10000'))
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()
    log.info('Health endpoint activo en el puerto %s', port)
    try:
        async with bot:
            await bot.start(TOKEN)
    finally:
        await runner.cleanup()

if __name__=='__main__': asyncio.run(main())
