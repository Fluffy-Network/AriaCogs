from .transport import Transport

__red_end_user_data_statement__ = (
    "This cog does not store any user data. Station and stop searches are sent to Realtime Trains and bustimes.org."
)


async def setup(bot):
    await bot.add_cog(Transport(bot))
