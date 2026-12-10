# /// script
# requires-python = ">=3.12"
# dependencies = ["numpy>=1.26"]
# ///
"""Hybridihaku hakemusarkiston indeksistä: vektorihaku (bge-m3) + sanahaku (SQLite FTS5, BM25).

Tulokset yhdistetään Reciprocal Rank Fusion -menetelmällä ja palautetaan asiakirjoittain: jokaisesta asiakirjasta
paras pala lähdeviitteineen (tiedosto ja sivu).

Käyttö:
    uv run hae.py --asetukset /polku/asetukset.toml "Miten olen kuvannut MDR-kokemusta?"
    uv run hae.py --asetukset ... --tyyppi hakemus --haastattelu "..."
    uv run hae.py --asetukset ... --tapa sana "ISO 27001"
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import tomllib
import unicodedata
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RRF_K = 60
PAINOT = {"vektori": 1.0, "sana": 0.5}  # RRF-painot; sanahaku puolella painolla (arvioitu 2026-12-10)
HUKKASANAT = set("""
miten mitä mikä mitkä missä mistä mihin milloin miksi kuka ketkä kenen millä millainen millaisista
olen olin ole oli olivat on ovat ei en että ja tai sekä kun jos niin kuin myös vain jo vielä minä minua minun
minulla minulle mukaan joka jotka joita johon joihin sitä se ne nämä tämä tuo sen niiden siitä siinä
how what which where when who whom why did do does i my me the a an and or of to in on for with was were is are
""".split())
PALOJA_PER_TAPA = 50
# Repon yhteenvedot ja valmistelut toistavat arkiston sisältöä. Kerroin RRF-pisteisiin, jotta arkiston alkuperäiset
# asiakirjat (CV:t, hakemukset, ilmoitukset, haastattelumuistiinpanot) nousevat ensin. Puuttuva tyyppi = 1.0.
TYYPPIKERTOIMET = {"valmistelu": 0.5, "muistiinpano": 0.5, "aamuhaku": 0.4, "luonnos": 0.7}
# Lähes sama pala (sama tarina eri CV:ssä): jos kosinisamankaltaisuus jo valittuun on yli kynnyksen, ohitetaan.
SAMANKALTAISUUSKYNNYS = 0.93


@dataclass
class Tulos:
    polku: str
    sivu: int
    teksti: str
    tyonantaja: str | None
    rooli: str | None
    tyyppi: str
    tila: str | None
    haastattelu: int | None
    pisteet: float


class Hakemisto:
    def __init__(self, asetukset: dict):
        self.db = sqlite3.connect(asetukset["indeksi"]["tietokanta"])
        self.osoite = asetukset["upotukset"]["osoite"]
        self.malli = asetukset["upotukset"]["malli"]
        rivit = self.db.execute("SELECT id, vektori FROM palat WHERE vektori IS NOT NULL").fetchall()
        self.idt = np.array([r[0] for r in rivit])
        self.matriisi = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rivit])
        self.rivi = {int(pid): i for i, pid in enumerate(self.idt)}

    @classmethod
    def asetuksista(cls, polku: Path) -> "Hakemisto":
        return cls(tomllib.loads(polku.read_text(encoding="utf-8")))

    # ------------------------------------------------------------ haun osat

    def _sallitut(self, tyyppi, tyonantaja, haastattelu) -> set[int] | None:
        ehdot, arvot = [], []
        if tyyppi:
            ehdot.append(f"a.tyyppi IN ({','.join('?' * len(tyyppi))})")
            arvot += tyyppi
        if tyonantaja:
            ehdot.append("(a.tyonantaja LIKE ? OR a.polku LIKE ?)")
            arvot += [f"%{tyonantaja}%", f"%{tyonantaja}%"]
        if haastattelu is not None:
            ehdot.append("a.haastattelu = ?")
            arvot.append(int(haastattelu))
        if not ehdot:
            return None
        sql = f"SELECT p.id FROM palat p JOIN asiakirjat a ON a.id = p.asiakirja_id WHERE {' AND '.join(ehdot)}"
        return {r[0] for r in self.db.execute(sql, arvot)}

    def _upota(self, teksti: str) -> np.ndarray:
        data = json.dumps({"model": self.malli, "input": [teksti]}).encode()
        req = urllib.request.Request(f"{self.osoite}/api/embed", data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as v:
            vek = np.array(json.load(v)["embeddings"][0], dtype=np.float32)
        return vek / np.linalg.norm(vek)

    def vektorihaku(self, kysymys: str, sallitut: set[int] | None) -> list[int]:
        pisteet = self.matriisi @ self._upota(kysymys)
        jarjestys = self.idt[np.argsort(-pisteet)]
        if sallitut is not None:
            jarjestys = [i for i in jarjestys if i in sallitut]
        return [int(i) for i in jarjestys[:PALOJA_PER_TAPA]]

    def sanahaku(self, kysymys: str, sallitut: set[int] | None) -> list[int]:
        termit = []
        for s in re.findall(r"\w+", unicodedata.normalize("NFC", kysymys)):
            if len(s) < 2 or s.lower() in HUKKASANAT:
                continue
            # Suomen taivutus: pitkästä sanasta etuliitehaku vartalolla ("uhkametsästäjien" -> "uhkametsäst"*).
            # Lyhyet sanat ja lyhenteet (MDR, ETCS) sellaisenaan.
            if len(s) >= 7:
                termit.append(f'"{s[:max(5, len(s) - 3)]}"*')
            else:
                termit.append(f'"{s}"')
        if not termit:
            return []
        # OR: BM25 painottaa harvinaisia termejä (nimet, lyhenteet).
        lauseke = " OR ".join(termit)
        rivit = self.db.execute(
            "SELECT rowid FROM palat_fts WHERE palat_fts MATCH ? ORDER BY bm25(palat_fts) LIMIT ?",
            (lauseke, PALOJA_PER_TAPA * 4),
        ).fetchall()
        idt = [r[0] for r in rivit]
        if sallitut is not None:
            idt = [i for i in idt if i in sallitut]
        return idt[:PALOJA_PER_TAPA]

    # ------------------------------------------------------------ julkinen rajapinta

    def hae(self, kysymys: str, k: int = 5, tapa: str = "hybridi", tyyppi: list[str] | None = None,
            tyonantaja: str | None = None, haastattelu: bool | None = None, arkisto_ensin: bool = True,
            poista_toistot: bool = True) -> list[Tulos]:
        """arkisto_ensin: painota alkuperäisiä asiakirjoja repon yhteenvetojen edelle (TYYPPIKERTOIMET).
        poista_toistot: ohita tulos, jonka pala on lähes sama kuin jo valitun (SAMANKALTAISUUSKYNNYS)."""
        sallitut = self._sallitut(tyyppi, tyonantaja, haastattelu)
        listat = []
        if tapa in ("hybridi", "vektori"):
            listat.append(("vektori", self.vektorihaku(kysymys, sallitut)))
        if tapa in ("hybridi", "sana"):
            listat.append(("sana", self.sanahaku(kysymys, sallitut)))
        pisteet: dict[int, float] = {}
        for nimi, lista in listat:
            for sija, pid in enumerate(lista):
                pisteet[pid] = pisteet.get(pid, 0.0) + PAINOT[nimi] / (RRF_K + sija + 1)

        rivit = {}
        if pisteet:
            ph = ",".join("?" * len(pisteet))
            for rr in self.db.execute(
                    "SELECT p.id, a.polku, p.sivu, p.teksti, a.tyonantaja, a.rooli, a.tyyppi, a.tila, a.haastattelu "
                    f"FROM palat p JOIN asiakirjat a ON a.id = p.asiakirja_id WHERE p.id IN ({ph})", list(pisteet)):
                rivit[rr[0]] = rr[1:]
        if arkisto_ensin:
            pisteet = {pid: p * TYYPPIKERTOIMET.get(rivit[pid][5], 1.0) for pid, p in pisteet.items()}

        tulokset: list[Tulos] = []
        nahdyt: set[str] = set()
        valitut: list[np.ndarray] = []
        for pid, p in sorted(pisteet.items(), key=lambda x: -x[1]):
            r = rivit[pid]
            if r[0] in nahdyt:
                continue
            if poista_toistot and pid in self.rivi:
                v = self.matriisi[self.rivi[pid]]
                if any(float(v @ w) > SAMANKALTAISUUSKYNNYS for w in valitut):
                    continue
                valitut.append(v)
            nahdyt.add(r[0])
            tulokset.append(Tulos(*r, pisteet=p))
            if len(tulokset) == k:
                break
        return tulokset


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kysymys")
    ap.add_argument("--asetukset", required=True, type=Path)
    ap.add_argument("-k", type=int, default=5)
    ap.add_argument("--tapa", choices=["hybridi", "vektori", "sana"], default="hybridi")
    ap.add_argument("--tyyppi", action="append", help="esim. hakemus, cv, ilmoitus (voi toistaa)")
    ap.add_argument("--tyonantaja")
    ap.add_argument("--haastattelu", action="store_true", help="vain haastatteluun johtaneet haut")
    ap.add_argument("--ei-painotusta", action="store_true", help="älä painota arkistoa repon yhteenvetojen edelle")
    ap.add_argument("--salli-toistot", action="store_true", help="älä poista lähes samoja paloja")
    a = ap.parse_args()
    h = Hakemisto.asetuksista(a.asetukset)
    for i, t in enumerate(h.hae(a.kysymys, a.k, a.tapa, a.tyyppi, a.tyonantaja, True if a.haastattelu else None,
                                not a.ei_painotusta, not a.salli_toistot), 1):
        merkki = {1: "haastattelu", 0: "ei haastattelua"}.get(t.haastattelu, "")
        print(f"\n{i}. {t.polku} (s. {t.sivu}) [{t.tyyppi}; {t.tyonantaja or '-'}; {t.tila or '-'} {merkki}]")
        print("   " + t.teksti[:400].replace("\n", " ") + ("…" if len(t.teksti) > 400 else ""))


if __name__ == "__main__":
    main()
