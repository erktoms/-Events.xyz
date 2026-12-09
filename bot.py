# Events.xyz Discord bot. Secrets are read only from environment variables.
import asyncio, json, logging, os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import aiohttp, discord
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
MODES = ['Circuito', 'Sprint', 'Aceleración', 'Drift', 'Calle X', 'U.R.L.']
session = None
bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())


async def api(action, **payload):
    async with session.post(
        SHEETS_URL,
        json={'token': SHEETS_SECRET, 'action': action, **payload},
        timeout=25
    ) as res:
        data = await res.json(content_type=None)
        if res.status >= 400 or not data.get('ok'):
            raise RuntimeError(data.get('error', f'HTTP {res.status}'))
        return data.get('data')


async def config(guild_id):
    rows = await api('list_servers')
    return next(
        (r for r in rows if str(r.get('id_servidor')) == str(guild_id)),
        None
    )


async def is_event_admin(i):
    role = discord.utils.get(i.guild.roles, name=ADMIN_ROLE) if i.guild else None
    ok = isinstance(i.user, discord.Member) and role in i.user.roles if role else False
    if not ok:
        await i.response.send_message(
            'Necesitas el rol **Admin Eventos**.',
            ephemeral=True
        )
    return ok


def event_id(message):
    for e in (message.embeds if message else []):
        if (e.footer.text or '').startswith('event_id:'):
            return e.footer.text.split(':', 1)[1].strip()
    return None


def embed_event(e):
    internal = e.get('tipo_evento') == 'interno'
    em = discord.Embed(
        title=e.get('nombre_evento', 'Evento'),
        color=0xD62828
    )
    em.set_author(name='Evento Interno' if internal else 'Evento Entre Clanes')

    if not internal:
        em.add_field(
            name='Gestión de evento',
            value=f"Clan {e.get('nombre_servidor_creador', '—')}",
            inline=False
        )

    em.add_field(name='Modalidad', value=e.get('modalidad', '—'))
    em.add_field(name='Mapa', value=e.get('mapa', '—'))
    em.add_field(
        name='Cantidad de vueltas',
        value=str(e.get('cantidad_vueltas') or 'No aplica')
    )

    for label, key in [
        ('Fecha y hora', 'fecha_hora_inicio'),
        ('Inscripciones hasta', 'fecha_hora_cierre_inscripciones')
    ]:
        try:
            ts = int(
                datetime.fromisoformat(
                    str(e[key]).replace('Z', '+00:00')
                ).timestamp()
            )
            em.add_field(
                name=label,
                value=f'<t:{ts}:F> (<t:{ts}:R>)',
                inline=False
            )
        except (KeyError, ValueError, TypeError):
            pass

    if not internal:
        try:
            clans = json.loads(e.get('servidores_confirmados_ids') or '[]')
        except (TypeError, ValueError):
            clans = []
        em.add_field(
            name='Clanes confirmados',
            value=', '.join(map(str, clans)) or 'Ningún clan confirmado todavía',
            inline=False
        )

    if e.get('estado') == 'pausado':
        em.add_field(
            name='⚠️ Evento pausado',
            value='**⚠️EVENTO PAUSADO, NO BORRAR ESTE MENSAJE SIN QUE SEA CANCELADO EL EVENTO PREVIAMENTE ⚠️**\n\n_(O que los administradores acuerden Fecha / hora)_',
            inline=False
        )

    em.set_footer(text=f"event_id:{e.get('id_evento')}")
    return em


async def send_event_post(channel, event, signup=True, invite=False):
    view = SignupView() if signup else InviteView() if invite else None
    await channel.send(embed=embed_event(event), view=view)

    description = str(event.get('descripcion') or '')
    if description:
        prefix = f"**Descripcion - {event.get('nombre_evento', 'Evento')}**\n"
        while description:
            part, description = description[:1800], description[1800:]
            await channel.send((prefix if part else '') + part)
            prefix = ''


