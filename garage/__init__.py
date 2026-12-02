from .garage import Garage

__red_end_user_data_statement__ = (
    "This cog does not store any user data. Registrations you look up are sent to the Garage service."
)


async def setup(bot):
    await bot.add_cog(Garage(bot))
