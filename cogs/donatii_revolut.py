"""
cogs/donatii_revolut.py — comanda /revolut pentru donațiile primite pe Revolut.

Tu primești bani pe Revolut, scrii `/revolut <sumă>` (opțional o notă), iar botul:
  - salvează donația local (nu se pierde),
  - o trimite pe site-ul de „Încasări din donații" DACĂ ai configurat API-ul
    (adresa + token în dashboard). Până legi site-ul, doar o salvează și-ți dă totalul.

Revolut = transfer direct, deci implicit comision 0% (net = suma întreagă). Poți pune
alt procent din dashboard dacă vrei.

Config (cheia „revolut_cfg"): api_base, api_token, role_id, commission_pct
Donațiile (cheia „revolut_entries"): { "list": [ {amount, net, note, by, created_at} ] }
"""

import asyncio
import datetime
import uuid

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils import storage


# Prețurile oficiale pentru pachetele de MD (MD -> euro). Folosite de butonul
# „Adaugă MD" ca să știe ce sumă să înregistreze. Se pot schimba din dashboard.
DEFAULT_MD_PRICES = {
    "50": 5.0, "100": 10.0, "200": 20.0, "300": 30.0, "400": 40.0,
    "500": 50.0, "600": 60.0, "700": 70.0, "800": 80.0,
    "1100": 100.0, "2300": 200.0,
}


def _cfg(gid):
    return storage.get(gid, "revolut_cfg", {}) or {}


def get_md_prices(gid):
    """Întoarce maparea MD->preț (euro). Dacă n-ai setat nimic în dashboard,
    folosește lista implicită de mai sus."""
    p = _cfg(gid).get("md_prices")
    if isinstance(p, dict) and p:
        out = {}
        for k, v in p.items():
            kk = "".join(c for c in str(k) if c.isdigit())
            try:
                if kk:
                    out[kk] = round(float(v), 2)
            except (TypeError, ValueError):
                continue
        return out or dict(DEFAULT_MD_PRICES)
    return dict(DEFAULT_MD_PRICES)


def price_for_md(gid, md):
    """Prețul (euro) pentru un număr de MD, după lista de prețuri. None dacă MD-ul
    nu e în listă (atunci cel care cheamă poate încerca altă sursă pentru sumă)."""
    if md in (None, "", 0, "0"):
        return None
    key = "".join(c for c in str(md) if c.isdigit())
    return get_md_prices(gid).get(key)


def happy_hour(gid):
    """Întoarce (activ, procent_bonus) pentru Happy Hour. Când e activ, jucătorul
    primește cu X% mai multe MD — banii (donația) rămân pe suma plătită."""
    cfg = _cfg(gid)
    active = bool(cfg.get("happy_hour"))
    try:
        pct = float(cfg.get("happy_pct", 0) or 0)
    except (TypeError, ValueError):
        pct = 0.0
    return active, max(0.0, pct)


def _entries(gid):
    return storage.get(gid, "revolut_entries", {"list": []}) or {"list": []}


def _set_entries(gid, e):
    storage.set(gid, "revolut_entries", e)


def _can_use(member, cfg):
    """Cine poate folosi /revolut: Administrator/Gestionează server, SAU rolul setat."""
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return True
    rid = cfg.get("role_id")
    return bool(rid and str(rid) in {str(r.id) for r in getattr(member, "roles", [])})


async def _post_site_session(session, cfg, payload):
    """POST la pagina de donații. Întoarce True/False, sau None dacă API-ul nu e
    configurat (atunci se lucrează doar local). Versiune la nivel de modul, ca s-o
    poată folosi și alte cog-uri (ex. butonul «Adaugă MD» din tickete v2)."""
    base = (cfg.get("api_base") or "").strip()
    if not base or session is None:
        return None
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_token"):
        headers["Authorization"] = f"Bearer {cfg['api_token']}"
    try:
        async with session.post(base, json=payload, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=15)) as r:
            return r.status < 300
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return False


async def record_donation(gid, session, amount, *, method="Revolut", note="",
                          by="", by_id="", entry_id=None):
    """Înregistrează o donație: o salvează local în «revolut_entries» ȘI o trimite pe
    pagina de donații (dacă API-ul e pus). Reutilizată de comanda /revolut ȘI de
    butonul «Adaugă MD» din tickete v2. Întoarce (entry, sent) cu sent True/False/None.

    `amount` e suma în euro. Comisionul (commission_pct din revolut_cfg) se aplică la fel
    ca la /revolut, deci totalul rămâne consistent indiferent de unde vine donația."""
    cfg = _cfg(gid)
    pct = float(cfg.get("commission_pct", 0) or 0)
    amount = round(float(amount), 2)
    net = round(amount * (1 - pct / 100.0), 2)
    note = (note or "").strip()
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    entry = {
        "id": entry_id or uuid.uuid4().hex[:12],
        "amount": amount, "net": net, "commission_pct": pct,
        "note": note, "by": by, "by_id": by_id, "created_at": now,
        "method": method,
    }
    ents = _entries(gid)
    ents.setdefault("list", []).append(entry)
    _set_entries(gid, ents)
    sent = await _post_site_session(session, cfg, {
        "action": "add", "id": entry["id"], "method": method,
        "amount": amount, "net": net, "commission_pct": pct,
        "note": note, "by": by, "created_at": now,
    })
    return entry, sent


