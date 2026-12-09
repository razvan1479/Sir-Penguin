# /revolut — contract API (ce trimite botul spre site)

Un SINGUR endpoint primește POST-uri JSON. Câmpul `action` spune ce să facă:
`add` (adaugă o încasare) sau `delete` (o scoate). Răspunde cu orice cod 2xx = ok.

```
POST <adresa_api>                 (ex: https://velon.to/api/incasari)
Authorization: Bearer <token>     (dacă ai setat token în dashboard)
Content-Type: application/json
```

## Adăugare (comanda /revolut <sumă>)
```json
{
  "action": "add",
  "id": "a1b2c3d4e5f6",       // id unic generat de bot — SALVEAZĂ-L pe rând!
  "method": "Revolut",
  "amount": 10.00,            // suma scrisă (brut), euro
  "net": 10.00,              // net = amount - comision% (implicit 0 -> net = amount)
  "commission_pct": 0,
  "note": "VLN5GRWC",      // referinta optionala din comanda (gol daca n-ai pus) -> coloana „Referinta"
  "by": "w1.ideal",
  "created_at": "2026-12-09T17:00:00+00:00"
}
```
Pe site salvezi rândul în pagina „Încasări din donații" (metoda „Revolut") și ții minte `id`-ul.

## Ștergere (comanda /revolut_scoate sau ✕ din dashboard)
```json
{ "action": "delete", "id": "a1b2c3d4e5f6", "method": "Revolut" }
```
Ștergi de pe site rândul cu acel `id`. Dacă nu-l găsești, întoarce tot 2xx (nimic de făcut).

## Important
- **Păstrează `id`-ul** la adăugare — fără el nu poți șterge rândul corect mai târziu.
- La `delete`, botul a scos deja încasarea din evidența lui; tu doar o scoți de pe site.
- Botul NU retrimite automat încasările vechi (cele dinainte de a pune API-ul). Dacă vrei sincronizare la pornire, spune-mi și adaug.