class SignupModal(discord.ui.Modal, title='Inscripción al evento'):
    username = discord.ui.TextInput(
        label='Digite su nombre de usuario en el juego',
        placeholder='Obligatorio para récords y ranking',
        max_length=80
    )

    def __init__(self, eid, default):
        super().__init__()
        self.eid = eid
        self.username.default = default[:80]

    async def on_submit(self, i):
        try:
            e = await api('get_event', id_evento=self.eid)
            if not e or e.get('estado') != 'publicado':
                return await i.response.send_message(
                    'Inscripciones no disponibles.',
                    ephemeral=True
                )

            await api('register', participant={
                'id_evento': self.eid,
                'id_servidor_participante': str(i.guild_id),
                'nombre_servidor': i.guild.name,
                'nombre_usuario_juego': self.username.value.strip(),
                'id_usuario_discord': str(i.user.id)
            })

            await i.response.send_message(
                'Inscripción confirmada.',
                view=CancelSignup(self.eid),
                ephemeral=True
            )
        except Exception as ex:
            await i.response.send_message(
                f'No se pudo inscribir: {ex}',
                ephemeral=True
            )


class SignupView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label='Inscribirme',
        style=discord.ButtonStyle.success,
        custom_id='events:signup'
    )
    async def signup(self, i, button):
        eid = event_id(i.message)
        if not eid:
            return await i.response.send_message(
                'No pude identificar el evento.',
                ephemeral=True
            )
        await i.response.send_modal(SignupModal(eid, i.user.name))


class CancelSignup(discord.ui.View):
    def __init__(self, eid):
        super().__init__(timeout=600)
        self.eid = eid

    @discord.ui.button(
        label='Cancelar inscripción',
        style=discord.ButtonStyle.danger
    )
    async def cancel(self, i, button):
        await api(
            'unregister',
            id_evento=self.eid,
            id_usuario_discord=str(i.user.id)
        )
        await i.response.edit_message(
            content='Inscripción cancelada.',
            view=None
        )


class InviteView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label='Aceptar invitación',
        style=discord.ButtonStyle.success,
        custom_id='events:accept'
    )
    async def accept(self, i, button):
        if not await is_event_admin(i):
            return

        eid = event_id(i.message)
        try:
            e = await api('get_event', id_evento=eid)
            ids = json.loads(e.get('servidores_confirmados_ids') or '[]')
            if str(i.guild_id) not in map(str, ids):
                ids.append(str(i.guild_id))

            await api(
                'update_event',
                id_evento=eid,
                patch={'servidores_confirmados_ids': ids}
            )

            cfg = await config(i.guild_id)
            ch = i.guild.get_channel(
                int(cfg['id_canal_inscripciones'])
            ) if cfg else None

            if not ch:
                return await i.response.send_message(
                    'Falta configurar Inscripciones.',
                    ephemeral=True
                )

            await api(
                'update_event',
                id_evento=eid,
                patch={'estado': 'publicado'}
            )
            await send_event_post(ch, e)
            await i.response.send_message(
                'Invitación aceptada y publicada.',
                ephemeral=True
            )
        except Exception as ex:
            await i.response.send_message(
                f'No se pudo aceptar: {ex}',
                ephemeral=True
            )

    @discord.ui.button(
        label='Rechazar invitación',
        style=discord.ButtonStyle.danger,
        custom_id='events:reject'
    )
    async def reject(self, i, button):
        if await is_event_admin(i):
            await i.response.send_message(
                'Invitación rechazada para este servidor.',
                ephemeral=True
            )


