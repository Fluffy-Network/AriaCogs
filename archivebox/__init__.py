import discord
from discord import app_commands

from .archivebox import ArchiveBox

__red_end_user_data_statement__ = (
    "This cog sends URLs to an external ArchiveBox instance. It does not store any user data."
)


async def setup(bot):
    cog = ArchiveBox(bot)
    await bot.add_cog(cog)

    @app_commands.context_menu(name="Archive link")
    @app_commands.default_permissions(manage_messages=True)
    async def archive_context(interaction: discord.Interaction, message: discord.Message):
        await cog.archive_context(interaction, message)

    archive_context.extras["red_force_enable"] = True
    bot.tree.add_command(archive_context)
    cog.context_command = archive_context


async def teardown(bot):
    bot.tree.remove_command("Archive link", type=discord.AppCommandType.message)
