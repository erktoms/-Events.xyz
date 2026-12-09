# Events.xyz Discord bot. Secrets are read only from environment variables.
import asyncio, json, logging, os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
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
    raise RuntimeError(
        'Configura DISCORD_TOKEN, SHEETS_API_URL y SHEETS_API_SECRET'
    )

CATEGORY = '🏁 Eventos 🏁'
INFO = '⚠️ Info Importante'
ADMIN = '⚙️ Administrar Eventos'
SIGNUPS = '✏️ Inscripciones'
ADMIN_ROLE = 'Admin Eventos'
MODES = ['Circuito', 'Sprint', 'Aceleración', 'Drift', 'Calle X', 'U.R.L.']

session = None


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


bot = EventsBot(
    command_prefix='!',
    intents=discord.Intents.default()
)


async def api(action, **payload):
    async with session.post(
        SHEETS_URL,
        json={
            'token': SHEETS_SECRET,
            'action': action,
            **payload
        },
        timeout=25
    ) as res:
        data = await res.json(content_type=None)

        if res.status >= 400 or not data.get('ok'):
            raise RuntimeError(
                data.get('error', f'HTTP {res.status}')
            )

        return data.get('data')


async def config(guild_id):
    rows = await api('list_servers')
    return next(
        (
            row for row in rows
            if str(row.get('id_servidor')) == str(guild_id)
        ),
        None
    )


async def is_event_admin(interaction):
    role = (
        discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
        if interaction.guild
        else None
    )

    is_admin = (
        isinstance(interaction.user, discord.Member)
        and role in interaction.user.roles
        if role
        else False
    )

    if not is_admin:
        await interaction.response.send_message(
            'Necesitas el rol **Admin Eventos**.',
            ephemeral=True
        )

    return is_admin


def event_id(message):
    for embed in (message.embeds if message else []):
        footer = embed.footer.text or ''
        if footer.startswith('event_id:'):
            return footer.split(':', 1)[1].strip()

    return None


def embed_event(event):
    is_internal = event.get('tipo_evento') == 'interno'

    embed = discord.Embed(
        title=event.get('nombre_evento', 'Evento'),
        color=0xD62828
    )

    embed.set_author(
        name='Evento Interno' if is_internal else 'Evento Entre Clanes'
    )

    if not is_internal:
        embed.add_field(
            name='Gestión de evento',
            value=f"Clan {event.get('nombre_servidor_creador', '—')}",
            inline=False
        )

    embed.add_field(
        name='Modalidad',
        value=event.get('modalidad', '—')
    )
    embed.add_field(
        name='Mapa',
        value=event.get('mapa', '—')
    )
    embed.add_field(
        name='Cantidad de vueltas',
        value=str(event.get('cantidad_vueltas') or 'No aplica')
    )

    date_fields = [
        ('Fecha y hora', 'fecha_hora_inicio'),
        ('Inscripciones hasta', 'fecha_hora_cierre_inscripciones')
    ]

    for label, key in date_fields:
        try:
            date_value = str(event[key]).replace('Z', '+00:00')
            timestamp = int(
                datetime.fromisoformat(date_value).timestamp()
            )
            embed.add_field(
                name=label,
                value=f'<t:{timestamp}:F> (<t:{timestamp}:R>)',
                inline=False
            )
        except (KeyError, ValueError, TypeError):
            pass

    if not is_internal:
        try:
            clans = json.loads(
                event.get('servidores_confirmados_ids') or '[]'
            )
        except (TypeError, ValueError):
            clans = []

        embed.add_field(
            name='Clanes confirmados',
            value=', '.join(map(str, clans))
            or 'Ningún clan confirmado todavía',
            inline=False
        )

    if event.get('estado') == 'pausado':
        embed.add_field(
            name='⚠️ Evento pausado',
            value=(
                '**⚠️EVENTO PAUSADO, NO BORRAR ESTE MENSAJE SIN QUE SEA '
                'CANCELADO EL EVENTO PREVIAMENTE ⚠️**\n\n'
                '_(O que los administradores acuerden Fecha / hora)_'
            ),
            inline=False
        )

    embed.set_footer(
        text=f"event_id:{event.get('id_evento')}"
    )
    return embed


