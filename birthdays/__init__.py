from .birthdays import Birthdays

__red_end_user_data_statement__ = (
    "This cog stores the birthday (day, month and optionally year) and timezone you choose to set, "
    "and which servers have celebrated it. Use `[p]birthday remove` to delete it."
)


async def setup(bot):
    await bot.add_cog(Birthdays(bot))