class ConfirmCreate(discord.ui.View):
    def __init__(self, data, invite_ids):
        super().__init__(timeout=300)
        self.data = data
        self.invite_ids = invite_ids

    @discord.ui.button(
        label='Confirmar evento',
        style=discord.ButtonStyle.primary
    )
    async def confirm(self, i, button):
        if not await is_event_admin(i):
            return

        try:
            d = {
                **self.data,
                'id_servidor_creador': str(i.guild_id),
                'nombre_servidor_creador': i.guild.name,
                'id_usuario_creador': str(i.user.id)
            }

            if d['tipo_evento'] == 'interno':
                d['estado'] = 'publicado'
                e = await api('create_event', event=d)
                cfg = await config(i.guild_id)
                ch = i.guild.get_channel(
                    int(cfg['id_canal_inscripciones'])
                ) if cfg else None

                if not ch:
                    return await i.response.edit_message(
                        content='No existe canal Inscripciones configurado.',
                        embed=None,
                        view=None
                    )

                await send_event_post(ch, e)
                await i.response.edit_message(
                    content='Evento interno publicado.',
                    embed=None,
                    view=None
                )
            else:
                d['estado'] = 'invitacion'
                d['servidores_invitados_ids'] = self.invite_ids
                e = await api('create_event', event=d)
                sent = 0

                for s in await api('list_servers'):
                    if str(s['id_servidor']) not in self.invite_ids:
                        continue

                    g = bot.get_guild(int(s['id_servidor']))
                    ch = g.get_channel(int(s['id_canal_admin'])) if g else None

                    if ch:
                        await send_event_post(
                            ch,
                            e,
                            signup=False,
                            invite=True
                        )
                        sent += 1

                await i.response.edit_message(
                    content=f'Invitaciones enviadas a {sent} servidor(es).',
                    embed=None,
                    view=None
                )
        except Exception as ex:
            log.exception('Error creando evento')
            await i.response.send_message(
                f'No se pudo crear: {ex}',
                ephemeral=True
            )

    @discord.ui.button(
        label='Descartar',
        style=discord.ButtonStyle.secondary
    )
    async def discard(self, i, button):
        await i.response.edit_message(
            content='Creación descartada.',
            embed=None,
            view=None
        )


@bot.event
async def setup_hook():
    global session
    session = aiohttp.ClientSession()
    bot.add_view(SignupView())
    bot.add_view(InviteView())

    try:
        await api('health')
    except Exception:
        log.exception('No se pudo verificar Apps Script')

    if TEST_GUILD_ID:
        guild = discord.Object(id=TEST_GUILD_ID)
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
    else:
        await bot.tree.sync()


@bot.tree.command(
    name='configurar-app',
    description='Crea categoría, canales y rol de Events.xyz'
)
@app_commands.guild_only()
async def configure(i: discord.Interaction):
    if not i.user.guild_permissions.manage_guild:
        return await i.response.send_message(
            'Solo alguien con Gestionar servidor puede configurar.',
            ephemeral=True
        )

    await i.response.defer(ephemeral=True, thinking=True)
    g = i.guild

    role = discord.utils.get(g.roles, name=ADMIN_ROLE)
    if not role:
        role = await g.create_role(name=ADMIN_ROLE, reason='Events.xyz')

    cat = discord.utils.get(g.categories, name=CATEGORY)
    if not cat:
        cat = await g.create_category(
            CATEGORY,
            overwrites={
                g.default_role: discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True
                )
            }
        )

    me = g.me
    everyone = g.default_role

    ow_admin = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False
        ),
        role: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True
        ),
        me: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            manage_messages=True
        )
    }

    ow_info = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False
        ),
        me: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True
        )
    }

    ow_sign = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            embed_links=True
        ),
        me: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            manage_messages=True,
            embed_links=True
        )
    }

    info = discord.utils.get(cat.text_channels, name=INFO)
    if not info:
        info = await g.create_text_channel(
            INFO,
            category=cat,
            overwrites=ow_info
        )

    admin = discord.utils.get(cat.text_channels, name=ADMIN)
    if not admin:
        admin = await g.create_text_channel(
            ADMIN,
            category=cat,
            overwrites=ow_admin,
            topic='Comandos: /evento, /add-admin, /null-admin, /zona-horaria; aceptar/rechazar invitaciones y registrar resultados.'
        )

    sign = discord.utils.get(cat.text_channels, name=SIGNUPS)
    if not sign:
        sign = await g.create_text_channel(
            SIGNUPS,
            category=cat,
            overwrites=ow_sign,
            topic='Inscripciones públicas y /historial-events.'
        )

    await api('upsert_server', server={
        'id_servidor': str(g.id),
        'nombre_servidor': g.name,
        'zona_horaria': 'UTC',
        'idioma': 'es',
        'id_canal_admin': str(admin.id),
        'id_canal_inscripciones': str(sign.id),
        'id_canal_info': str(info.id),
        'activo': True
    })

    await info.send(
        '**Ya puedes quitarle los permisos de GESTIONAR CANALES a esta app.** '
        'Conserva **GESTIONAR ROLES** y la jerarquía del bot sobre **Admin Eventos**.\n\n'
        '**⚙️ Administrar Eventos:** crear eventos, aceptar o rechazar invitaciones '
        'y registrar resultados. Comandos: `/evento`, `/add-admin`, '
        '`/null-admin`, `/zona-horaria`.\n\n'
        '**✏️ Inscripciones:** publicar eventos aceptados; inscribirse con el '
        'nombre del juego, obligatorio para récords y ranking. Todos pueden '
        'escribir y usar `/historial-events`.\n\n'
        'Las horas se muestran según la zona local de la configuración individual '
        'de tu Discord. Borrar un mensaje no cancela el evento; debe cancelarse '
        'mediante sus controles.'
    )

    await i.followup.send(
        f'Configuración lista: {info.mention}, {admin.mention}, {sign.mention}. '
        'Asigna miembros al rol **Admin Eventos**.',
        ephemeral=True
    )


