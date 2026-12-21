from __future__ import annotations

import asyncio
import collections
import logging
import os
from pathlib import Path
import re
import time
import aiohttp
import discord
from discord.ext import commands, tasks

from src.core.config import Config
from src.security.owner import is_primary_owner, is_bot_staff, OWNER_ID, OWNER_IDS
from src.core.permissions import install_bot_staff_permission_overrides
from src.core.context import CustomContext
from src.database.base import BaseDatabase
from src.database.postgres import PostgresDatabase
from src.managers.guild_manager import GuildManager
from src.managers.permission_manager import PermissionManager
from src.managers.blacklist_manager import BlacklistManager
from src.managers.system_manager import SystemManager
from src.managers.log_manager import LogManager
from src.managers.premium_manager import PremiumManager
from src.managers.embed_manager import EmbedManager
from src.managers.event_manager import EventManager
from src.managers.ticket_manager import TicketManager
from src.managers.tech_manager import TechNewsManager
from src.managers.dev_pulse_manager import DevPulseManager
from src.managers.tech_realtime_manager import TechRealtimeManager
from src.managers.temp_voice_manager import TempVoiceManager
from src.managers.translator_manager import TranslatorManager
from src.managers.sticky_manager import StickyManager
from src.managers.antinuke_manager import AntinukeManager
from src.managers.media_manager import MediaManager
from src.managers.giveaway_manager import GiveawayManager
from src.managers.activity_manager import ActivityManager
from src.managers.ai_manager import AIManager
from src.utils.emojis import EmojiRegistry

logger = logging.getLogger("Kyoka.Core")


async def get_prefix(bot: KyokaBot, message: discord.Message) -> list[str]:
    """
    Resolve exactly one configured prefix per server (or the default in DMs).
    Bot mentions and explicit no-prefix authorization remain supported.
    """
    guild_id = message.guild.id if message.guild else None

    # Prefix resolution must never prevent command dispatch. A damaged or not-yet-
    # initialized guild cache falls back to the configured default instead of
    # raising inside discord.py's message parser.
    configured_prefix = Config.DEFAULT_PREFIX or "+"
    if guild_id is not None:
        try:
            guild_manager = getattr(bot, "guild_mgr", None)
            if guild_manager is not None:
                candidate = guild_manager.get_prefix(guild_id)
                if isinstance(candidate, str) and candidate.strip():
                    configured_prefix = candidate
        except Exception:
            logger.exception("Could not resolve guild prefix; using the configured default.")

    prefixes: list[str] = [configured_prefix]

    author_id = message.author.id if message.author else None
    no_prefix_users = getattr(bot, "no_prefix_users", set())
    no_prefix_enabled = getattr(bot, "no_prefix_enabled", Config.ENABLE_NO_PREFIX)
    is_no_prefix = bool(
        no_prefix_enabled
        and author_id is not None
        and (is_primary_owner(author_id) or is_bot_staff(author_id) or author_id in no_prefix_users)
    )
    if is_no_prefix:
        prefixes.append("")
    # Keep mention commands available even if the normal prefix is misconfigured.
    if bot.user:
        return commands.when_mentioned_or(*prefixes)(bot, message)
    return prefixes


_DEFAULT_PROXY_SENTINEL = object()


