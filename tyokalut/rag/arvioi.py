# /// script
# requires-python = ">=3.12"
# dependencies = ["numpy>=1.26"]
# ///
"""Haun laadun mittaus testikysymyksillä: hit@5 ja MRR, vertailuna vektori- ja sanahaku.

Testikysymykset luetaan markdown-taulukosta: | # | Kysymys | Oikea lähde | Tyyppi | ... |
Oikea lähde = yksi tai useampi `polku` backtickeissä; osuma, jos jokin niistä on tuloksissa (asiakirjataso).
Tyyppi R (rajaus) ajetaan suodattimella "vain haastatteluun johtaneet". Rivit ilman tiedostolähdettä ohitetaan.

Käyttö:
    uv run arvioi.py --asetukset /polku/asetukset.toml [--tulos /polku/arviointi.md] [-k 5]
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import re
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from hae import Hakemisto

TAVAT = ["sana", "vektori", "hybridi"]


@dataclass
class Testi:
    nro: str
    kysymys: str
    lahteet: list[str]
    tyyppi: str


def lue_testit(polku: Path) -> list[Testi]:
    testit = []
    for rivi in polku.read_text(encoding="utf-8").splitlines():
        solut = [s.strip() for s in rivi.strip().strip("|").split("|")]
        if len(solut) < 4 or not solut[0].isdigit():
            continue
        lahteet = re.findall(r"`([^`]+)`", solut[2])
        # Rivi, jonka ainoa lähde on repon yhteenvetotiedosto (esim. hakemukset.md), ei ole yksiselitteinen.
        if not [l for l in lahteet if not l.endswith("hakemukset.md")] or solut[1].startswith("*"):
            continue
        testit.append(Testi(solut[0], solut[1], lahteet, solut[3]))
    return testit


def vastaa(odotettu: str, polku: str) -> bool:
    """Odotettu polku voi olla lyhennetty (… tai ...): verrataan tiedostonimen alkuun ja ylimpään kansioon."""
    odotettu, polku = (unicodedata.normalize("NFC", x) for x in (odotettu, polku))  # macOS: NFD-tiedostonimet
    if odotettu.startswith("repo:"):  # repon tiedosto, jokerimerkit sallittu: repo:tyonhaku/luonnokset/*/cv.md
        return fnmatch.fnmatch(polku, "*/tyo-ura/" + odotettu[5:])
    osat = odotettu.split("/")
    nimi = re.split(r"…|\.\.\.", osat[-1])[0].strip().lower()
    if nimi and not Path(polku).name.lower().startswith(nimi):
        return False
    ylin = osat[0] if len(osat) > 1 and osat[0] not in ("...", "…") else None
    return ylin is None or f"/{ylin}/" in polku


def sija(testi: Testi, tulokset) -> int | None:
    for i, t in enumerate(tulokset, 1):
        if any(vastaa(o, t.polku) for o in testi.lahteet):
            return i
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--asetukset", required=True, type=Path)
    ap.add_argument("--tulos", type=Path)
    ap.add_argument("-k", type=int, default=5)
    a = ap.parse_args()
    asetukset = tomllib.loads(a.asetukset.read_text(encoding="utf-8"))
    h = Hakemisto(asetukset)
    testit = lue_testit(Path(asetukset["arviointi"]["testikysymykset"]))

    sijat: dict[str, list[int | None]] = {t: [] for t in TAVAT}
    rivit = []
    for t in testit:
        suodatin = True if "R" in t.tyyppi else None
        tulos = {}
        for tapa in TAVAT:
            # Sijoitus haetaan kymmenestä, jotta "melkein osuneet" näkyvät; hit@k lasketaan k:sta.
            s = sija(t, h.hae(t.kysymys, k=10, tapa=tapa, haastattelu=suodatin))
            sijat[tapa].append(s)
            tulos[tapa] = s
        rivit.append(f"| {t.nro} | {t.kysymys} | {t.tyyppi} | " +
                     " | ".join(str(tulos[x]) if tulos[x] else "–" for x in TAVAT) + " |")

    def hit(lista): return sum(1 for s in lista if s and s <= a.k) / len(lista)
    def mrr(lista): return sum(1 / s for s in lista if s and s <= 10) / len(lista)

    raportti = "\n".join([
        f"# Haun arviointi {dt.datetime.now().isoformat(timespec='minutes')}", "",
        f"{len(testit)} testikysymystä, malli {asetukset['upotukset']['malli']}. "
        f"Sija = oikean lähteen sijoitus asiakirjoittain (– = ei kymmenen joukossa).", "",
        f"| Tapa | hit@{a.k} | MRR@10 |", "|---|---|---|",
        *[f"| {x} | {hit(sijat[x]):.0%} | {mrr(sijat[x]):.2f} |" for x in TAVAT], "",
        "| # | Kysymys | Tyyppi | Sana | Vektori | Hybridi |", "|---|---|---|---|---|---|", *rivit, "",
    ])
    if a.tulos:
        a.tulos.write_text(raportti, encoding="utf-8")
    print(raportti)


if __name__ == "__main__":
    main()