async def send_event_post(channel, event, signup=True, invite=False):
    if signup:
        view = SignupView()
    elif invite:
        view = InviteView()
    else:
        view = None

    await channel.send(
        embed=embed_event(event),
        view=view
    )

    description = str(event.get('descripcion') or '')
    if description:
        prefix = (
            f"**Descripcion - "
            f"{event.get('nombre_evento', 'Evento')}**\n"
        )

        while description:
            part = description[:1800]
            description = description[1800:]
            await channel.send((prefix if part else '') + part)
            prefix = ''


class SignupModal(discord.ui.Modal, title='Inscripción al evento'):
    username = discord.ui.TextInput(
        label='Digite su nombre de usuario en el juego',
        placeholder='Obligatorio para récords y ranking',
        max_length=80
    )

    def __init__(self, event_id_value, default_name):
        super().__init__()
        self.event_id_value = event_id_value
        self.username.default = default_name[:80]

    async def on_submit(self, interaction):
        try:
            event = await api(
                'get_event',
                id_evento=self.event_id_value
            )

            if not event or event.get('estado') != 'publicado':
                return await interaction.response.send_message(
                    'Inscripciones no disponibles.',
                    ephemeral=True
                )

            await api(
                'register',
                participant={
                    'id_evento': self.event_id_value,
                    'id_servidor_participante': str(interaction.guild_id),
                    'nombre_servidor': interaction.guild.name,
                    'nombre_usuario_juego': self.username.value.strip(),
                    'id_usuario_discord': str(interaction.user.id)
                }
            )

            await interaction.response.send_message(
                'Inscripción confirmada.',
                view=CancelSignup(self.event_id_value),
                ephemeral=True
            )

        except Exception as error:
            await interaction.response.send_message(
                f'No se pudo inscribir: {error}',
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
    async def signup(self, interaction, button):
        event_id_value = event_id(interaction.message)

        if not event_id_value:
            return await interaction.response.send_message(
                'No pude identificar el evento.',
                ephemeral=True
            )

        await interaction.response.send_modal(
            SignupModal(event_id_value, interaction.user.name)
        )


class CancelSignup(discord.ui.View):
    def __init__(self, event_id_value):
        super().__init__(timeout=600)
        self.event_id_value = event_id_value

    @discord.ui.button(
        label='Cancelar inscripción',
        style=discord.ButtonStyle.danger
    )
    async def cancel(self, interaction, button):
        await api(
            'unregister',
            id_evento=self.event_id_value,
            id_usuario_discord=str(interaction.user.id)
        )

        await interaction.response.edit_message(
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
    async def accept(self, interaction, button):
        if not await is_event_admin(interaction):
            return

        event_id_value = event_id(interaction.message)

        try:
            event = await api(
                'get_event',
                id_evento=event_id_value
            )

            confirmed_ids = json.loads(
                event.get('servidores_confirmados_ids') or '[]'
            )

            if str(interaction.guild_id) not in map(str, confirmed_ids):
                confirmed_ids.append(str(interaction.guild_id))

            await api(
                'update_event',
                id_evento=event_id_value,
                patch={
                    'servidores_confirmados_ids': confirmed_ids
                }
            )

            server = await config(interaction.guild_id)
            channel = (
                interaction.guild.get_channel(
                    int(server['id_canal_inscripciones'])
                )
                if server
                else None
            )

            if not channel:
                return await interaction.response.send_message(
                    'Falta configurar Inscripciones.',
                    ephemeral=True
                )

            await api(
                'update_event',
                id_evento=event_id_value,
                patch={'estado': 'publicado'}
            )

            await send_event_post(channel, event)

            await interaction.response.send_message(
                'Invitación aceptada y publicada.',
                ephemeral=True
            )

        except Exception as error:
            await interaction.response.send_message(
                f'No se pudo aceptar: {error}',
                ephemeral=True
            )

    @discord.ui.button(
        label='Rechazar invitación',
        style=discord.ButtonStyle.danger,
        custom_id='events:reject'
    )
    async def reject(self, interaction, button):
        if await is_event_admin(interaction):
            await interaction.response.send_message(
                'Invitación rechazada para este servidor.',
                ephemeral=True
            )


class ConfirmCreate(discord.ui.View):
    def __init__(self, event_data, invite_ids):
        super().__init__(timeout=300)
        self.event_data = event_data
        self.invite_ids = invite_ids

    @discord.ui.button(
        label='Confirmar evento',
        style=discord.ButtonStyle.primary
    )
    async def confirm(self, interaction, button):
        if not await is_event_admin(interaction):
            return

        try:
            data = {
                **self.event_data,
                'id_servidor_creador': str(interaction.guild_id),
                'nombre_servidor_creador': interaction.guild.name,
                'id_usuario_creador': str(interaction.user.id)
            }

            if data['tipo_evento'] == 'interno':
                data['estado'] = 'publicado'
                event = await api('create_event', event=data)
                server = await config(interaction.guild_id)

                channel = (
                    interaction.guild.get_channel(
                        int(server['id_canal_inscripciones'])
                    )
                    if server
                    else None
                )

                if not channel:
                    return await interaction.response.edit_message(
                        content='No existe canal Inscripciones configurado.',
                        embed=None,
                        view=None
                    )

                await send_event_post(channel, event)

                await interaction.response.edit_message(
                    content='Evento interno publicado.',
                    embed=None,
                    view=None
                )

            else:
                data['estado'] = 'invitacion'
                data['servidores_invitados_ids'] = self.invite_ids

                event = await api('create_event', event=data)
                sent_count = 0

                servers = await api('list_servers')
                for server in servers:
                    if str(server['id_servidor']) not in self.invite_ids:
                        continue

                    guild = bot.get_guild(int(server['id_servidor']))
                    channel = (
                        guild.get_channel(int(server['id_canal_admin']))
                        if guild
                        else None
                    )

                    if channel:
                        await send_event_post(
                            channel,
                            event,
                            signup=False,
                            invite=True
                        )
                        sent_count += 1

                await interaction.response.edit_message(
                    content=f'Invitaciones enviadas a {sent_count} servidor(es).',
                    embed=None,
                    view=None
                )

        except Exception as error:
            log.exception('Error creando evento')
            await interaction.response.send_message(
                f'No se pudo crear: {error}',
                ephemeral=True
            )

    @discord.ui.button(
        label='Descartar',
        style=discord.ButtonStyle.secondary
    )
    async def discard(self, interaction, button):
        await interaction.response.edit_message(
            content='Creación descartada.',
            embed=None,
            view=None
        )


@bot.tree.command(
    name='configurar-app',
    description='Crea categoría, canales y rol de Events.xyz'
)
@app_commands.guild_only()
async def configure(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        return await interaction.response.send_message(
            'Solo alguien con Gestionar servidor puede configurar.',
            ephemeral=True
        )

    await interaction.response.defer(
        ephemeral=True,
        thinking=True
    )

    guild = interaction.guild

    role = discord.utils.get(guild.roles, name=ADMIN_ROLE)
    if not role:
        role = await guild.create_role(
            name=ADMIN_ROLE,
            reason='Events.xyz'
        )

    category = discord.utils.get(guild.categories, name=CATEGORY)
    if not category:
        category = await guild.create_category(
            CATEGORY,
            overwrites={
                guild.default_role: discord.PermissionOverwrite(
                    view_channel=True,
                    read_message_history=True
                )
            }
        )

    bot_member = guild.me
    everyone = guild.default_role

    admin_overwrites = {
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
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            manage_messages=True
        )
    }

    info_overwrites = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True
        )
    }

    signup_overwrites = {
        everyone: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            embed_links=True
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            manage_messages=True,
            embed_links=True
        )
    }

    info_channel = (
        discord.utils.get(category.text_channels, name=INFO)
        or await guild.create_text_channel(
            INFO,
            category=category,
            overwrites=info_overwrites
        )
    )

    admin_channel = (
        discord.utils.get(category.text_channels, name=ADMIN)
        or await guild.create_text_channel(
            ADMIN,
            category=category,
            overwrites=admin_overwrites,
            topic=(
                'Comandos: /evento, /add-admin, /null-admin, '
                '/zona-horaria; aceptar/rechazar invitaciones '
                'y registrar resultados.'
            )
        )
    )

    signup_channel = (
        discord.utils.get(category.text_channels, name=SIGNUPS)
        or await guild.create_text_channel(
            SIGNUPS,
            category=category,
            overwrites=signup_overwrites,
            topic='Inscripciones públicas y /historial-events.'
        )
    )

    await api(
        'upsert_server',
        server={
            'id_servidor': str(guild.id),
            'nombre_servidor': guild.name,
            'zona_horaria': 'UTC',
            'idioma': 'es',
            'id_canal_admin': str(admin_channel.id),
            'id_canal_inscripciones': str(signup_channel.id),
            'id_canal_info': str(info_channel.id),
            'activo': True
        }
    )

    await info_channel.send(
        '**Ya puedes quitarle los permisos de GESTIONAR CANALES a esta app.** '
        'Conserva **GESTIONAR ROLES** y la jerarquía del bot sobre '
        '**Admin Eventos**.\n\n'
        '**⚙️ Administrar Eventos:** crear eventos, aceptar o rechazar '
        'invitaciones y registrar resultados. Comandos: `/evento`, '
        '`/add-admin`, `/null-admin`, `/zona-horaria`.\n\n'
        '**✏️ Inscripciones:** publicar eventos aceptados; inscribirse con '
        'el nombre del juego, obligatorio para récords y ranking. Todos '
        'pueden escribir y usar `/historial-events`.\n\n'
        'Las horas se muestran según la zona local de la configuración '
        'individual de tu Discord. Borrar un mensaje no cancela el evento; '
        'debe cancelarse mediante sus controles.'
    )

    await interaction.followup.send(
        f'Configuración lista: {info_channel.mention}, '
        f'{admin_channel.mention}, {signup_channel.mention}. '
        'Asigna miembros al rol **Admin Eventos**.',
        ephemeral=True
    )