class KyokaBot(commands.Bot):
    """Production-grade custom Discord bot class for Kyoka."""

    def __init__(self, proxy: Any = _DEFAULT_PROXY_SENTINEL) -> None:
        install_bot_staff_permission_overrides()
        intents = discord.Intents.default()
        intents.message_content = False  # Temporarily disabled: privileged intents removed by Discord
        intents.members = False  # Temporarily disabled: privileged intents removed by Discord
        intents.presences = False  # Presence Intent is disabled in the Discord Developer Portal

        if proxy is _DEFAULT_PROXY_SENTINEL:
            proxy_url = Config.DISCORD_PROXY or os.getenv("DISCORD_PROXY", "").strip() or None
        else:
            proxy_url = proxy
        if proxy_url:
            # Mask credentials if present for security in logs
            import urllib.parse
            parsed_proxy = urllib.parse.urlparse(proxy_url)
            masked_host = f"{parsed_proxy.scheme}://{parsed_proxy.hostname}:{parsed_proxy.port}" if parsed_proxy.hostname else "configured proxy"
            logger.info(f"Outbound proxy configured: {masked_host}")

        super().__init__(
            command_prefix=get_prefix,
            intents=intents,
            help_command=None,
            case_insensitive=True,
            strip_after_prefix=True,
            status=discord.Status.online,
            proxy=proxy_url,
            max_messages=100,  # Cap message cache to 100 to conserve RAM in 500MB container
            chunk_guilds_at_startup=False,  # Skip blocking startup chunking to keep gateway latency low and agile
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=True,
                replied_user=True,
            ),
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name="over servers | members",
            ),
        )

        # No global processing-message hooks: commands respond directly to avoid
        # the extra send/edit/delete latency and channel clutter.

        if Config.CLIENT_ID:
            self._connection.application_id = Config.CLIENT_ID

        # Telemetry & Performance Instrumentation (bounded storage)
        from collections import deque
        self.slow_operations: deque = deque(maxlen=30)
        self._user_mention_cooldown: dict[int, float] = {}
        self._guild_mention_cooldown: dict[int, float] = {}
        self.custom_status: str | None = None

        # Sole Database Driver (Supabase PostgreSQL)
        from src.database.postgres import PostgresDatabase
        self.db: PostgresDatabase = PostgresDatabase(Config.DATABASE_URL)

        from src.core.cache import MicrosecondCache
        self.cache: MicrosecondCache = MicrosecondCache()

        self.session: aiohttp.ClientSession | None = None
        self.start_time: discord.datetime = discord.utils.utcnow()

        # Core Managers & Emoji Registry
        self.guild_mgr: GuildManager = GuildManager(self.db, cache=self.cache)
        self.perm_mgr: PermissionManager = PermissionManager(self, self.db)
        self.blacklist_mgr: BlacklistManager = BlacklistManager(self.db)
        self.sys_mgr: SystemManager = SystemManager(self.db)
        self.log_mgr: LogManager = LogManager(self.db)
        self.premium_mgr: PremiumManager = PremiumManager(self.db)
        self.embed_mgr: EmbedManager = EmbedManager(self.db)
        self.event_mgr: EventManager = EventManager(self.db)
        self.ticket_mgr: TicketManager = TicketManager(self.db)
        self.tech_mgr: TechNewsManager = TechNewsManager(self.db)
        self.dev_mgr: DevPulseManager = DevPulseManager(self.db)
        self.tech_realtime_mgr: TechRealtimeManager = TechRealtimeManager(self.db)
        self.temp_voice_mgr: TempVoiceManager = TempVoiceManager(self.db)
        self.translator_mgr: TranslatorManager = TranslatorManager(self.db)
        self.sticky_mgr: StickyManager = StickyManager(self.db)
        self.antinuke_mgr: AntinukeManager = AntinukeManager(self.db)
        self.media_mgr: MediaManager = MediaManager(self.db)
        self.giveaway_mgr: GiveawayManager = GiveawayManager(self.db)
        self.activity_mgr: ActivityManager = ActivityManager(self.db)
        self.ai_mgr: AIManager = AIManager(self.db)
        from src.managers.leveling_manager import LevelingManager
        self.leveling_mgr: LevelingManager = LevelingManager(self.db)
        from src.managers.reaction_role_manager import ReactionRoleManager
        self.reaction_role_mgr: ReactionRoleManager = ReactionRoleManager(self.db)
        from src.managers.custom_help_manager import CustomHelpManager
        self.custom_help_mgr: CustomHelpManager = CustomHelpManager(self.db)
        from src.managers.branding_manager import BrandingManager
        self.branding_mgr: BrandingManager = BrandingManager(self.db)
        from src.managers.invite_tracker_manager import InviteTrackerManager
        self.invite_tracker_mgr: InviteTrackerManager = InviteTrackerManager(self.db, bot=self)
        from src.managers.voice_welcome_manager import VoiceWelcomeManager
        self.voice_welcome_mgr: VoiceWelcomeManager = VoiceWelcomeManager(self, self.db)
        from src.managers.automod_manager import AutoModManager
        self.automod_mgr: AutoModManager = AutoModManager(self.db, bot=self)
        from src.managers.case_manager import CaseManager
        self.case_mgr: CaseManager = CaseManager(self.db)
        from src.core.task_manager import TaskManager
        self.task_mgr: TaskManager = TaskManager(self)
        from src.core.feature_registry import FeatureRegistry
        self.feature_registry: FeatureRegistry = FeatureRegistry(self)
        from src.core.command_registry import CommandRegistry
        self.command_registry: CommandRegistry = CommandRegistry(self)
        self.custom_emojis: EmojiRegistry = EmojiRegistry(self)
        self.no_prefix_users: set[int] = set()
        self.no_prefix_enabled: bool = Config.ENABLE_NO_PREFIX
        self.custom_status: str | None = None
        self.failed_extensions: dict[str, str] = {}

        # Attach Global Command Guard
        self.add_check(self._global_command_check)

    async def _start_processing_indicator(self, ctx: CustomContext) -> None:
        """Show a lightweight animated spinner while a command is running."""
        if getattr(ctx, "interaction", None) and not ctx.interaction.response.is_done():
            # Do not race commands that need to send their own initial interaction response.
            return
        frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
        from src.utils.emojis import em
        loading_emoji = em(self, "LOADING", fallback=frames[0], animated=True)
        try:
            message = await ctx.send(f"{loading_emoji} **KYŌKA is processing...**")
        except Exception:
            return
        ctx._kyoka_processing_message = message
        if str(loading_emoji).startswith("<"):
            return
        async def animate() -> None:
            index = 1
            try:
                while True:
                    await asyncio.sleep(0.55)
                    await message.edit(content=f"{frames[index % len(frames)]} **KYŌKA is processing...**")
                    index += 1
            except (asyncio.CancelledError, discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        ctx._kyoka_processing_task = asyncio.create_task(animate())

    async def _stop_processing_indicator(self, ctx: CustomContext) -> None:
        """Stop and remove the processing indicator after command completion."""
        task = getattr(ctx, "_kyoka_processing_task", None)
        if task:
            task.cancel()
        message = getattr(ctx, "_kyoka_processing_message", None)
        if message:
            try:
                await message.delete(delay=0.15)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    async def get_context(
        self, origin: discord.Message | discord.Interaction, *, cls: type[CustomContext] = CustomContext
    ) -> CustomContext:
        """Inject our CustomContext into all commands."""
        return await super().get_context(origin, cls=cls)

    async def _global_command_check(self, ctx: commands.Context) -> bool:
        """Global guard: blocks blacklisted users/guilds and handles maintenance mode."""
        # blacklist Check
        if self.blacklist_mgr.is_user_blacklisted(ctx.author.id):
            reason = self.blacklist_mgr.get_blacklist_reason(ctx.author.id)
            raise commands.CheckFailure(f"You are globally blacklisted from using this bot.\n> Reason: `{reason}`")

        if ctx.guild and self.blacklist_mgr.is_guild_blacklisted(ctx.guild.id):
            reason = self.blacklist_mgr.get_blacklist_reason(ctx.guild.id)
            raise commands.CheckFailure(f"This server is blacklisted from using this bot.\n> Reason: `{reason}`")

        # maintenance Mode Check
        if self.sys_mgr.maintenance_mode:
            if not is_primary_owner(ctx.author.id):
                raise commands.CheckFailure(
                    f"Bot is currently in Maintenance Mode.\n> Reason: `{self.sys_mgr.maintenance_reason}`"
                )

        # disabled Command Check
        cmd_name = ctx.command.qualified_name if ctx.command else ""
        if self.sys_mgr.is_command_disabled(cmd_name):
            if not is_primary_owner(ctx.author.id):
                raise commands.CheckFailure(f"Command `{cmd_name}` is temporarily disabled by administrators.")

        if ctx.guild and self.guild_mgr.is_command_disabled(ctx.guild.id, cmd_name):
            raise commands.CheckFailure(f"Command `{cmd_name}` is disabled in this server.")

        return True

    def record_slow_operation(self, name: str, duration_ms: float, details: str = "") -> None:
        """Record slow operation into bounded ring buffer without storing sensitive data."""
        self.slow_operations.append({
            "name": name,
            "duration_ms": duration_ms,
            "details": details,
            "timestamp": time.time(),
        })

    def _check_mention_cooldown(self, user_id: int, guild_id: int | None = None) -> bool:
        """Enforce per-user and per-guild cooldowns on bot mention triggers with bounded storage."""
        now = time.monotonic()
        if len(self._user_mention_cooldown) > 300:
            self._user_mention_cooldown = {uid: t for uid, t in self._user_mention_cooldown.items() if now - t < 60}
        if len(self._guild_mention_cooldown) > 300:
            self._guild_mention_cooldown = {gid: t for gid, t in self._guild_mention_cooldown.items() if now - t < 60}

        # Check guild cooldown (3s)
        if guild_id and now - self._guild_mention_cooldown.get(guild_id, 0.0) < 3.0:
            return False

        # Check user cooldown (10s)
        if now - self._user_mention_cooldown.get(user_id, 0.0) < 10.0:
            return False

        self._user_mention_cooldown[user_id] = now
        if guild_id:
            self._guild_mention_cooldown[guild_id] = now
        return True

    async def _handle_bot_mention(self, message: discord.Message) -> None:
        """Respond to bot mention with a short, clean, rate-limited Aizen card.
        Does not spam the channel with the entire help UI or heavy banners.
        """
        # Deduplication guard: never process the same message ID twice
        if not hasattr(self, "_processed_mentions"):
            self._processed_mentions = set()
        if message.id in self._processed_mentions:
            return
        self._processed_mentions.add(message.id)
        if len(self._processed_mentions) > 1000:
            self._processed_mentions.clear()

        try:
            from src.core.greetings import send_bot_mention_card
            await send_bot_mention_card(self, message)
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.debug(f"Permission or network notice sending bot mention card: {e}")
        except Exception as e:
            logger.debug(f"Notice on bot mention response: {e}")


    async def on_message(self, message: discord.Message) -> None:
        """Handle bot mentions and process prefix/mention commands."""
        if message.author.bot:
            return

        # Check for actual bot mentions using structured Discord data
        if self.user and self.user in message.mentions and not message.mention_everyone:
            # Check if this message was an explicit command invocation (e.g. '@KYOKA help', '@KYOKA ping')
            try:
                ctx = await self.get_context(message)
                if ctx.valid and ctx.command is not None:
                    # Valid command: let standard command processing handle it to avoid duplicate responses
                    await self.invoke(ctx)
                    return
            except Exception:
                pass

            # If the mention is standalone with no conversation prompt, show the prefix card
            clean_text = re.sub(rf"<@!?{self.user.id}>", "", message.content).strip()
            if not clean_text:
                if self._check_mention_cooldown(message.author.id, message.guild.id if message.guild else None):
                    await self._handle_bot_mention(message)
                return

        # Record qualifying message activity & progression in background (non-blocking & fail-safe)
        if message.guild:
            if (
                hasattr(self, "activity_mgr")
                and self.activity_mgr.should_record_message(
                    message.guild.id,
                    message.author.id,
                    message.channel.id,
                    len(message.content),
                )
            ):
                try:
                    asyncio.create_task(
                        self.activity_mgr.record_message(
                            message.guild.id,
                            message.author.id,
                            message.channel.id,
                            len(message.content),
                        )
                    )
                except Exception as e:
                    logger.debug(f"Activity logging notice: {e}")

            if hasattr(self, "leveling_mgr") and self.leveling_mgr.is_enabled(message.guild.id):
                try:
                    asyncio.create_task(self._process_message_xp(message))
                except Exception as e:
                    logger.debug(f"Leveling XP notice: {e}")

        # Always dispatch commands for non-bot messages. Log enough metadata to
        # diagnose prefix failures without logging message contents or secrets.
        try:
            await self.process_commands(message)
        except Exception:
            logger.exception(
                "Command dispatch failed (guild_id=%s, author_id=%s, content_length=%s).",
                message.guild.id if message.guild else None,
                message.author.id,
                len(message.content or ""),
            )
            raise

    async def _process_message_xp(self, message: discord.Message) -> None:
        """Process XP gain and optional level-up alerts safely in the background."""
        try:
            if not message.guild or not hasattr(self, "leveling_mgr"):
                return
            if not self.leveling_mgr.is_enabled(message.guild.id):
                return
            is_opt = self.activity_mgr.is_opted_out(message.author.id) if hasattr(self, "activity_mgr") else False
            awarded, new_xp, new_lvl, leveled_up = await self.leveling_mgr.award_message_xp(
                message.guild.id, message.author.id, is_opted_out=is_opt
            )
            if leveled_up and message.guild:
                cfg = self.leveling_mgr.get_guild_settings(message.guild.id)
                if cfg.get("announce", False):
                    ch = message.guild.get_channel(cfg.get("channel_id") or message.channel.id)
                    if ch:
                        await ch.send(f"🎉 Congratulations {message.author.mention}, you leveled up to **Level {new_lvl}**!")
        except Exception as e:
            logger.debug(f"Background XP processing notice: {e}")

    async def on_command(self, ctx: commands.Context) -> None:
        """Log command execution details safely (never logging sensitive credentials)."""
        guild_info = f"Guild {ctx.guild.id}" if ctx.guild else "Direct Message"
        logger.info(
            f"Command Executed: '{ctx.command.qualified_name}' by {ctx.author} (ID: {ctx.author.id}) "
            f"in {guild_info} | Prefix: '{ctx.prefix}'"
        )

    @property
    def http_session(self) -> aiohttp.ClientSession:
        """Provide an active aiohttp.ClientSession, lazily initializing if needed."""
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    async def setup_hook(self) -> None:
        """Asynchronous initialization before websocket login."""
        logger.info("Initializing async subsystems and managers...")

        # start HTTP Client Session
        self.session = aiohttp.ClientSession()

        # connect to Database Pool
        await self.db.connect()

        # load all Manager Caches & Custom Emojis
        await self.guild_mgr.load_cache()
        await self.perm_mgr.load_cache()
        await self.blacklist_mgr.load_cache()
        await self.sys_mgr.load_cache()
        await self.log_mgr.load_cache()
        await self.premium_mgr.load_cache()
        await self.ticket_mgr.load_cache()
        await self.tech_mgr.load_cache()
        await self.dev_mgr.load_cache()
        await self.tech_realtime_mgr.initialize()
        await self.temp_voice_mgr.load_cache()
        await self.translator_mgr.load_cache()
        await self.sticky_mgr.load_cache()
        await self.antinuke_mgr.load_cache()
        await self.media_mgr.load_cache()
        await self.giveaway_mgr.load_cache()
        await self.activity_mgr.load_cache()
        await self.ai_mgr.load_cache()
        await self.leveling_mgr.load_cache()
        await self.reaction_role_mgr.load_cache()
        await self.branding_mgr.load_cache()
        await self.custom_emojis.load()

        # Load No-Prefix authorized users into memory
        from src.security.owner import OWNER_ID, add_bot_staff
        self.no_prefix_users.add(OWNER_ID)
        try:
            np_rows = await self.db.fetch_all("SELECT user_id FROM system_no_prefix;")
            for r in np_rows:
                self.no_prefix_users.add(int(r["user_id"]))
            logger.info(f"Loaded {len(self.no_prefix_users)} No-Prefix authorized user(s) into memory cache.")
        except Exception as e:
            logger.debug(f"Notice loading No-Prefix users: {e}")

        # Load persistent bot staff members from database
        try:
            staff_rows = await self.db.fetch_all("SELECT user_id FROM system_bot_staff;")
            for r in staff_rows:
                add_bot_staff(int(r["user_id"]))
            if staff_rows:
                logger.info(f"Loaded {len(staff_rows)} persistent Bot Staff member(s) from database.")
        except Exception as e:
            logger.debug(f"Notice loading Bot Staff: {e}")

        # Load persistent custom bot status into memory
        try:
            status_row = await self.db.fetch_one("SELECT value FROM system_state WHERE key = 'bot_status';")
            if status_row and status_row.get("value"):
                self.custom_status = status_row["value"]
                logger.info(f"Loaded persistent custom bot status: {self.custom_status}")
        except Exception as e:
            logger.debug(f"Notice loading custom status: {e}")

        try:
            support_row = await self.db.fetch_one("SELECT value FROM system_state WHERE key = 'support_url';")
            if support_row and support_row.get("value"):
                Config.SUPPORT_URL = support_row["value"]
                logger.info("Loaded persisted global support-server URL.")
        except Exception as e:
            logger.warning("Could not load persisted global support-server URL: %s", e)

        # load Error Handler
        await self.load_extension("src.errors.handler")

        # dynamically Load all Cogs
        await self._load_all_extensions()

        # Slash Command Synchronization Strategy
        if Config.DEV_GUILD_ID:
            try:
                dev_guild = discord.Object(id=Config.DEV_GUILD_ID)
                self.tree.copy_global_to(guild=dev_guild)
                synced_dev = await self.tree.sync(guild=dev_guild)
                logger.info(
                    f"Instant Dev Sync: Synced {len(synced_dev)} slash commands to DEV_GUILD_ID ({Config.DEV_GUILD_ID})."
                )
            except Exception as e:
                logger.warning(f"DEV_GUILD_ID slash command sync failed: {e}")

        if Config.SYNC_COMMANDS_ON_STARTUP:
            try:
                synced = await self.tree.sync()
                logger.info(
                    f"Global Slash Sync: Successfully synced {len(synced)} application/slash commands globally to Discord API."
                )
            except Exception as e:
                logger.warning(f"Automatic global slash command sync failed: {e}")
        else:
            logger.info("Automatic global slash command sync on startup is disabled (set SYNC_COMMANDS_ON_STARTUP=true or use '+sync').")

        logger.info("Setup hook completed successfully.")

    async def _load_all_extensions(self) -> None:
        """Walk through src/cogs and load every python module."""
        cogs_dir = Path(__file__).resolve().parent.parent / "cogs"

        for file in sorted(cogs_dir.rglob("*.py")):
            relative_to_cogs = file.relative_to(cogs_dir)
            # Skip any file that starts with '_' or is inside a directory starting with '_'.
            if any(part.startswith("_") for part in relative_to_cogs.parts):
                continue

            relative = file.relative_to(cogs_dir.parent.parent)
            module_name = ".".join(relative.with_suffix("").parts)

            # There used to be three competing no-prefix cogs, each registering
            # the same "noprefix" command. Keep the developer/no_prefix hybrid
            # command as the single canonical implementation (prefix + slash).
            # These older/duplicate modules remain in the repo for history, but
            # must not be loaded alongside the canonical cog.
            if module_name in {
                "src.cogs.developer.noprefix",
                "src.cogs.noprefix",
            }:
                logger.info("Skipping duplicate no-prefix extension: %s", module_name)
                continue

            try:
                await self.load_extension(module_name)
                logger.info(f"Loaded extension: {module_name}")
            except Exception as e:
                self.failed_extensions[module_name] = type(e).__name__
                logger.error(f"Failed to load extension {module_name}: {type(e).__name__}", exc_info=e)

    async def close(self) -> None:
        """Gracefully release database pools, background tasks, presence loops, and network sessions."""
        logger.info("Shutting down Kyoka Bot gracefully...")

        if hasattr(self, "_rotate_presence") and self._rotate_presence.is_running():
            self._rotate_presence.cancel()

        if hasattr(self, "task_mgr"):
            try:
                await self.task_mgr.shutdown()
            except Exception as e:
                logger.warning(f"Error during TaskManager shutdown: {e}")

        if self.session and not self.session.closed:
            await self.session.close()

        if self.db and hasattr(self.db, "close"):
            try:
                await self.db.close()
            except Exception:
                pass

        await super().close()

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Cancel any running spam/repeat-message task linked to the deleted command message."""
        if hasattr(self, "task_mgr"):
            self.task_mgr.cancel_by_message_id(payload.message_id, reason="initiating_message_deleted")

    async def on_message_delete(self, message: discord.Message) -> None:
        """Cancel any running spam/repeat-message task linked to the deleted command message."""
        if hasattr(self, "task_mgr"):
            self.task_mgr.cancel_by_message_id(message.id, reason="initiating_message_deleted")

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Cancel task if the initiating command message was emptied or invalidated."""
        if hasattr(self, "task_mgr"):
            content = payload.data.get("content", "")
            if not content.strip():
                self.task_mgr.cancel_by_message_id(payload.message_id, reason="initiating_message_emptied")

    def calculate_presence_stats(self) -> tuple[int, int]:
        """Calculate the connected server count and managed member count safely.
        Accounts for unavailable guilds and missing member_count data.
        Does not make excessive API requests; utilizes cached guild data.
        Excludes the bot's own account from managed member counts.
        """
        valid_guilds = [g for g in self.guilds if not getattr(g, "unavailable", False)]
        server_count = len(valid_guilds)

        total_members = 0
        for g in valid_guilds:
            count = getattr(g, "member_count", None)
            if isinstance(count, int) and count > 0:
                # Exclude the bot itself from managed members
                managed = max(0, count - 1)
                total_members += managed

        return server_count, total_members

    def format_presence_activity_text(self, servers: int, members: int) -> str:
        """Format the dynamic Watching activity text.
        Uses the longest format fitting Discord's limits (max 128 chars).
        e.g. 'over 125 servers | 45,680 members'
        """
        srv_str = "1 server" if servers == 1 else f"{servers:,} servers"
        mbr_str = "1 member" if members == 1 else f"{members:,} members"

        full_text = f"over {srv_str} | {mbr_str}"
        if len(full_text) <= 128 and members > 0:
            return full_text

        fallback = f"over {srv_str}"
        return fallback[:128]

    async def update_dynamic_presence(self) -> None:
        """Central presence manager: updates Discord presence with live statistics."""
        try:
            if self.custom_status:
                await self.change_presence(
                    status=discord.Status.online,
                    activity=discord.Game(name=self.custom_status),
                )
                return

            servers, members = self.calculate_presence_stats()
            activity_text = self.format_presence_activity_text(servers, members)
            await self.change_presence(
                status=discord.Status.online,
                activity=discord.Activity(
                    type=discord.ActivityType.watching,
                    name=activity_text,
                ),
            )
        except Exception as e:
            logger.debug(f"Dynamic presence update notice: {e}")

    @tasks.loop(minutes=5)
    async def _rotate_presence(self) -> None:
        """Maintain persistent dynamic bot presence and Online status."""
        await self.update_dynamic_presence()


    @_rotate_presence.before_loop
    async def _before_rotate_presence(self) -> None:
        await self.wait_until_ready()


    async def on_ready(self) -> None:
        """Fired when Discord client has finished caching guilds."""
        logger.info("[KYOKA] Bot connected successfully")
        logger.info(
            f"Logged in as {self.user} (ID: {self.user.id}) across {len(self.guilds)} guilds."
        )

        # Never infer privileged identities from Discord team/application ownership.
        # The security policy has one immutable primary owner ID.
        from src.security.owner import OWNER_ID
        self.owner_id = OWNER_ID
        self.owner_ids = {OWNER_ID}

        # Snapshot guild states for zero-latency antinuke self-healing
        for g in self.guilds:
            try:
                self.antinuke_mgr.snapshot_guild_state(g)
            except Exception as e:
                logger.debug(f"Notice snapshotting guild {g.id}: {e}")

        # Immediately lock presence to Online with dynamic live statistics
        await self.update_dynamic_presence()
        if not self._rotate_presence.is_running():
            self._rotate_presence.start()

        # Refresh custom application emojis once Discord gateway connection is established
        if not self.custom_emojis._emojis:
            try:
                await self.custom_emojis.load()
            except Exception as e:
                logger.debug(f"Notice loading application emojis in on_ready: {e}")

        # Startup Diagnostics Log
        prefix_count = len(self.commands)
        slash_count = len(self.tree.get_commands())
        cogs_count = len(self.cogs)
        msg_intent = self.intents.message_content
        logger.info(
            f"=== KYOKA 3.0 STARTUP DIAGNOSTICS ===\n"
            f"> Cogs Loaded: {cogs_count}\n"
            f"> Registered Prefix Commands: {prefix_count}\n"
            f"> Registered Slash Commands: {slash_count}\n"
            f"> Prefix Mode: one configured prefix per server (mentions and authorized no-prefix retained)\n"
            f"> Gateway Message Content Intent: {'ENABLED (OK)' if msg_intent else 'DISABLED (CRITICAL)'}\n"
            f"======================================"
        )

        # Index feature and command registries
        if hasattr(self, "command_registry"):
            try:
                self.command_registry.rebuild_from_bot(self)
            except Exception as e:
                logger.warning(f"CommandRegistry rebuild failed: {e}")
        if hasattr(self, "feature_registry"):
            try:
                self.feature_registry.audit_system_features(self)
            except Exception as e:
                logger.warning(f"FeatureRegistry audit failed: {e}")

        logger.info("Dynamic presence active. Slash command tree initialized.")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Fired when Kyoka is invited to a new server."""
        from src.core.greetings import send_guild_welcome_card
        await send_guild_welcome_card(self, guild)
        try:
            await self.update_dynamic_presence()
        except Exception as e:
            logger.debug(f"Notice updating presence on guild join: {e}")

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Fired when Kyoka is removed from a server."""
        logger.info(f"Removed from guild: {guild.name} ({guild.id}).")
        # Clean up any active music player for this guild
        music_cog = self.get_cog("Music")
        if music_cog and hasattr(music_cog, "controller"):
            player = music_cog.controller.get_player(guild.id)
            if player:
                try:
                    await player.stop()
                except Exception:
                    pass
                music_cog.controller._players.pop(guild.id, None)
        try:
            await self.update_dynamic_presence()
        except Exception as e:
            logger.debug(f"Notice updating presence on guild remove: {e}")


# Backward Compatibility Alias
KyroBot = KyokaBot
