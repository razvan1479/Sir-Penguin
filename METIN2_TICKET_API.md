# Metin2 ⇆ Discord — Specificație API pentru puntea de tickete

Tu (Metin2) implementezi endpoint-urile de mai jos. Botul le apelează periodic
ca să sincronizeze ticketele cu Discord. Botul NU ține baza de date — tu ești
sursa de adevăr; botul doar oglindește pe Discord.

---

## Autentificare

Fiecare cerere de la bot trimite un header:

```
Authorization: Bearer <TOKEN>
```

`<TOKEN>` = un secret pe care îl alegi tu (ex. un șir lung random). Îl pui și în
`.env`-ul botului (`METIN2_API_TOKEN=...`). Dacă tokenul nu se potrivește,
răspunzi cu `401`.

Base URL: tu îmi dai adresa (ex. `https://jocultau.ro/api` sau `http://IP:PORT/api`).
O pun în `.env` ca `METIN2_API_BASE`.

Toate răspunsurile sunt **JSON**. Datele/orele în format ISO 8601 UTC
(ex. `2026-08-21T14:30:00Z`).

---

## 1. Tickete noi (botul citește)

Botul întreabă periodic ce tickete au fost create în joc și încă n-au fost puse
pe Discord.

```
GET /tickets/pending
```

Răspuns:
```json
{
  "tickets": [
    {
      "id": 123,
      "player_name": "Razvan",
      "player_id": "acc_4571",
      "title": "Nu pot intra pe cont",
      "description": "Îmi zice parolă greșită deși e corectă.",
      "category": "Account Issues",
      "status": "open",
      "created_at": "2026-08-21T14:30:00Z"
    }
  ]
}
```

- Întorci doar ticketele care **nu au încă `discord_channel_id`** (adică n-au fost
  încă preluate de bot). Cum știe botul că le-a preluat → vezi punctul 2.
- Dacă nu e niciunul nou: `{"tickets": []}`.

## 2. Confirmare că botul a creat ticketul pe Discord (botul scrie)

După ce botul creează canalul/mesajul pe Discord, îți trimite ID-ul lui, ca să
nu-ți mai trimită acel ticket ca „pending" din nou.

```
POST /tickets/{id}/link
```
Body:
```json
{ "discord_channel_id": "1122334455667788" }
```
Tu salvezi `discord_channel_id` la ticketul respectiv. Răspuns: `{"ok": true}`.

---

## 3. Mesaje noi de la jucători (botul citește)

Botul întreabă periodic ce mesaje noi au scris jucătorii în joc, ca să le pună
în ticketul de Discord.

```
GET /messages/pending
```
Răspuns:
```json
{
  "messages": [
    {
      "id": 9001,
      "ticket_id": 123,
      "sender": "player",
      "sender_name": "Razvan",
      "text": "Am încercat și de pe alt PC, la fel.",
      "image_url": null,
      "created_at": "2026-08-21T14:40:00Z"
    }
  ]
}
```

- `sender` e mereu `"player"` aici (mesajele de la staff le trimite botul, vezi
  punctul 4).
- `image_url` = link direct la imagine (sau `null`). Dacă jucătorul atașează
  imagini, tu le găzduiești și pui link-ul aici.
- Întorci doar mesajele **nepreluate încă** de bot.

## 4. Confirmare mesaje preluate (botul scrie)

După ce botul a pus mesajele pe Discord, îți spune care le-a preluat, ca să nu
ți le mai trimită.

```
POST /messages/ack
```
Body:
```json
{ "message_ids": [9001, 9002] }
```
Tu marchezi acele mesaje ca „trimise pe Discord". Răspuns: `{"ok": true}`.

---

## 5. Răspuns de la staff (din Discord → joc) (botul scrie)

Când staff-ul scrie în ticketul de Discord, botul îți trimite mesajul, ca să
apară în joc.

```
POST /tickets/{id}/message
```
Body:
```json
{
  "sender": "staff",
  "sender_name": "iDeaL",
  "text": "Ți-am resetat parola, încearcă acum.",
  "image_url": null,
  "created_at": "2026-08-21T14:45:00Z"
}
```
Tu salvezi mesajul în `ticket_message` cu `sender = staff` și îl arăți
jucătorului în joc. Răspuns: `{"ok": true}`.

---

## 6. Schimbare status (din Discord → joc) (botul scrie)