class RevolutDonatii(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session = None

    async def cog_load(self):
        self.session = aiohttp.ClientSession()

    def cog_unload(self):
        if self.session:
            self.bot.loop.create_task(self.session.close())

    async def _post_site(self, cfg, payload):
        """POST la site (adăugare sau ștergere). Întoarce True/False, sau None dacă
        API-ul nu e configurat (atunci se lucrează doar local)."""
        base = (cfg.get("api_base") or "").strip()
        if not base or self.session is None:
            return None
        headers = {"Content-Type": "application/json"}
        if cfg.get("api_token"):
            headers["Authorization"] = f"Bearer {cfg['api_token']}"
        try:
            async with self.session.post(base, json=payload, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=15)) as r:
                return r.status < 300
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    @app_commands.command(name="revolut",
                          description="Înregistrează o donație primită pe Revolut")
    @app_commands.describe(suma="Suma primită, în euro (ex: 10 sau 12.5)",
                           nota="Optional: referinta (apare pe site la Referinta)")
    async def revolut(self, interaction: discord.Interaction, suma: float, nota: str = ""):
        if interaction.guild is None:
            return await interaction.response.send_message(
                "Comanda merge doar pe server, nu în DM.", ephemeral=True)
        cfg = _cfg(interaction.guild_id)
        if not _can_use(interaction.user, cfg):
            return await interaction.response.send_message(
                "Nu ai voie să folosești această comandă.", ephemeral=True)
        if suma is None or suma <= 0:
            return await interaction.response.send_message(
                "Suma trebuie să fie mai mare ca 0.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        pct = float(cfg.get("commission_pct", 0) or 0)
        amount = round(float(suma), 2)
        net = round(amount * (1 - pct / 100.0), 2)
        note = (nota or "").strip()
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        entry = {
            "id": uuid.uuid4().hex[:12],   # id unic, ca să-l putem scoate de pe site
            "amount": amount, "net": net, "commission_pct": pct,
            "note": note,
            "by": str(interaction.user), "by_id": str(interaction.user.id),
            "created_at": now,
        }

        # 1) salvăm local (nu se pierde, chiar dacă site-ul nu e legat încă)
        ents = _entries(interaction.guild_id)
        ents.setdefault("list", []).append(entry)
        _set_entries(interaction.guild_id, ents)

        # 2) trimitem pe site dacă API-ul e configurat (nota -> câmpul „note")
        sent = await self._post_site(cfg, {
            "action": "add", "id": entry["id"], "method": "Revolut",
            "amount": amount, "net": net, "commission_pct": pct,
            "note": note, "by": entry["by"], "created_at": now,
        })

        total = round(sum(float(e.get("net", 0)) for e in ents["list"]), 2)
        if sent is True:
            site = "✅ Trimis și pe site."
        elif sent is False:
            site = "⚠️ Salvat local, dar n-am putut trimite pe site (verifică adresa/token-ul API)."
        else:
            site = "💾 Salvat local. (Site-ul nu e conectat încă — se trimite automat după ce pui API-ul.)"

        msg = (f"💝 Donație Revolut înregistrată: **€{amount:.2f}**"
               + (f" → net **€{net:.2f}** (comision {pct:g}%)" if pct else "")
               + (f"\n🔖 Referință: {note}" if note else "")
               + f"\n📊 Total Revolut: **€{total:.2f}** din {len(ents['list'])} donații.\n{site}")
        await interaction.followup.send(msg, ephemeral=True)

    @app_commands.command(name="revolut_scoate",
                          description="Scoate ultima donație Revolut (dacă ai greșit) — și de pe site")
    async def revolut_scoate(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message(
                "Comanda merge doar pe server, nu în DM.", ephemeral=True)
        cfg = _cfg(interaction.guild_id)
        if not _can_use(interaction.user, cfg):
            return await interaction.response.send_message(
                "Nu ai voie să folosești această comandă.", ephemeral=True)
        ents = _entries(interaction.guild_id)
        if not ents.get("list"):
            return await interaction.response.send_message(
                "Nu e nicio donație Revolut de scos.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        last = ents["list"].pop()  # ultima introdusă
        _set_entries(interaction.guild_id, ents)
        # o scoatem și de pe site (dacă API e conectat)
        removed = await self._post_site(cfg, {
            "action": "delete", "id": last.get("id"), "method": "Revolut"})

        total = round(sum(float(e.get("net", 0)) for e in ents["list"]), 2)
        if removed is True:
            site = "✅ Scoasă și de pe site."
        elif removed is False:
            site = "⚠️ Scoasă din bot, dar n-am putut scoate de pe site (verifică API-ul)."
        else:
            site = "💾 Scoasă din bot. (Site-ul nu e conectat încă.)"
        await interaction.followup.send(
            f"🗑️ Am scos ultima donație: **€{float(last.get('amount',0)):.2f}**."
            f"\n📊 Total Revolut: **€{total:.2f}** din {len(ents['list'])} donații.\n{site}",
            ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(RevolutDonatii(bot))
