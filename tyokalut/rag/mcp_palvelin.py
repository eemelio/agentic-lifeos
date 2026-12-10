# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp>=1.2,<2", "numpy>=1.26"]
# [tool.uv]
# no-build-package = ["cryptography"]  # Intel Mac: uusimmasta ei ole x86_64-wheeliä, käytä valmista
# ///
"""MCP-palvelin hakemusarkiston hakuun Claude Codelle (stdio, vain omalla koneella).

Rekisteröinti (vain tälle koneelle ja projektille):
    claude mcp add --scope local arkisto -- uv run --python 3.12 /polku/mcp_palvelin.py --asetukset /polku/asetukset.toml

Työkalut:
    hae_arkistosta(kysymys, tyyppi, tyonantaja, vain_haastatteluun_johtaneet, k)
    listaa_lahteet()
"""
from __future__ import annotations

import argparse
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from hae import Hakemisto  # noqa: E402

TYYPIT = ["cv", "hakemus", "ilmoitus", "haastattelu", "tehtava", "luonnos", "valmistelu", "retro", "aamuhaku",
          "muistiinpano", "liite", "arviointi", "koulutus", "muu"]

ap = argparse.ArgumentParser()
ap.add_argument("--asetukset", required=True, type=Path)
args = ap.parse_args()

mcp = FastMCP("arkisto")
_hakemisto: Hakemisto | None = None


def hakemisto() -> Hakemisto:
    global _hakemisto
    if _hakemisto is None:  # ladataan vasta ensimmäisellä haulla, jotta käynnistys on nopea
        _hakemisto = Hakemisto.asetuksista(args.asetukset)
    return _hakemisto


@mcp.tool()
def hae_arkistosta(kysymys: str, tyyppi: list[str] | None = None, tyonantaja: str | None = None,
                   vain_haastatteluun_johtaneet: bool = False, k: int = 5, arkisto_ensin: bool = True) -> str:
    """Hae käyttäjän työnhakuarkistosta (CV:t, hakemukset, ilmoitukset, haastattelumuistiinpanot, kotitehtävät,
    luonnokset, haastatteluvalmistelut, retrot, gradu) merkityksen ja sanojen perusteella. Toimii suomeksi ja englanniksi
    ristiin. Palauttaa asiakirjoittain parhaan tekstinpalan, lähteen (tiedosto ja sivu) ja metatiedot.

    Käytä kun teet hakemusta, CV:tä tai haastatteluvalmistelua: miten jokin kokemus on aiemmin kuvattu, mitä
    ilmoituksissa vaadittiin, mitä haastatteluissa kysyttiin. Rajaa tyypillä, kun kysymys koskee tiettyä
    asiakirjatyyppiä (esim. "missä CV:issä" -> tyyppi=["cv"]). Oletuksena alkuperäiset asiakirjat painottuvat
    repon yhteenvetojen (valmistelu, muistiinpano, aamuhaku, luonnos) edelle, ja lähes samat palat (sama tarina
    monessa CV:ssä) näytetään vain kerran.

    Args:
        kysymys: Luonnollinen kysymys tai hakusanat.
        tyyppi: Rajaa asiakirjatyyppeihin: cv, hakemus, ilmoitus, haastattelu, tehtava, luonnos, valmistelu,
            retro, aamuhaku, muistiinpano, liite, arviointi, koulutus (esim. gradu), muu.
        tyonantaja: Rajaa työnantajaan (osa nimestä riittää, esim. "HSL").
        vain_haastatteluun_johtaneet: Vain haut, joista päästiin haastatteluun (hakemukset.md:n mukaan).
        k: Tulosten määrä (asiakirjoja), oletus 5, enintään 20.
        arkisto_ensin: False = repon valmistelut ja muistiinpanot samalla painolla kuin alkuperäiset asiakirjat.
    """
    tuntemattomat = [t for t in (tyyppi or []) if t not in TYYPIT]
    if tuntemattomat:
        return f"Tuntematon tyyppi: {', '.join(tuntemattomat)}. Sallitut: {', '.join(TYYPIT)}."
    try:
        tulokset = hakemisto().hae(kysymys, k=max(1, min(k, 20)), tyyppi=tyyppi or None, tyonantaja=tyonantaja,
                                   haastattelu=True if vain_haastatteluun_johtaneet else None,
                                   arkisto_ensin=arkisto_ensin)
    except urllib.error.URLError:
        return "Ollama ei vastaa (http://localhost:11434). Käynnistä Ollama-sovellus ja yritä uudelleen."
    if not tulokset:
        return "Ei tuloksia näillä rajauksilla."
    osat = []
    for i, t in enumerate(tulokset, 1):
        lopputulos = {1: "johti haastatteluun", 0: "ei haastattelua"}.get(t.haastattelu, "ei yhdistetty hakuun")
        osat.append(
            f"## {i}. {t.polku} (sivu {t.sivu})\n"
            f"tyyppi: {t.tyyppi} | työnantaja: {t.tyonantaja or '-'} | rooli: {t.rooli or '-'} | "
            f"tila: {t.tila or '-'} | {lopputulos}\n\n{t.teksti}"
        )
    return "\n\n".join(osat)


@mcp.tool()
def listaa_lahteet() -> str:
    """Näytä mitä arkistoon on indeksoitu: asiakirjat tyypeittäin ja työnantajittain lopputuloksineen, sekä
    milloin indeksi on viimeksi päivitetty."""
    db = hakemisto().db
    rivit = ["# Arkiston sisältö", ""]
    yht, palat, viimeksi = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(paloja),0), MAX(indeksoitu) FROM asiakirjat").fetchone()
    rivit.append(f"{yht} asiakirjaa, {palat} tekstinpalaa, päivitetty viimeksi {viimeksi}.\n")
    rivit.append("## Tyypit")
    rivit += [f"- {t}: {c}" for t, c in db.execute(
        "SELECT tyyppi, COUNT(*) FROM asiakirjat GROUP BY tyyppi ORDER BY 2 DESC")]
    rivit.append("\n## Työnantajat (asiakirjoja, tila)")
    rivit += [f"- {n}: {c} ({tila or '-'}{', haastattelu' if h else ''})" for n, c, tila, h in db.execute(
        "SELECT tyonantaja, COUNT(*), MAX(tila), MAX(haastattelu) FROM asiakirjat WHERE tyonantaja IS NOT NULL "
        "GROUP BY tyonantaja ORDER BY tyonantaja")]
    return "\n".join(rivit)


if __name__ == "__main__":
    mcp.run()