@bot.tree.command(
    name='add-admin',
    description='Asigna el rol Admin Eventos'
)
@app_commands.guild_only()
async def add_admin(i: discord.Interaction, miembro: discord.Member):
    if not await is_event_admin(i):
        return
    if i.channel.name != ADMIN:
        return await i.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    role = discord.utils.get(i.guild.roles, name=ADMIN_ROLE)
    if role:
        await miembro.add_roles(role, reason=f'Asignado por {i.user}')
    await i.response.send_message(f'Rol asignado a {miembro.mention}.')


@bot.tree.command(
    name='null-admin',
    description='Quita el rol Admin Eventos'
)
@app_commands.guild_only()
async def null_admin(i: discord.Interaction, miembro: discord.Member):
    if not await is_event_admin(i):
        return
    if i.channel.name != ADMIN:
        return await i.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    role = discord.utils.get(i.guild.roles, name=ADMIN_ROLE)
    if role and role in miembro.roles:
        await miembro.remove_roles(
            role,
            reason=f'Retirado por {i.user}'
        )
    await i.response.send_message(f'Rol retirado a {miembro.mention}.')


@bot.tree.command(
    name='zona-horaria',
    description='Configura la zona horaria del servidor'
)
@app_commands.guild_only()
async def set_timezone(i: discord.Interaction, zona: str):
    if not await is_event_admin(i):
        return
    if i.channel.name != ADMIN:
        return await i.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    try:
        ZoneInfo(zona)
    except ZoneInfoNotFoundError:
        return await i.response.send_message(
            'Zona no válida; usa, por ejemplo, `America/Santiago`.',
            ephemeral=True
        )

    cfg = await config(i.guild_id)
    if not cfg:
        return await i.response.send_message(
            'Ejecuta /configurar-app primero.',
            ephemeral=True
        )

    cfg['zona_horaria'] = zona
    await api('upsert_server', server=cfg)
    await i.response.send_message(f'Zona horaria guardada: **{zona}**.')


@bot.tree.command(
    name='servidores-eventos',
    description='Muestra servidores conectados disponibles para invitar'
)
@app_commands.guild_only()
async def servers(i: discord.Interaction):
    if not await is_event_admin(i):
        return

    rows = await api('list_servers', exclude_id=str(i.guild_id))
    text = "\n".join(
        f"{s['nombre_servidor']} - {s['id_servidor']}"
        for s in rows
    ) or "No hay otros servidores configurados."

    await i.response.send_message(text[:1900], ephemeral=True)


