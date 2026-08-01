import discord
from discord import app_commands

from .quotes import Quotes


async def setup(bot):
    cog = Quotes(bot)
    await bot.add_cog(cog)

    @app_commands.context_menu(name="Quote")
    async def quote_context(interaction: discord.Interaction, message: discord.Message):
        await cog.quote_context(interaction, message)

    # Red's tree parks context menus in a "disabled" bucket unless they're
    # explicitly enabled via `[p]slash enable` or marked for force-enable.
    # Force-enabling keeps the cog self-contained so it works right after sync.
    quote_context.extras["red_force_enable"] = True
    cog.context_command = quote_context
    bot.tree.add_command(quote_context)