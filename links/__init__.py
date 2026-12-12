import discord
from discord import app_commands

from .links import Links

__red_end_user_data_statement__ = (
    "This cog does not store any user data. URLs you shorten (and your Discord name and server name, as a note) "
    "are sent to the configured Links shortener."
)


async def setup(bot):
    cog = Links(bot)
    await bot.add_cog(cog)

    @app_commands.context_menu(name="Shorten links")
    async def short_context(interaction: discord.Interaction, message: discord.Message):
        await cog.short_context(interaction, message)

    short_context.extras["red_force_enable"] = True  # works right after `[p]slash sync`, like Quotes
    cog.context_command = short_context
    bot.tree.add_command(short_context)
