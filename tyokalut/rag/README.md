# Paikallinen RAG-haku hakemusarkistoon

Kun teet uutta hakemusta tai valmistaudut haastatteluun, Claude Code voi hakea vastauksia omasta arkistostasi
merkityksen perusteella, ei vain sanahaulla. Kaikki ajetaan omalla koneella: upotukset lasketaan Ollamalla, ja indeksi
on yksi SQLite-tiedosto.

## Osat

| Tiedosto | Tehtävä |
|---|---|
| `indeksoi.py` | Poimii tekstin (pdf, docx, odt, txt, md), pilkkoo sen noin 800 merkin paloiksi 100 merkin limityksellä, liittää metatiedot ja laskee upotukset. Uudelleenajo käsittelee vain muuttuneet tiedostot. |
| `hae.py` | Hybridihaku: vektorihaku (bge-m3) + sanahaku (FTS5, BM25; pitkistä sanoista etuliitehaku vartalolla suomen taivutuksen takia). Tulokset yhdistetään RRF:llä (sanahaun paino 0,5) ja palautetaan asiakirjoittain. Alkuperäiset asiakirjat painottuvat repon yhteenvetojen edelle (`TYYPPIKERTOIMET`), ja lähes samat palat (kosini > 0,93, sama tarina monessa CV:ssä) näytetään vain kerran. Suodattimet: `--tyyppi`, `--tyonantaja`, `--haastattelu`. |
| `arvioi.py` | Laadun mittaus testikysymyksillä: hit@5 ja MRR@10 kolmella tavalla (sana, vektori, hybridi). |
| `mcp_palvelin.py` | MCP-palvelin (stdio) Claude Codelle: työkalut `hae_arkistosta(kysymys, tyyppi, tyonantaja, vain_haastatteluun_johtaneet, k)` ja `listaa_lahteet()`. |

**Metatiedot jokaiselle asiakirjalle:** työnantaja ja rooli (kansiorakenteesta `<työnantaja>/<rooli>/`), asiakirjan
tyyppi (cv, hakemus, ilmoitus, haastattelu, tehtava, luonnos, retro, valmistelu …) ja lopputulos `hakemukset.md`:n
taulukosta (tila ja pääsikö haastatteluun). Niillä haun voi rajata, esim. "vain hakemukset, jotka johtivat haastatteluun".

## Käyttöönotto

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh     # uv omaan kotikansioon, ei ylläpitäjän oikeuksia
ollama pull bge-m3                                  # monikielinen upotusmalli (suomi + englanti)
```

Tee asetustiedosto `private/rag/asetukset.toml` (ei Gittiin):

```toml
[lahteet]
kansiot = ["/polku/Job Applications", "/polku/PAI/alueet/tyo-ura"]
tiedostotyypit = ["pdf", "docx", "odt", "txt", "md"]
ohita = ["*.png", "*.zip", ".DS_Store"]
lopputulokset = "/polku/PAI/alueet/tyo-ura/tyonhaku/hakemukset.md"

[indeksi]
tietokanta = "/polku/PAI/private/rag/arkisto.db"
palan_pituus = 800
limitys = 100
raportti = "/polku/PAI/private/rag/indeksointiraportti.md"

[upotukset]
osoite = "http://localhost:11434"
malli = "bge-m3"

[aliakset]   # kansion nimi -> työnantaja hakemukset.md:ssä
"Migri" = "Maahanmuuttovirasto"
```

Aja:

```bash
uv run indeksoi.py --asetukset /polku/PAI/private/rag/asetukset.toml
```

`--vain 5` käsittelee vain viisi ensimmäistä tiedostoa (testi), `--ilman-upotuksia` tarkistaa poiminnan ja metatiedot
nopeasti ilman Ollamaa. Ajon lopuksi raportti kertoo asiakirjat tyypeittäin, tiedostot joista tekstiä ei saatu (esim.
skannatut PDF:t) ja työnantajakansiot, joita ei yhdistetty hakuun.

**Kesto:** Intel Macilla noin 0,9 s palaa kohden, eli noin 2 500 palaa vie ensimmäisellä kerralla noin 40 minuuttia.

## Claude Codeen

```bash
claude mcp add --scope local arkisto -- uv run -q --python 3.12 /polku/tyokalut/rag/mcp_palvelin.py \
  --asetukset /polku/PAI/private/rag/asetukset.toml
```

`--scope local` rekisteröi palvelimen vain tälle koneelle ja projektille, joten pilvisessiot eivät yritä käynnistää
sitä. Ollaman pitää olla käynnissä haun aikana. Uusi palvelin näkyy vasta uudessa Claude Code -istunnossa.

Intel Macilla `cryptography`-paketin uusimmasta versiosta ei ole valmista pakettia, joten skriptin asetuksissa on
`no-build-package = ["cryptography"]`. MCP-kirjasto on lukittu versioon 1.x (`mcp<2`), koska 2.x muutti rajapintaa.

## Mitattu laatu (2026-12-10, 14 testikysymystä, 241 asiakirjaa)

| Tapa | hit@5 | MRR@10 |
|---|---|---|
| sanahaku | 71 % | 0,47 |
| vektorihaku | 79 % | 0,53 |
| **hybridi** | **86 %** | **0,57** |
| **hybridi + arkisto ensin + toistojen poisto** | **86 %** | **0,75** |

Havaintoja: monikielinen malli löytää englanninkielisen lähteen suomenkielisellä kysymyksellä ja päinvastoin. Sanahaku
ilman vartalohakua jäi 36 %:iin, koska suomen taivutusmuodot eivät osu. Toistuva sisältö (sama tarina CV:ssä,
luonnoksessa ja muistiinpanoissa) on testikysymysten suurin sudenkuoppa: hyväksy kaikki lähteet, joissa vastaus on.

## Tietosuoja

Indeksi ja asetukset kuuluvat `private/`-kansioon. Koodissa ei ole henkilötietoja, ja polut tulevat asetustiedostosta.
Haun palauttamat tekstinpalat näkyvät Claudelle keskustelussa samalla tavalla kuin tiedostot, joita Claude lukee.