@bot.tree.command(
    name='evento',
    description='Prepara un evento interno o entre clanes'
)
@app_commands.guild_only()
@app_commands.choices(tipo=[
    app_commands.Choice(name='Evento interno', value='interno'),
    app_commands.Choice(name='Evento entre clanes', value='entre_clanes')
])
@app_commands.choices(modalidad=[
    app_commands.Choice(name=m, value=m) for m in MODES
])
async def create_event(
    i: discord.Interaction,
    tipo: app_commands.Choice[str],
    nombre: str,
    modalidad: app_commands.Choice[str],
    mapa: str,
    inicio: str,
    cierre_inscripciones: str,
    vueltas: str,
    descripcion: str,
    servidores_ids: str = ''
):
    if not await is_event_admin(i):
        return
    if i.channel.name != ADMIN:
        return await i.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    cfg = await config(i.guild_id)
    if not cfg:
        return await i.response.send_message(
            'Ejecuta /configurar-app primero.',
            ephemeral=True
        )

    try:
        tz = ZoneInfo(cfg.get('zona_horaria', 'UTC'))
        start = datetime.fromisoformat(inicio.replace('Z', '+00:00'))
        cutoff = datetime.fromisoformat(
            cierre_inscripciones.replace('Z', '+00:00')
        )

        if start.tzinfo is None:
            start = start.replace(tzinfo=tz)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=tz)

        if cutoff >= start or start <= datetime.now(start.tzinfo):
            raise ValueError('Cierre debe ser anterior al inicio futuro.')
    except (ValueError, ZoneInfoNotFoundError) as ex:
        return await i.response.send_message(
            f'Fecha/hora inválida. Usa AAAA-MM-DD HH:MM en '
            f'{cfg.get("zona_horaria", "UTC")}. {ex}',
            ephemeral=True
        )

    invites = [x.strip() for x in servidores_ids.split(',') if x.strip()]
    if tipo.value == 'entre_clanes':
        available = {
            str(s['id_servidor'])
            for s in await api(
                'list_servers',
                exclude_id=str(i.guild_id)
            )
        }
        if not invites or any(x not in available for x in invites):
            return await i.response.send_message(
                'Usa /servidores-eventos y pasa sus IDs separados por coma en servidores_ids.',
                ephemeral=True
            )

    data = {
        'tipo_evento': tipo.value,
        'nombre_evento': nombre,
        'modalidad': modalidad.value,
        'mapa': mapa,
        'juego': '',
        'cantidad_vueltas': vueltas,
        'fecha_hora_inicio': start.isoformat(),
        'fecha_hora_cierre_inscripciones': cutoff.isoformat(),
        'zona_horaria_creador': cfg.get('zona_horaria', 'UTC'),
        'descripcion': descripcion,
        'servidores_invitados_ids': invites,
        'servidores_confirmados_ids': []
    }

    em = discord.Embed(
        title=nombre,
        description=(
            f'**{tipo.name}** | {modalidad.value} | {mapa}\n'
            f'Inicio: <t:{int(start.timestamp())}:F>\n'
            f'Cierre: <t:{int(cutoff.timestamp())}:F>\n'
            f'Vueltas: {vueltas}\n\n'
            f'{descripcion[:900]}'
        ),
        color=0xD62828
    )

    await i.response.send_message(
        'Revisa la información antes de confirmar.',
        embed=em,
        view=ConfirmCreate(data, invites),
        ephemeral=True
    )


@bot.tree.command(
    name='historial-events',
    description='Consulta el historial público de eventos'
)
@app_commands.choices(filtro=[
    app_commands.Choice(name=x, value=x)
    for x in ['general', 'servidor', 'modalidad', 'fechas']
])
async def history(
    i: discord.Interaction,
    filtro: app_commands.Choice[str],
    modalidad: str = '',
    fecha_desde: str = '',
    fecha_hasta: str = ''
):
    await i.response.defer(thinking=True)
    filters = {}

    if filtro.value == 'servidor' and i.guild_id:
        filters['id_servidor_creador'] = str(i.guild_id)
    if filtro.value == 'modalidad' and modalidad:
        filters['modalidad'] = modalidad
    if filtro.value == 'fechas':
        if fecha_desde:
            filters['fecha_desde'] = fecha_desde
        if fecha_hasta:
            filters['fecha_hasta'] = fecha_hasta

    try:
        events = await api('history', filters=filters)
        lines = [
            f"**{e.get('nombre_evento', 'Evento')}** | "
            f"{e.get('modalidad', '')} | {e.get('estado', '')}\n"
            f"{e.get('fecha_hora_inicio', 'Sin fecha')}"
            for e in events[:30]
        ] or ["No hay eventos para ese filtro."]

        text = "\n\n".join(lines)
        for pos in range(0, len(text), 1850):
            await i.followup.send(text[pos:pos + 1850])
    except Exception as ex:
        await i.followup.send(f'Error consultando historial: {ex}')


async def main():
    async with bot:
        await bot.start(TOKEN)


if __name__ == '__main__':
    asyncio.run(main())
