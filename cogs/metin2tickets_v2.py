"""
cogs/metin2tickets_v2.py — „Metin2 tickete v2" (DOAR partea de Discord).

Sistem de tickete pe bază de FORUM (fiecare ticket = un fir), în stilul din poză:
  - forum privat creat automat (doar rolul Helper + adminii îl văd)
  - fiecare ticket are un embed cu date de Metin2:
    Caracter, Nivel, Canal (CHx), Hartă, Stare, Preluat de
  - tag-urile forumului = categoriile: Bug / Problemă / Propunere / Reclamație / Live
  - butoane: Preiau · Răspunde · Teleport GM · Pentru admin · Rezolvat
    (pe donații, în plus: Adaugă MD · Info Revolut · Info IBAN)
  - răspunsurile apar ANONIM ca „Suport" (numele helperului nu se vede)

E complet pe Discord — ticketele le creezi cu comanda /ticket sau cu butonul de
test din dashboard. NU se leagă de jocul Metin2 (asta e v2 standalone, cerut așa).
Puntea veche spre joc (cogs/metin2bridge.py) rămâne separată și neatinsă.

Config în storage, cheia „m2v2" (per server):
  enabled, forum_id, helper_role_id, admin_role_id, footer_text, anon_name,
  anon_replies (bool), next_num (contor)
Ticketele deschise: cheia „m2v2_tickets" = { thread_id: {...date ticket...} }
"""

import asyncio
import datetime
import io
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import storage

# categoriile = tag-urile forumului (exact ca în poză)
CATEGORIES = ["Bug", "Problemă", "Propunere", "Reclamație", "Live"]

# culoarea embed-ului în funcție de categorie
CAT_COLORS = {
    "bug": 0xED4245,          # roșu
    "problemă": 0xFAA61A,     # portocaliu
    "problema": 0xFAA61A,
    "propunere": 0x3BA55D,    # verde
    "reclamație": 0xEB459E,   # roz
    "reclamatie": 0xEB459E,
    "live": 0x5865F2,         # albastru
}

# stările posibile + cum arată (emoji + text)
STATUSES = {
    "nou": "🟢 Nou",
    "preluat": "🟡 Preluat",
    "asteapta": "🟢 Așteaptă helper",
    "admin": "🔴 Pentru admin",
    "rezolvat": "✅ Rezolvat",
    "inchis": "⚫ Închis",
}

# emoji de stare pus în fața titlului firului, ca să se vadă starea în lista
# „FIRE DESCHISE" fără să intri în fir (ca în poză)
STATUS_EMOJI = {
    "nou": "🟢", "asteapta": "🟢", "preluat": "🟡",
    "admin": "🔴", "rezolvat": "✅", "inchis": "⚫",
}


def _thread_name(t):
    """Numele firului cu emoji de stare în față: «🟡 #128 titlu»."""
    emoji = STATUS_EMOJI.get(t.get("status", "nou"), "🟢")
    base = f"{emoji} #{t.get('num','?')} {t.get('title') or 'Ticket'}"
    return base[:100]


def _cfg(gid):
    return storage.get(gid, "m2v2", {}) or {}


def _set_cfg(gid, cfg):
    storage.set(gid, "m2v2", cfg)


def _tickets(gid):
    return storage.get(gid, "m2v2_tickets", {}) or {}


def _set_tickets(gid, d):
    storage.set(gid, "m2v2_tickets", d)


def _color_for(category):
    return discord.Color(CAT_COLORS.get((category or "").strip().lower(), 0x5865F2))


def _is_admin_member(member, cfg):
    """E admin? (permisiune Administrator/Gestionează server SAU rolul admin setat)."""
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return True
    admin = cfg.get("admin_role_id")
    rids = {str(r.id) for r in getattr(member, "roles", [])}
    return bool(admin and str(admin) in rids)


def _helper_ids(cfg):
    """Rolurile de helper (poți avea mai multe). Acceptă și formatul vechi
    (un singur rol „helper_role_id") ca să nu se strice nimic la trecere."""
    ids = list(cfg.get("helper_role_ids") or [])
    old = cfg.get("helper_role_id")
    if old and str(old) not in [str(x) for x in ids]:
        ids.append(old)
    return [str(x) for x in ids]


def _is_staff(member, cfg):
    """E helper sau admin? (adminii văd tot)."""
    if _is_admin_member(member, cfg):
        return True
    helpers = set(_helper_ids(cfg))
    rids = {str(r.id) for r in getattr(member, "roles", [])}
    return bool(helpers & rids)


# ---- DONAȚII: tickete separate, cu alt acces (helperii nu le văd) ----
DONATION_CAT = "Donații"


def _is_donation(t):
    """Ticketul e de donații? (după categorie, care începe cu «dona»)."""
    cat = t.get("category", "") if isinstance(t, dict) else (t or "")
    return str(cat).strip().lower().startswith("dona")


def _parse_md(t):
    """Scoate numărul de MD cerut: întâi din câmpul «md» (dacă site-ul îl trimite),
    altfel îl caută în titlu/descriere (ex: «100 MD»). None dacă nu găsește."""
    if not isinstance(t, dict):
        return None
    raw = t.get("md")
    if raw not in (None, "", 0, "0"):
        s = "".join(ch for ch in str(raw) if ch.isdigit())
        if s:
            return int(s)
    text = f"{t.get('title') or ''} {t.get('description') or ''}"
    m = re.search(r"(\d[\d.\s]*)\s*MD\b", text, re.IGNORECASE)
    if m:
        s = "".join(ch for ch in m.group(1) if ch.isdigit())
        if s:
            return int(s)
    return None


def _parse_eur(t):
    """Scoate suma în euro a donației: întâi din câmpul «eur», altfel din titlu/descriere
    (ex: «10.0 EUR» / «10€»). None dacă nu găsește."""
    if not isinstance(t, dict):
        return None
    raw = t.get("eur")
    if raw not in (None, "", 0, "0"):
        try:
            return round(float(str(raw).replace(",", ".").strip()), 2)
        except ValueError:
            m = re.search(r"\d+(?:[.,]\d+)?", str(raw))
            if m:
                return round(float(m.group(0).replace(",", ".")), 2)
    text = f"{t.get('title') or ''} {t.get('description') or ''}"
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:EUR|€|euro)", text, re.IGNORECASE)
    if m:
        return round(float(m.group(1).replace(",", ".")), 2)
    return None