@bot.tree.command(
    name='add-admin',
    description='Asigna el rol Admin Eventos'
)
@app_commands.guild_only()
async def add_admin(
    interaction: discord.Interaction,
    miembro: discord.Member
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
    if role:
        await miembro.add_roles(
            role,
            reason=f'Asignado por {interaction.user}'
        )

    await interaction.response.send_message(
        f'Rol asignado a {miembro.mention}.'
    )


@bot.tree.command(
    name='null-admin',
    description='Quita el rol Admin Eventos'
)
@app_commands.guild_only()
async def null_admin(
    interaction: discord.Interaction,
    miembro: discord.Member
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    role = discord.utils.get(interaction.guild.roles, name=ADMIN_ROLE)
    if role and role in miembro.roles:
        await miembro.remove_roles(
            role,
            reason=f'Retirado por {interaction.user}'
        )

    await interaction.response.send_message(
        f'Rol retirado a {miembro.mention}.'
    )


@bot.tree.command(
    name='zona-horaria',
    description='Configura la zona horaria del servidor'
)
@app_commands.guild_only()
async def set_timezone(
    interaction: discord.Interaction,
    zona: str
):
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    try:
        ZoneInfo(zona)
    except ZoneInfoNotFoundError:
        return await interaction.response.send_message(
            'Zona no válida; usa, por ejemplo, `America/Santiago`.',
            ephemeral=True
        )

    server = await config(interaction.guild_id)
    if not server:
        return await interaction.response.send_message(
            'Ejecuta /configurar-app primero.',
            ephemeral=True
        )

    server['zona_horaria'] = zona
    await api('upsert_server', server=server)
    await interaction.response.send_message(
        f'Zona horaria guardada: **{zona}**.'
    )


@bot.tree.command(
    name='servidores-eventos',
    description='Muestra servidores conectados disponibles para invitar'
)
@app_commands.guild_only()
async def servers(interaction: discord.Interaction):
    if not await is_event_admin(interaction):
        return

    rows = await api(
        'list_servers',
        exclude_id=str(interaction.guild_id)
    )

    text = '\n'.join(
        f"{server['nombre_servidor']} - {server['id_servidor']}"
        for server in rows
    ) or 'No hay otros servidores configurados.'

    await interaction.response.send_message(
        text[:1900],
        ephemeral=True
    )


@bot.tree.command(
    name='evento',
    description='Prepara un evento interno o entre clanes'
)
@app_commands.guild_only()
@app_commands.choices(tipo=[
    app_commands.Choice(
        name='Evento interno',
        value='interno'
    ),
    app_commands.Choice(
        name='Evento entre clanes',
        value='entre_clanes'
    )
])
@app_commands.choices(modalidad=[
    app_commands.Choice(name=mode, value=mode)
    for mode in MODES
])
async def create_event(
    interaction: discord.Interaction,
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
    if not await is_event_admin(interaction):
        return

    if interaction.channel.name != ADMIN:
        return await interaction.response.send_message(
            f'Usa el comando en {ADMIN}.',
            ephemeral=True
        )

    server = await config(interaction.guild_id)
    if not server:
        return await interaction.response.send_message(
            'Ejecuta /configurar-app primero.',
            ephemeral=True
        )

    try:
        timezone = ZoneInfo(server.get('zona_horaria', 'UTC'))

        start = datetime.fromisoformat(
            inicio.replace('Z', '+00:00')
        )
        cutoff = datetime.fromisoformat(
            cierre_inscripciones.replace('Z', '+00:00')
        )

        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone)

        if cutoff >= start or start <= datetime.now(start.tzinfo):
            raise ValueError(
                'El cierre debe ser anterior al inicio y el inicio debe ser futuro.'
            )

    except (ValueError, ZoneInfoNotFoundError) as error:
        return await interaction.response.send_message(
            f'Fecha/hora inválida. Usa AAAA-MM-DD HH:MM en '
            f'{server.get("zona_horaria", "UTC")}. {error}',
            ephemeral=True
        )

    invite_ids = [
        value.strip()
        for value in servidores_ids.split(',')
        if value.strip()
    ]

    if tipo.value == 'entre_clanes':
        available_ids = {
            str(item['id_servidor'])
            for item in await api(
                'list_servers',
                exclude_id=str(interaction.guild_id)
            )
        }

        if not invite_ids or any(
            value not in available_ids for value in invite_ids
        ):
            return await interaction.response.send_message(
                'Usa /servidores-eventos y pasa sus IDs separados por coma '
                'en servidores_ids.',
                ephemeral=True
            )

    event_data = {
        'tipo_evento': tipo.value,
        'nombre_evento': nombre,
        'modalidad': modalidad.value,
        'mapa': mapa,
        'juego': '',
        'cantidad_vueltas': vueltas,
        'fecha_hora_inicio': start.isoformat(),
        'fecha_hora_cierre_inscripciones': cutoff.isoformat(),
        'zona_horaria_creador': server.get('zona_horaria', 'UTC'),
        'descripcion': descripcion,
        'servidores_invitados_ids': invite_ids,
        'servidores_confirmados_ids': []
    }

    embed = discord.Embed(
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

    await interaction.response.send_message(
        'Revisa la información antes de confirmar.',
        embed=embed,
        view=ConfirmCreate(event_data, invite_ids),
        ephemeral=True
    )


@bot.tree.command(
    name='historial-events',
    description='Consulta el historial público de eventos'
)
@app_commands.choices(filtro=[
    app_commands.Choice(name=value, value=value)
    for value in ['general', 'servidor', 'modalidad', 'fechas']
])
async def history(
    interaction: discord.Interaction,
    filtro: app_commands.Choice[str],
    modalidad: str = '',
    fecha_desde: str = '',
    fecha_hasta: str = ''
):
    await interaction.response.defer(thinking=True)
    filters = {}

    if filtro.value == 'servidor' and interaction.guild_id:
        filters['id_servidor_creador'] = str(interaction.guild_id)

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
            f"**{event.get('nombre_evento', 'Evento')}** | "
            f"{event.get('modalidad', '')} | "
            f"{event.get('estado', '')}\n"
            f"{event.get('fecha_hora_inicio', 'Sin fecha')}"
            for event in events[:30]
        ] or ['No hay eventos para ese filtro.']

        text = '\n\n'.join(lines)

        for position in range(0, len(text), 1850):
            await interaction.followup.send(
                text[position:position + 1850]
            )

    except Exception as error:
        await interaction.followup.send(
            f'Error consultando historial: {error}'
        )


async def health(_request):
    return web.json_response({
        'ok': True,
        'service': 'Events.xyz'
    })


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


if __name__ == '__main__':
    asyncio.run(main())
