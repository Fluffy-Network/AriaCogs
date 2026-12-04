import discord
from discord import app_commands

from .pastes import Pastes

__red_end_user_data_statement__ = (
    "This cog does not store any user data. When someone runs it, the recent messages in that channel "
    "(text, names and attachments) are uploaded to the configured pastes site."
)


async def setup(bot):
    cog = Pastes(bot)
    await bot.add_cog(cog)

    @app_commands.context_menu(name="Paste messages up to here")
    async def paste_context(interaction: discord.Interaction, message: discord.Message):
        await cog.paste_context(interaction, message)

    paste_context.extras["red_force_enable"] = True  # works right after `[p]slash sync`, like Quotes
    cog.context_command = paste_context
    bot.tree.add_command(paste_context)