def _donation_ids(cfg):
    return [str(x) for x in (cfg.get("donation_role_ids") or [])]


def _ticket_staff_ids(cfg, t):
    """Rolurile care au voie pe ACEST ticket: donații -> roluri donații; altfel helperi."""
    return _donation_ids(cfg) if _is_donation(t) else _helper_ids(cfg)


def _is_ticket_staff(member, cfg, t):
    """E din echipa care are voie pe ACEST ticket (ține cont de donații)?"""
    if _is_admin_member(member, cfg):
        return True
    ids = set(_ticket_staff_ids(cfg, t))
    rids = {str(r.id) for r in getattr(member, "roles", [])}
    return bool(ids & rids)


class ReplyModal(discord.ui.Modal, title="Răspuns către jucător"):
    """Modal pentru butonul «Răspunde» — răspunsul pleacă anonim ca «Suport»."""
    raspuns = discord.ui.TextInput(
        label="Mesajul tău (ajunge ca Suport)",
        style=discord.TextStyle.paragraph, max_length=1800, required=True)

    def __init__(self, cog, thread):
        super().__init__()
        self.cog = cog
        self.thread = thread

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._post_support_reply(self.thread, str(self.raspuns.value), interaction.user)
        await interaction.response.send_message("✅ Trimis.", ephemeral=True)


class AddMdModal(discord.ui.Modal, title="Adaugă MD în cont"):
    """Confirmare înainte de a băga MD pe site: suma + contul.
    Se deschide pre-completat cu valorile din ticket, dar le poți corecta."""
    def __init__(self, cog, thread, t, md_default, char_default):
        super().__init__()
        self.cog = cog
        self.thread = thread
        self.t = t
        self.md = discord.ui.TextInput(
            label="Câte MD adaugi?", placeholder="ex: 100",
            default=(str(md_default) if md_default else ""),
            max_length=12, required=True)
        self.caracter = discord.ui.TextInput(
            label="Caracter / cont (cui îi adaugi)",
            default=(char_default or ""), max_length=40, required=True)
        self.add_item(self.md)
        self.add_item(self.caracter)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._do_add_md(interaction, self.thread, self.t,
                                  str(self.md.value), str(self.caracter.value))


class TicketModal(discord.ui.Modal):
    """Modal de creare ticket (titlu, descriere, caracter, nivel/canal, hartă)."""
    def __init__(self, cog, category):
        super().__init__(title=f"Ticket nou · {category}")
        self.cog = cog
        self.category = category
        self.titlu = discord.ui.TextInput(label="Titlu / problema pe scurt", max_length=90)
        self.descriere = discord.ui.TextInput(
            label="Descriere", style=discord.TextStyle.paragraph, max_length=1500, required=False)
        self.caracter = discord.ui.TextInput(label="Caracter (nume în joc)", max_length=40, required=False)
        self.nivelcanal = discord.ui.TextInput(
            label="Nivel / Canal", placeholder="ex: 105 / CH1", max_length=40, required=False)
        self.harta = discord.ui.TextInput(label="Hartă", placeholder="ex: Temnita Maimutei", max_length=60, required=False)
        for it in (self.titlu, self.descriere, self.caracter, self.nivelcanal, self.harta):
            self.add_item(it)

    async def on_submit(self, interaction: discord.Interaction):
        nivel, canal = "", ""
        raw = str(self.nivelcanal.value).strip()
        if raw:
            parts = raw.replace("|", "/").split("/")
            nivel = parts[0].strip()
            canal = parts[1].strip() if len(parts) > 1 else ""
        data = {
            "title": str(self.titlu.value).strip(),
            "description": str(self.descriere.value).strip(),
            "character": str(self.caracter.value).strip(),
            "level": nivel, "channel": canal,
            "map": str(self.harta.value).strip(),
            "category": self.category,
        }
        thread = await self.cog._create_ticket(interaction.guild, data)
        if thread:
            await interaction.response.send_message(
                f"✅ Ticket creat: {thread.mention}", ephemeral=True)
        else:
            await interaction.response.send_message(
                "⚠️ N-am putut crea ticketul. Verifică dacă forumul e configurat "
                "(dashboard → Metin2 tickete v2 → Creează forumul).", ephemeral=True)


