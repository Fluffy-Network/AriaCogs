import discord
from discord import app_commands

from .reminders import Reminders


async def setup(bot):
    cog = Reminders(bot)
    await bot.add_cog(cog)

    @app_commands.context_menu(name="Remind me")
    async def remind_context(interaction: discord.Interaction, message: discord.Message):
        await cog.remind_context(interaction, message)

    # Force-enable so it works straight after `[p]slash sync`, like the Quote menu.
    remind_context.extras["red_force_enable"] = True
    bot.tree.add_command(remind_context)


async def teardown(bot):
    bot.tree.remove_command("Remind me", type=discord.AppCommandType.message)
