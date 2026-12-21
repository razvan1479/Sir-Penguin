"""
Autorole — dă automat unul sau mai multe roluri oricui intră pe server.

Setari (cheia "autorole"):
  - enabled: bool
  - role_ids: [id, ...]   (rolurile date automat la intrare)
  - skip_bots: bool       (daca True, boti NU primesc rolurile; implicit True)

Ruleaza pe on_member_join, independent de mesajul de bun venit.
IMPORTANT: rolul botului trebuie sa fie MAI SUS decat rolurile date, altfel
Discord nu-l lasa sa le atribuie (si botul are nevoie de „Gestionează roluri").
"""
import discord
from discord.ext import commands

from utils import storage


class AutoRole(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def _role_ids(self, cfg):
        ids = list(cfg.get("role_ids") or [])
        if not ids and cfg.get("role_id"):   # retrocompat daca s-a salvat unul singur
            ids = [cfg["role_id"]]
        return ids

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.guild is None:
            return
        cfg = storage.get(member.guild.id, "autorole", {}) or {}
        if not cfg.get("enabled"):
            return
        if member.bot and cfg.get("skip_bots", True):
            return

        me = member.guild.me
        if me is None or not me.guild_permissions.manage_roles:
            return

        for rid in self._role_ids(cfg):
            try:
                role = member.guild.get_role(int(rid))
            except (ValueError, TypeError):
                role = None
            # sarim rolurile invalide, @everyone, rolurile gestionate de integrari,
            # si pe cele de deasupra botului (nu le poate da)
            if role is None or role.is_default() or role.managed or role >= me.top_role:
                continue
            if role in member.roles:
                continue
            try:
                await member.add_roles(role, reason="Autorole la intrarea pe server")
            except (discord.Forbidden, discord.HTTPException):
                pass


async def setup(bot):
    await bot.add_cog(AutoRole(bot))