Când staff-ul închide/marchează ticketul pe Discord (ex. „rezolvat"), botul îți
spune.

```
POST /tickets/{id}/status
```
Body:
```json
{ "status": "resolved" }
```
Statusuri: `"open"`, `"in_progress"`, `"resolved"`. Răspuns: `{"ok": true}`.

*(Opțional, invers: dacă vrei ca și jocul să poată schimba statusul și botul
să-l reflecte pe Discord, îl întorci în `GET /tickets/pending` sau facem un
`GET /tickets/updated`. Îți zic când ajungem acolo.)*

---

## 7. Categorii (botul citește, opțional)

Ca botul să știe ce categorii există (pentru afișare/filtrare):

```
GET /categories
```
Răspuns:
```json
{ "categories": ["Account Issues", "Bug Reports", "Payment", "Other"] }
```

---

## Structura de date pe care o ții tu (recomandare)

**ticket_category**
- `id`, `name`

**ticket**
- `id`, `player_name`, `player_id`, `title`, `description`,
  `category` (sau `category_id`), `status` (open/in_progress/resolved),
  `discord_channel_id` (gol până îl preia botul), `created_at`

**ticket_message**
- `id`, `ticket_id`, `sender` (player/staff), `sender_name`, `text`,
  `image_url` (poate fi gol), `created_at`,
  `sent_to_discord` (bool — ca să știi ce a preluat botul)

---

## Rezumat flux

1. Jucător deschide ticket în joc → tu îl salvezi (fără `discord_channel_id`).
2. Botul cheamă `GET /tickets/pending` (la câteva secunde) → vede ticketul nou →
   creează canalul pe Discord → `POST /tickets/{id}/link` cu channel_id.
3. Jucător scrie în joc → tu salvezi mesaj (player, `sent_to_discord=false`).
4. Botul cheamă `GET /messages/pending` → pune mesajele pe Discord →
   `POST /messages/ack` cu id-urile.
5. Staff scrie pe Discord → botul cheamă `POST /tickets/{id}/message` (staff) →
   tu îl arăți în joc.
6. Staff închide pe Discord → botul cheamă `POST /tickets/{id}/status`.

Atât. Șase rute simple (4 pe care le citește botul, restul le scrie). Când le ai
gata (sau chiar și doar câteva), îmi zici base URL-ul și tokenul, și construiesc
partea de bot să se potrivească exact.

---

# Metin2 tickete v2 (forum) — completări la API

v2 folosește **exact același API** ca mai sus (aceleași rute, același Bearer token),
cu două diferențe mici. Dacă v1 merge deja, v2 merge cu aproape nicio schimbare.

## 1) Câmpuri în plus la ticket (`GET /tickets/pending`)

Pe lângă `id`, `title`, `description`, `category`, trimite și (toate opționale):

```json
{
  "tickets": [
    {
      "id": "128",
      "title": "Ma blochez in Temnita Maimutei, etajul 2",
      "description": "Dupa ce omor seful de la etajul 2 ...",
      "category": "Problema",
      "character": "NumeCaracter",   // numele caracterului din joc
      "level": "105",                // nivelul
      "channel": "CH1",              // canalul din joc (CHx)
      "map": "Temnita Maimutei"      // harta
    }
  ]
}
```

- `category` trebuie să fie una din: `Bug`, `Problema`, `Propunere`, `Reclamatie`, `Live`
  (devine tag-ul firului; dacă nu se potrivește, firul se creează fără tag).
- Dacă nu ai `character`, poți trimite `player_name` — botul îl folosește ca nume.
- Câmpurile lipsă apar ca „—" în embed.

La legare, v2 trimite `POST /tickets/{id}/link` cu `{"discord_thread_id": "..."}`
(în loc de `discord_channel_id`), pentru că fiecare ticket e un **fir**, nu un canal.

## 2) Răspunsurile echipei pleacă ANONIM

Când staff-ul răspunde, botul cheamă `POST /tickets/{id}/message` ca înainte, dar
`sender_name` e mereu numele anonim setat în dashboard (implicit `Suport`) — nu
numele helperului. Jucătorul vede „Suport", nu pe „Alex".

```json
{ "sender": "staff", "sender_name": "Suport", "text": "...", "created_at": "..." }
```

## 3) Stări trimise în joc (`POST /tickets/{id}/status`)

Butoanele trimit: `preluat` (Preiau), `admin` (Pentru admin), `resolved` (Rezolvat),
`closed` (Închide). Tratează-le cum vrei (sau ignoră-le pe cele care nu-ți trebuie).

## 4) Teleport GM (rută nouă, opțională)

Butonul „Teleport GM" cheamă:

```
POST /tickets/{id}/action
{ "action": "teleport_gm", "by": "<discord_user_id>" }
```

Dacă n-o implementezi, butonul doar anunță în fir pe Discord (nu strică nimic).

Mesajele jucătorului din joc vin tot prin `GET /messages/pending` + `POST /messages/ack`,
exact ca la v1.

---

## Donații — buton „Adaugă X MD" (v2)

Un ticket de donație (categoria „Donații") poate avea, pe lângă câmpurile normale,
și câmpuri de donație în `GET /tickets/pending`:

```json
{
  "id": "12",
  "category": "Donații",
  "title": "[Site] Reîncărcare cont — 50 MD",
  "description": "...",
  "character": "ionut26",
  "md": 50,                      // câte MD/monede a cerut -> apare pe buton „Adaugă 50 MD"
  "eur": 5.0,                    // opțional
  "method": "Revolut",          // opțional
  "site_ticket_id": "3",        // opțional (ex. velon.to/support/3)
  "payment_ref": "rev-1-..."    // opțional
}
```

Când echipa apasă butonul **„💰 Adaugă X MD"**, botul trimite:

```
POST /tickets/{id}/add_md
{ "md": 50, "character": "ionut26", "by": "<discord_user_id>",
  "site_ticket_id": "3", "payment_ref": "rev-1-..." }
```

Pe partea ta (site/joc): creditezi contul cu `md` monede și întorci **2xx**.
După 2xx, botul marchează butonul ca „✅ 50 MD adăugate" (ca să nu se dea de două ori).
Dacă nu întorci 2xx, butonul rămâne activ ca să se poată reîncerca.