class Metin2TicketsV2(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session = None
        self._last_poll = {}
        self.poll_loop.start()

    async def cog_load(self):
        self.session = aiohttp.ClientSession()

    def cog_unload(self):
        self.poll_loop.cancel()
        if self.session:
            self.bot.loop.create_task(self.session.close())

    # ------------------------------------------------- API joc (ca la v1)
    def _headers(self, cfg):
        return {"Authorization": f"Bearer {cfg.get('api_token','')}",
                "Content-Type": "application/json"}

    async def _api_get(self, cfg, path):
        base = (cfg.get("api_base") or "").rstrip("/")
        if not base or self.session is None:
            return None
        try:
            async with self.session.get(base + path, headers=self._headers(cfg),
                                        timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    return None
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def _api_post(self, cfg, path, payload):
        return await self._api_post_base(cfg.get("api_base"), cfg.get("api_token"), path, payload)

    async def _api_post_base(self, base, token, path, payload):
        """POST către o bază + token date explicit (ex. endpoint-ul separat de MD)."""
        base = (base or "").rstrip("/")
        if not base or self.session is None:
            return False
        headers = {"Authorization": f"Bearer {token or ''}", "Content-Type": "application/json"}
        try:
            async with self.session.post(base + path, headers=headers, json=payload,
                                         timeout=aiohttp.ClientTimeout(total=15)) as r:
                return r.status < 300
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    def _thread_by_game_id(self, gid, game_id):
        """Găsește firul (thread_id, ticket) după id-ul ticketului din joc."""
        for tid, t in _tickets(gid).items():
            if str(t.get("game_id")) == str(game_id):
                return tid, t
        return None, None

    # ------------------------------------------------- bucla de sincronizare cu jocul
    @tasks.loop(seconds=10)
    async def poll_loop(self):
        for guild in list(self.bot.guilds):
            cfg = _cfg(guild.id)
            if not (cfg.get("enabled") and cfg.get("api_base") and cfg.get("api_token")):
                continue
            interval = max(5, int(cfg.get("poll_seconds", 10)))
            now = time.time()
            if now - self._last_poll.get(guild.id, 0) < interval:
                continue
            self._last_poll[guild.id] = now
            try:
                await self._sync_guild(guild, cfg)
            except Exception:
                continue

    async def _sync_guild(self, guild, cfg):
        # 1) tickete noi din joc -> creeaza fire în forum
        data = await self._api_get(cfg, "/tickets/pending")
        if data and isinstance(data.get("tickets"), list):
            for gt in data["tickets"]:
                # deja creat? (nu dublăm)
                tid, _ = self._thread_by_game_id(guild.id, gt.get("id"))
                if tid:
                    continue
                payload = {
                    "game_id": gt.get("id"),
                    "title": gt.get("title") or "Ticket",
                    "description": gt.get("description") or "",
                    "character": gt.get("character") or gt.get("player_name") or "",
                    "level": gt.get("level") or "",
                    "channel": gt.get("channel") or gt.get("game_channel") or "",
                    "map": gt.get("map") or "",
                    "category": gt.get("category") or "Problemă",
                    # câmpuri de DONAȚIE (pentru butonul „Adaugă X MD")
                    "md": gt.get("md"),
                    "eur": gt.get("eur"),
                    "method": gt.get("method"),
                    "site_ticket_id": gt.get("site_ticket_id") or gt.get("site_ticket"),
                    "payment_ref": gt.get("payment_ref") or gt.get("ref"),
                }
                thread = await self._create_ticket(guild, payload)
                if thread:
                    await self._api_post(cfg, f"/tickets/{gt.get('id')}/link",
                                         {"discord_thread_id": str(thread.id)})

        # 2) mesaje noi de la jucători -> le punem în fire
        msgs = await self._api_get(cfg, "/messages/pending")
        if msgs and isinstance(msgs.get("messages"), list):
            acked = []
            for m in msgs["messages"]:
                tid, t = self._thread_by_game_id(guild.id, m.get("ticket_id"))
                if not tid:
                    continue
                thread = guild.get_thread(int(tid))
                if thread is None:
                    try:
                        thread = await guild.fetch_channel(int(tid))
                    except discord.HTTPException:
                        continue
                name = m.get("sender_name") or t.get("character") or "Jucător"
                text = m.get("text") or ""
                try:
                    await thread.send(f"🎮 **{name} (din joc):** {text}",
                                      allowed_mentions=discord.AllowedMentions.none())
                    acked.append(m.get("id"))
                except discord.HTTPException:
                    pass
            if acked:
                await self._api_post(cfg, "/messages/ack", {"message_ids": acked})

    @poll_loop.before_loop
    async def _before_poll(self):
        await self.bot.wait_until_ready()

    @poll_loop.error
    async def _poll_err(self, exc):
        print(f"[metin2v2] poll_loop a crăpat: {exc!r}; repornesc.")
        self.poll_loop.restart()

    async def _do_add_md(self, interaction, thread, t, md_raw, char):
        """Bagă MD pe site după confirmarea din modal."""
        guild = thread.guild
        cfg = _cfg(guild.id)
        tickets = _tickets(guild.id)
        tid = str(thread.id)
        char = (char or "").strip()
        md_clean = "".join(ch for ch in (md_raw or "") if ch.isdigit())
        if not md_clean or int(md_clean) <= 0:
            return await interaction.response.send_message(
                "⚠️ Scrie un număr valid de MD (ex: 100).", ephemeral=True)
        md = int(md_clean)
        # endpoint-ul care BAGĂ MD în contul jucătorului (separat de API-ul de tickete).
        # Dacă nu e setat, cădem pe API-ul jocului (ca înainte).
        md_base = cfg.get("md_api_base") or cfg.get("api_base")
        md_token = cfg.get("md_api_token") or cfg.get("api_token")
        if not md_base:
            return await interaction.response.send_message(
                "⚠️ Nu e conectat API-ul pentru MD — pune adresa/token-ul în tab-ul Donații (acces separat).",
                ephemeral=True)
        # Happy Hour: jucătorul primește cu X% mai multe MD. Prețul/donația rămân pe
        # md-ul PLĂTIT (md); în joc intră md + bonusul.
        bonus_md = 0
        hh_pct = 0.0
        try:
            from cogs import donatii_revolut
            hh_active, hh_pct = donatii_revolut.happy_hour(guild.id)
            if hh_active and hh_pct > 0:
                bonus_md = int(round(md * hh_pct / 100.0))
        except Exception:
            bonus_md = 0
        total_md = md + bonus_md

        # RĂSPUNDEM ÎNTÂI (ephemeral — doar cel care apasă vede, nu umple tichetul)
        _preview = (f"{md} MD + {bonus_md} bonus = {total_md} MD" if bonus_md else f"{md} MD")
        await interaction.response.send_message(
            f"💰 Procesez **{_preview}** pentru **{char or 'cont'}**...", ephemeral=True)

        # Adăugăm MD în contul jucătorului prin endpoint-ul dedicat. Donația o
        # înregistrăm DOAR dacă MD-urile au intrat (nu rămâne donație fără MD și invers).
        ok = await self._api_post_base(md_base, md_token, f"/tickets/{t.get('game_id')}/add_md", {
            "md": total_md, "paid_md": md, "bonus_md": bonus_md,
            "character": char, "by": str(interaction.user.id),
            "site_ticket_id": t.get("site_ticket_id"), "payment_ref": t.get("payment_ref"),
        })
        if not ok:
            return await interaction.followup.send(
                "⚠️ N-am putut adăuga MD în joc (verifică API-ul jocului). "
                "Donația NU a fost înregistrată. Mai încearcă.", ephemeral=True)

        t["md"] = md            # md-ul plătit (pentru preț/donație)
        t["md_bonus"] = bonus_md
        t["md_given"] = total_md
        t["md_added"] = True
        if char:
            t["character"] = char

        # anunțăm jucătorul (în tichet + în joc ca «Suport») că i s-au adăugat MD
        if bonus_md:
            player_msg = (f"✅ Happy Hour! Cele **{md} MD** + **{bonus_md} MD** bonus "
                          f"({int(hh_pct)}%) = **{total_md} MD** au fost adăugate în contul tău"
                          f"{(' ' + char) if char else ''}. Mulțumim pentru donație! 💜")
        else:
            player_msg = (f"✅ Cele **{md} MD** au fost adăugate în contul tău"
                          f"{(' ' + char) if char else ''}. Mulțumim pentru donație! 💜")
        try:
            await thread.send(embed=discord.Embed(
                description=player_msg, color=discord.Color(0x2ECC71)))
        except discord.HTTPException:
            pass
        await self._send_to_game(guild, t, player_msg)

        # înregistrăm donația (la tine + pe pagina de donații) — pentru că MD-urile au intrat
        rev_line = ""
        if not t.get("revolut_entry_id"):
            try:
                from cogs import donatii_revolut
                # prețul vine din lista oficială MD->euro; dacă MD-ul nu e în listă,
                # cădem pe suma din ticket (câmpul «eur» sau din titlu)
                eur = donatii_revolut.price_for_md(guild.id, md) or _parse_eur(t)
                if eur:
                    method = t.get("method") or "Revolut"
                    note = t.get("payment_ref") or f"Ticket #{t.get('num')} · {char}".strip(" ·")
                    entry, sent = await donatii_revolut.record_donation(
                        guild.id, self.session, eur, method=method, note=note,
                        by=str(interaction.user), by_id=str(interaction.user.id))
                    t["revolut_entry_id"] = entry["id"]
                    if sent is True:
                        rev_line = f"\n💝 Donație înregistrată la tine **și** pe pagina de donații: **€{entry['amount']:.2f}** ({method})."
                    elif sent is False:
                        rev_line = (f"\n💝 Donația **€{entry['amount']:.2f}** e salvată la tine (apare în dashboard), dar "
                                    f"n-a ajuns pe pagina de donații — verifică adresa/token-ul din tab-ul «Donații Revolut».")
                    else:
                        rev_line = (f"\n💝 Donația **€{entry['amount']:.2f}** e salvată la tine (apare în dashboard). "
                                    f"Pagina de donații nu e conectată încă — pune API-ul în tab-ul «Donații Revolut».")
                else:
                    rev_line = (f"\n⚠️ MD adăugate, dar n-am găsit prețul pentru **{md} MD** în lista de prețuri — "
                                f"adaug donația manual cu `/revolut` sau pune prețul în dashboard.")
            except Exception:
                rev_line = "\n⚠️ MD adăugate, dar n-am putut înregistra donația (eroare internă)."

        tickets[tid] = t
        _set_tickets(guild.id, tickets)
        await self._update_embed(thread, t)  # butonul devine „✅ adăugate"
        md_txt = (f"{total_md} MD (**{md}** + **{bonus_md}** bonus Happy Hour {int(hh_pct)}%)"
                  if bonus_md else f"**{md} MD**")
        # status DOAR pentru cel care a apăsat (ephemeral) — nu mai apare în tichet
        await interaction.followup.send(
            f"✅ Am adăugat {md_txt} în contul **{char or '—'}**." + rev_line, ephemeral=True)

    def _payment_text(self, cfg, kind, fmt="plain"):
        """Textul cu detaliile de plată (euro = Revolut, lei = IBAN, PayPal). Valorile se
        schimbă din dashboard. fmt='discord' pune IBAN-ul într-un bloc de cod (buton de
        Copy pe telefon) și tag/email în cod inline; fmt='plain' = text curat pentru joc."""
        md = (fmt == "discord")
        ic = (lambda v: f"`{v}`") if md else (lambda v: v)          # cod inline
        tail = ("_După ce plătești, trimite dovada aici (nume cont + oră sau o captură)._"
                if md else "După ce plătești, trimite dovada aici (nume cont + oră sau o captură).")

        if kind == "inforev":
            tag = cfg.get("revolut_tag") or "@razvanajf5"
            name = cfg.get("iban_name") or "Stoica Razvan"
            head = "💶 **Plată prin Revolut (EUR)**" if md else "💶 Plată prin Revolut (EUR)"
            return "\n".join([head, f"Trimite către: {ic(tag)}", f"Titular cont: {name}", tail])

        if kind == "infopaypal":
            name = cfg.get("paypal_name") or cfg.get("iban_name") or "Stoica Razvan"
            email = cfg.get("paypal_email") or ""
            head = "🅿️ **Plată prin PayPal**" if md else "🅿️ Plată prin PayPal"
            lines = [head, f"Nume: {name}"]
            if email:
                lines.append(f"Email: {ic(email)}")
            lines.append(tail)
            return "\n".join(lines)

        # IBAN
        name = cfg.get("iban_name") or "Stoica Razvan"
        iban = cfg.get("iban") or "RO46REVO0000118406265445"
        head = "🏦 **Plată prin transfer bancar (LEI)**" if md else "🏦 Plată prin transfer bancar (LEI)"
        if md:
            # bloc de cod separat = pe telefon are buton de Copy și copiază doar IBAN-ul
            return "\n".join([head, f"Nume: {name}", "IBAN (apasă pe el ca să-l copiezi):",
                              f"```\n{iban}\n```", tail])
        return "\n".join([head, f"Nume: {name}", f"IBAN: {iban}", tail])

    async def _send_to_game(self, guild, t, text):
        """Trimite un răspuns în joc ca «Suport» (anonim), dacă ticketul vine din joc."""
        if not t or not t.get("game_id"):
            return
        cfg = _cfg(guild.id)
        if not (cfg.get("enabled") and cfg.get("api_base")):
            return
        anon = cfg.get("anon_name") or "Suport"
        await self._api_post(cfg, f"/tickets/{t['game_id']}/message", {
            "sender": "staff",
            "sender_name": anon,
            "text": text,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })

    async def _game_status(self, guild, t, status):
        """Trimite o schimbare de stare în joc (best-effort)."""
        if not t or not t.get("game_id"):
            return
        cfg = _cfg(guild.id)
        if not (cfg.get("enabled") and cfg.get("api_base")):
            return
        await self._api_post(cfg, f"/tickets/{t['game_id']}/status", {"status": status})

    # ------------------------------------------------- construire forum
    async def ensure_forum(self, guild, donation=False):
        """Creează (dacă nu există) forumul privat de tickete + tag-urile.
        donation=True -> forumul de DONAȚII (privat pe alte roluri, helperii nu-l văd).
        Întoarce canalul forum sau None dacă n-a reușit."""
        cfg = _cfg(guild.id)
        key = "donation_forum_id" if donation else "forum_id"
        fid = cfg.get(key)
        if fid:
            ch = guild.get_channel(int(fid))
            if isinstance(ch, discord.ForumChannel):
                # forum obișnuit făcut manual fără tag-uri -> îi punem categoriile
                if not donation and not ch.available_tags:
                    try:
                        await ch.edit(available_tags=[discord.ForumTag(name=n) for n in CATEGORIES])
                    except (discord.HTTPException, discord.Forbidden):
                        pass
                return ch
        # îl creăm: doar rolurile potrivite + admin îl văd
        if donation:
            role_ids = list(_donation_ids(cfg))
            fname, ftopic = "donatii", "Tickete de donații — acces separat."
        else:
            role_ids = list(_helper_ids(cfg))
            fname, ftopic = "tickete", "Fiecare ticket = un fir. Raspunsul scris aici pleaca in joc ca Suport."
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
        if cfg.get("admin_role_id"):
            role_ids.append(str(cfg["admin_role_id"]))
        for rid in role_ids:
            role = guild.get_role(int(rid)) if str(rid).isdigit() else None
            if role:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True,
                    create_public_threads=True)
        try:
            forum = await guild.create_forum(
                name=fname, overwrites=overwrites, topic=ftopic, reason="Metin2 tickete v2")
        except (discord.HTTPException, discord.Forbidden):
            return None
        if not donation:
            try:
                await forum.edit(available_tags=[discord.ForumTag(name=n) for n in CATEGORIES])
            except (discord.HTTPException, discord.Forbidden):
                pass
        cfg[key] = forum.id
        _set_cfg(guild.id, cfg)
        return forum

    # ------------------------------------------------- embed ticket
    def _build_embed(self, cfg, t):
        num = t.get("num", "?")
        cat = t.get("category", "—")
        e = discord.Embed(
            title=t.get("title") or "Ticket",
            description=t.get("description") or "",
            color=_color_for(cat))
        e.set_author(name=f"Ticket #{num}  ·  {cat}")
        e.add_field(name="Caracter", value=t.get("character") or "—", inline=True)
        e.add_field(name="Nivel", value=t.get("level") or "—", inline=True)
        e.add_field(name="Canal", value=t.get("channel") or "—", inline=True)
        e.add_field(name="Hartă", value=t.get("map") or "—", inline=True)
        e.add_field(name="Stare", value=STATUSES.get(t.get("status", "nou"), "🟢 Nou"), inline=True)
        claimed = t.get("claimed_by")
        e.add_field(name="Preluat de", value=(f"<@{claimed}>" if claimed else "—"), inline=True)
        footer = cfg.get("footer_text") or "Metin2 tickete v2"
        e.set_footer(text=footer)
        return e

    def _buttons(self, t=None):
        v = discord.ui.View(timeout=None)
        v.add_item(discord.ui.Button(label="Preiau", emoji="🙋", style=discord.ButtonStyle.success, custom_id="m2v2:preiau", row=0))
        v.add_item(discord.ui.Button(label="Răspunde", emoji="💬", style=discord.ButtonStyle.secondary, custom_id="m2v2:raspunde", row=0))
        v.add_item(discord.ui.Button(label="Teleport GM", emoji="🚀", style=discord.ButtonStyle.secondary, custom_id="m2v2:tpgm", row=0))
        v.add_item(discord.ui.Button(label="Pentru admin", emoji="⬆️", style=discord.ButtonStyle.secondary, custom_id="m2v2:admin", row=0))
        v.add_item(discord.ui.Button(label="Rezolvat", emoji="✅", style=discord.ButtonStyle.primary, custom_id="m2v2:rezolvat", row=0))
        # pe DONAȚII: buton care bagă MD-urile cerute (apare mereu pe donații)
        if t and _is_donation(t):
            md = _parse_md(t)
            if t.get("md_added"):
                lbl = f"{md} MD adăugate" if md else "MD adăugate"
                v.add_item(discord.ui.Button(label=lbl, emoji="✅",
                           style=discord.ButtonStyle.secondary, custom_id="m2v2:addmd",
                           disabled=True, row=1))
            else:
                lbl = f"Adaugă {md} MD" if md else "Adaugă MD"
                v.add_item(discord.ui.Button(label=lbl, emoji="💰",
                           style=discord.ButtonStyle.success, custom_id="m2v2:addmd", row=1))
        # pe DONAȚII: butoane cu detaliile de plată (euro = Revolut, lei = IBAN)
        if t and _is_donation(t):
            v.add_item(discord.ui.Button(label="Rev TAG", emoji="💶",
                       style=discord.ButtonStyle.secondary, custom_id="m2v2:inforev", row=2))
            v.add_item(discord.ui.Button(label="Info IBAN", emoji="🏦",
                       style=discord.ButtonStyle.secondary, custom_id="m2v2:infoiban", row=2))
            v.add_item(discord.ui.Button(label="PayPal", emoji="🅿️",
                       style=discord.ButtonStyle.secondary, custom_id="m2v2:infopaypal", row=2))
        return v

    # ------------------------------------------------- creare ticket
    async def _create_ticket(self, guild, data):
        cfg = _cfg(guild.id)
        # DONAȚII: dacă e ticket de donații -> forumul separat (helperii nu-l văd)
        is_don = _is_donation(data)
        forum = await self.ensure_forum(guild, donation=is_don)
        if forum is None:
            return None
        cfg = _cfg(guild.id)  # reluăm (ensure_forum poate fi salvat forum_id)
        num = int(cfg.get("next_num", 1))
        cfg["next_num"] = num + 1
        _set_cfg(guild.id, cfg)

        t = dict(data)
        t["num"] = num
        t["status"] = "nou"
        t["claimed_by"] = None
        t["created_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # tag-ul (categoria) — doar la forumul normal (donațiile n-au tag-uri)
        applied = []
        if not is_don:
            cat = (data.get("category") or "").strip().lower()
            for tag in forum.available_tags:
                if tag.name.strip().lower() == cat:
                    applied.append(tag)
                    break

        name = _thread_name(t)
        embed = self._build_embed(cfg, t)

        # ping: la donații -> rolurile de donații; altfel -> helperii.
        # merge și pe roluri ne-mentionabile dacă botul are permisiunea de a
        # menționa roluri (allowed_mentions de mai jos).
        ping = ""
        if cfg.get("notify_new", True):
            ping_ids = _donation_ids(cfg) if is_don else _helper_ids(cfg)
            ping = " ".join(f"<@&{rid}>" for rid in ping_ids)

        try:
            created = await forum.create_thread(
                name=name, content=(ping or None), embed=embed, view=self._buttons(t),
                applied_tags=applied or discord.utils.MISSING,
                allowed_mentions=discord.AllowedMentions(roles=True),
                reason="Ticket Metin2 v2")
            thread = created.thread
        except (discord.HTTPException, discord.Forbidden):
            return None

        tickets = _tickets(guild.id)
        t["message_id"] = created.message.id
        tickets[str(thread.id)] = t
        _set_tickets(guild.id, tickets)

        # opțional: anunț și într-un canal separat (ex. #chat-echipa), cu link
        ann_id = cfg.get("announce_channel_id")
        if cfg.get("notify_new", True) and ann_id:
            ann = guild.get_channel(int(ann_id))
            if ann is not None:
                try:
                    await ann.send(
                        f"🎫 **Ticket nou #{num}** · {t.get('category','')} — "
                        f"{t.get('title','')}\n{thread.mention} {ping}".strip(),
                        allowed_mentions=discord.AllowedMentions(roles=True))
                except discord.HTTPException:
                    pass
        return thread

    async def _update_embed(self, thread, t):
        """Reconstruiește embed-ul ticketului (primul mesaj din fir)."""
        try:
            msg = await thread.fetch_message(int(t["message_id"]))
            await msg.edit(embed=self._build_embed(_cfg(thread.guild.id), t), view=self._buttons(t))
        except (discord.HTTPException, KeyError, TypeError):
            pass

    def _rename_later(self, thread, t):
        """Redenumește firul cu emoji-ul de stare ÎN FUNDAL. Discord limitează
        redenumirile (~2/10min) și, la limită, așteaptă — de aceea o facem separat,
        ca să NU blocheze răspunsul la buton (altfel apare «nu a răspuns la timp»)."""
        async def _do():
            try:
                new_name = _thread_name(t)
                if getattr(thread, "name", None) and thread.name != new_name:
                    await thread.edit(name=new_name)
            except (discord.HTTPException, AttributeError):
                pass
        asyncio.create_task(_do())

    async def _game_note(self, thread):
        """Notița mică de sub mesaj: „trimis în joc ca Suport" (ca în poză).
        Numele helperului RĂMÂNE vizibil pe Discord; doar jucătorul (din joc)
        n-ar vedea numele — ar vedea «Suport»."""
        cfg = _cfg(thread.guild.id)
        anon = cfg.get("anon_name") or "Suport"
        try:
            await thread.send(f"-# ↳ trimis în joc ca „{anon}” · jucătorul nu vede numele tău")
        except discord.HTTPException:
            pass

    async def _post_support_reply(self, thread, text, author):
        """Răspuns trimis prin butonul «Răspunde»: apare cu numele helperului
        (ca pe Discord echipa vede cine a răspuns) + notița «trimis în joc»."""
        cfg = _cfg(thread.guild.id)
        tickets = _tickets(thread.guild.id)
        t = tickets.get(str(thread.id))
        e = discord.Embed(description=text, color=discord.Color(0x3BA55D))
        e.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        try:
            await thread.send(embed=e)
        except discord.HTTPException:
            pass
        # notița „trimis în joc" doar o dată pe fir
        if cfg.get("game_note", True) and t and not t.get("note_shown"):
            await self._game_note(thread)
            t["note_shown"] = True
            tickets[str(thread.id)] = t
            _set_tickets(thread.guild.id, tickets)
        await self._send_to_game(thread.guild, t, text)

    async def _send_transcript(self, guild, thread, t, closer):
        """La închidere: strânge toată conversația din fir și o salvează în
        canalul de loguri (ex. «pentru-admin») — rezumat + fișier .txt, ca să
        rămână dovada chiar dacă firul se arhivează sau se șterge."""
        cfg = _cfg(guild.id)
        log_id = cfg.get("log_channel_id")
        if not log_id:
            return  # nu e setat canal de loguri -> sărim
        log_ch = guild.get_channel(int(log_id))
        if log_ch is None:
            return

        num = t.get("num", "?")
        # adunăm mesajele firului, în ordine
        lines = []
        count = 0
        try:
            async for m in thread.history(limit=1000, oldest_first=True):
                ts = m.created_at.strftime("%d.%m %H:%M")
                body = m.content or ""
                if not body and m.embeds:
                    e0 = m.embeds[0]
                    parts = [p for p in (getattr(e0.author, "name", None),
                                         e0.title, e0.description) if p]
                    body = " | ".join(parts)
                if m.attachments:
                    body += " " + " ".join(a.url for a in m.attachments)
                author = "BOT" if m.author.bot else m.author.display_name
                lines.append(f"[{ts}] {author}: {body}".rstrip())
                count += 1
        except discord.HTTPException:
            pass

        header = (
            f"TRANSCRIPT TICKET #{num}\n"
            f"Titlu: {t.get('title','')}\n"
            f"Categorie: {t.get('category','—')}\n"
            f"Caracter: {t.get('character') or '—'} | Nivel: {t.get('level') or '—'} "
            f"| Canal: {t.get('channel') or '—'} | Harta: {t.get('map') or '—'}\n"
            f"Preluat de: {('@'+str(guild.get_member(int(t['claimed_by'])).display_name)) if t.get('claimed_by') and guild.get_member(int(t['claimed_by'])) else (t.get('claimed_by') or '—')}\n"
            f"Inchis de: {closer.display_name} la {datetime.datetime.now().strftime('%d.%m.%Y %H:%M')}\n"
            f"Mesaje: {count}\n"
            + "-" * 50 + "\n"
        )
        full = header + "\n".join(lines) + "\n"
        buf = io.BytesIO(full.encode("utf-8"))
        fname = f"ticket-{num}-transcript.txt"

        summary = discord.Embed(
            title=f"📄 Transcript ticket #{num}",
            description=t.get("title", ""),
            color=discord.Color(0x5865F2),
            timestamp=datetime.datetime.now(datetime.timezone.utc))
        summary.add_field(name="Categorie", value=t.get("category", "—"), inline=True)
        summary.add_field(name="Caracter", value=t.get("character") or "—", inline=True)
        summary.add_field(name="Mesaje", value=str(count), inline=True)
        claimed = t.get("claimed_by")
        summary.add_field(name="Preluat de", value=(f"<@{claimed}>" if claimed else "—"), inline=True)
        summary.add_field(name="Închis de", value=closer.mention, inline=True)
        summary.set_footer(text=cfg.get("footer_text") or "Metin2 tickete v2")
        try:
            await log_ch.send(embed=summary, file=discord.File(buf, filename=fname),
                              allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    def _delete_thread_later(self, thread, delay=10):
        """Șterge firul după câteva secunde (după ce transcriptul a fost salvat)."""
        async def _do():
            await asyncio.sleep(delay)
            try:
                await thread.delete(reason="Ticket Metin2 v2 rezolvat")
            except (discord.HTTPException, AttributeError):
                pass
        asyncio.create_task(_do())

    # ------------------------------------------------- butoane
    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component:
            return
        cid = (interaction.data or {}).get("custom_id", "")
        if not cid.startswith("m2v2:"):
            return
        action = cid.split(":", 1)[1]
        guild = interaction.guild
        if guild is None:
            return
        cfg = _cfg(guild.id)
        tickets = _tickets(guild.id)
        tid = str(interaction.channel_id)
        t = tickets.get(tid)
        if t is None:
            return await interaction.response.send_message(
                "Firul ăsta nu mai e legat de un ticket.", ephemeral=True)
        # acces în funcție de tip (donațiile -> doar rolurile de donații + admini)
        if not _is_ticket_staff(interaction.user, cfg, t):
            return await interaction.response.send_message(
                "Nu ai acces la acest ticket.", ephemeral=True)

        if action == "raspunde":
            claimer = t.get("claimed_by")
            allowed = {str(x) for x in (t.get("allowed_ids") or [])}
            if claimer:
                allowed.add(str(claimer))
            if claimer and not _is_admin_member(interaction.user, cfg) \
                    and str(interaction.user.id) not in allowed:
                return await interaction.response.send_message(
                    f"🔒 Ticketul e preluat de <@{claimer}>. Doar el sau un admin poate "
                    f"răspunde. Roagă-l să te menționeze dacă e nevoie de tine.",
                    ephemeral=True)
            return await interaction.response.send_modal(ReplyModal(self, interaction.channel))

        if action == "addmd":
            if not _is_donation(t):
                return await interaction.response.send_message(
                    "Butonul ăsta merge doar pe ticketele de donații.", ephemeral=True)
            if t.get("md_added"):
                return await interaction.response.send_message(
                    "MD-urile au fost deja adăugate pentru acest ticket.", ephemeral=True)
            # deschidem un mic formular de confirmare (sumă + cont), pre-completat
            md_def = _parse_md(t)
            char_def = t.get("character") or ""
            return await interaction.response.send_modal(
                AddMdModal(self, interaction.channel, t, md_def, char_def))

        if action in ("inforev", "infoiban", "infopaypal"):
            if not _is_donation(t):
                return await interaction.response.send_message(
                    "Butonul ăsta merge doar pe ticketele de donații.", ephemeral=True)
            # RĂSPUNDEM ÎNTÂI (ca să nu apară «nu a răspuns la timp»)
            await interaction.response.send_message(
                "✅ Am trimis detaliile de plată în tichet (și jucătorului în joc).",
                ephemeral=True)
            # pe Discord: mesaj normal cu bloc de cod (buton de Copy pe telefon)
            await interaction.channel.send(self._payment_text(cfg, action, fmt="discord"))
            # în joc: text simplu, fără backticks
            await self._send_to_game(guild, t, self._payment_text(cfg, action, fmt="plain"))
            return

        if action == "preiau":
            if t.get("claimed_by") and str(t["claimed_by"]) != str(interaction.user.id):
                return await interaction.response.send_message(
                    f"Ticketul e deja preluat de <@{t['claimed_by']}>.", ephemeral=True)
            # RĂSPUNDEM ÎNTÂI (ca să nu apară «nu a răspuns la timp»)
            await interaction.response.send_message(
                f"🙋 {interaction.user.mention} a preluat ticketul. De acum doar el "
                f"(sau un admin) poate răspunde. Ca să aducă pe altcineva, îl menționează aici.")
            t["claimed_by"] = str(interaction.user.id)
            t["allowed_ids"] = [str(interaction.user.id)]  # doar el poate scrie
            t["status"] = "preluat"
            tickets[tid] = t
            _set_tickets(guild.id, tickets)
            await self._update_embed(interaction.channel, t)
            self._rename_later(interaction.channel, t)
            await self._game_status(guild, t, "preluat")
            return

        if action == "tpgm":
            await interaction.response.send_message(
                f"🚀 {interaction.user.mention} a cerut **teleport GM** pentru "
                f"**{t.get('character') or 'jucător'}** ({t.get('map') or '—'} · {t.get('channel') or '—'}).")
            if t.get("game_id"):
                await self._api_post(cfg, f"/tickets/{t['game_id']}/action",
                                     {"action": "teleport_gm", "by": str(interaction.user.id)})
            return

        if action == "admin":
            ping = f"<@&{cfg['admin_role_id']}>" if cfg.get("admin_role_id") else "**admini**"
            await interaction.response.send_message(
                f"⬆️ Trimis către {ping} de {interaction.user.mention}.",
                allowed_mentions=discord.AllowedMentions(roles=True))
            t["status"] = "admin"
            tickets[tid] = t
            _set_tickets(guild.id, tickets)
            await self._update_embed(interaction.channel, t)
            self._rename_later(interaction.channel, t)
            await self._game_status(guild, t, "admin")
            return

        if action == "rezolvat":
            note = " Am salvat transcriptul." if cfg.get("log_channel_id") else ""
            delay = max(0, int(cfg.get("delete_seconds", 10)))
            when = "imediat" if delay == 0 else f"în {delay}s"
            await interaction.response.send_message(
                f"✅ Ticket **rezolvat** de {interaction.user.mention}.{note} Firul se șterge {when}.")
            t["status"] = "rezolvat"
            tickets[tid] = t
            _set_tickets(guild.id, tickets)
            await self._update_embed(interaction.channel, t)
            # salvăm transcriptul ÎNAINTE să ștergem
            try:
                await self._send_transcript(guild, interaction.channel, t, interaction.user)
            except Exception:
                pass
            await self._game_status(guild, t, "resolved")
            tickets2 = _tickets(guild.id)
            tickets2.pop(tid, None)
            _set_tickets(guild.id, tickets2)
            self._delete_thread_later(interaction.channel, delay)
            return

        if action == "inchide":
            note = " Am salvat transcriptul." if cfg.get("log_channel_id") else ""
            await interaction.response.send_message(
                f"🔒 Ticket închis de {interaction.user.mention}.{note} Firul se arhivează.")
            t["status"] = "inchis"
            tickets[tid] = t
            _set_tickets(guild.id, tickets)
            await self._update_embed(interaction.channel, t)
            # salvăm transcriptul ÎNAINTE să arhivăm (ca să prindem tot istoricul)
            try:
                await self._send_transcript(guild, interaction.channel, t, interaction.user)
            except Exception:
                pass
            await self._game_status(guild, t, "closed")
            self._rename_later(interaction.channel, t)
            try:
                await interaction.channel.edit(archived=True, locked=True)
            except discord.HTTPException:
                pass
            return

    # ---------------------- staff scrie în fir: blocaj pe cel care a preluat
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        tickets = _tickets(message.guild.id)
        t = tickets.get(str(message.channel.id))
        if t is None:
            return
        cfg = _cfg(message.guild.id)
        if not cfg.get("enabled"):
            return
        if not _is_ticket_staff(message.author, cfg, t):
            return

        claimer = t.get("claimed_by")
        is_admin = _is_admin_member(message.author, cfg)
        allowed = {str(x) for x in (t.get("allowed_ids") or [])}
        if claimer:
            allowed.add(str(claimer))

        # cine are voie să scrie:
        #  - dacă ticketul NU e preluat încă -> oricine din echipă
        #  - dacă e preluat -> doar cel care l-a preluat, adminii, și cei tăgați
        author_ok = (not claimer) or is_admin or (str(message.author.id) in allowed)

        if not author_ok:
            # alt helper care nu e pe ticket -> îi ștergem mesajul și îl anunțăm
            try:
                await message.delete()
            except (discord.Forbidden, discord.NotFound):
                pass
            try:
                await message.channel.send(
                    f"🔒 Ticketul e preluat de <@{claimer}>. Doar el (sau un admin) poate "
                    f"răspunde. Dacă e nevoie de tine, roagă-l să te menționeze aici.",
                    delete_after=8,
                    allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass
            return

        # autor permis: dacă a dat tag altor helperi -> le dăm și lor dreptul
        if claimer:
            newly = []
            for uid in getattr(message, "raw_mentions", []):
                if str(uid) == str(claimer) or str(uid) in allowed:
                    continue
                m = message.guild.get_member(uid)
                if m and _is_staff(m, cfg):
                    newly.append(str(uid))
            if newly:
                al = list(t.get("allowed_ids") or [])
                for x in newly:
                    if x not in al:
                        al.append(x)
                t["allowed_ids"] = al
                tickets[str(message.channel.id)] = t
                _set_tickets(message.guild.id, tickets)
                try:
                    await message.channel.send(
                        "✅ " + ", ".join(f"<@{x}>" for x in newly)
                        + " au voie să scrie acum pe acest ticket.",
                        allowed_mentions=discord.AllowedMentions(users=True))
                except discord.HTTPException:
                    pass

        if message.content.strip():
            # notița „trimis în joc ca Suport" — DOAR o dată pe fir, nu la fiecare mesaj
            if cfg.get("game_note", True) and not t.get("note_shown"):
                await self._game_note(message.channel)
                t["note_shown"] = True
                tickets[str(message.channel.id)] = t
                _set_tickets(message.guild.id, tickets)
            # trimitem efectiv în joc ca «Suport» (dacă ticketul vine din joc)
            await self._send_to_game(message.guild, t, message.content)

    # ------------------------------------------------- comenzi
    group = app_commands.Group(name="ticket", description="Metin2 tickete v2")

    @group.command(name="nou", description="Deschide un ticket nou (forum)")
    @app_commands.describe(categorie="Categoria ticketului")
    @app_commands.choices(categorie=[
        app_commands.Choice(name=c, value=c) for c in (CATEGORIES + [DONATION_CAT])])
    async def nou(self, interaction, categorie: app_commands.Choice[str]):
        cfg = _cfg(interaction.guild_id)
        # pt. donații lăsăm doar echipa de donații (sau admini); altfel helperii
        if _is_donation(categorie.value):
            ok = _is_admin_member(interaction.user, cfg) or bool(
                set(_donation_ids(cfg)) & {str(r.id) for r in interaction.user.roles})
        else:
            ok = _is_staff(interaction.user, cfg)
        if not ok:
            return await interaction.response.send_message(
                "Nu ai acces să deschizi acest tip de ticket.", ephemeral=True)
        await interaction.response.send_modal(TicketModal(self, categorie.value))


async def setup(bot: commands.Bot):
    await bot.add_cog(Metin2TicketsV2(bot))
