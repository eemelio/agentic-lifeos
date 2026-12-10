# /// script
# requires-python = ">=3.12"
# dependencies = ["pypdf>=5", "python-docx>=1.1", "python-pptx>=1.0", "odfpy>=1.4", "numpy>=1.26"]
# ///
"""Hakemusarkiston indeksointi paikalliseen RAG-hakuun.

Poimii tekstin (pdf, docx, odt, txt, md), pilkkoo sen paloiksi, liittää metatiedot (työnantaja, rooli,
asiakirjan tyyppi, lopputulos) ja laskee upotukset Ollamalla. Tulos tallentuu yhteen SQLite-tiedostoon:
tekstit, metatiedot, vektorit ja FTS5-sanahakuindeksi. Kaikki pysyy omalla koneella.

Käyttö:
    uv run indeksoi.py --asetukset /polku/asetukset.toml [--vain 5] [--ilman-upotuksia]

Uudelleenajo käsittelee vain muuttuneet tiedostot (sisällön tiiviste), mutta päivittää metatiedot aina.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import re
import sqlite3
import sys
import time
import tomllib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# ---------------------------------------------------------------- tekstin poiminta


def poimi_pdf(polku: Path) -> list[tuple[int, str]]:
    from pypdf import PdfReader

    r = PdfReader(str(polku))
    if r.is_encrypted:
        try:
            r.decrypt("")
        except Exception:
            return []
    sivut = []
    for i, s in enumerate(r.pages, 1):
        try:
            sivut.append((i, s.extract_text() or ""))
        except Exception:
            sivut.append((i, ""))
    return sivut


def poimi_docx(polku: Path) -> list[tuple[int, str]]:
    import docx

    d = docx.Document(str(polku))
    osat = [p.text for p in d.paragraphs]
    for t in d.tables:
        for rivi in t.rows:
            osat.append(" | ".join(c.text for c in rivi.cells))
    return [(1, "\n\n".join(osat))]


def poimi_pptx(polku: Path) -> list[tuple[int, str]]:
    from pptx import Presentation

    sivut = []
    for i, dia in enumerate(Presentation(str(polku)).slides, 1):
        osat = []
        for muoto in dia.shapes:
            if muoto.has_text_frame:
                osat.append(muoto.text_frame.text)
            elif getattr(muoto, "has_table", False) and muoto.has_table:
                osat += [" | ".join(c.text for c in r.cells) for r in muoto.table.rows]
        sivut.append((i, "\n\n".join(o for o in osat if o.strip())))
    return sivut


def poimi_odt(polku: Path) -> list[tuple[int, str]]:
    from odf import teletype
    from odf.opendocument import load
    from odf.text import H, P

    d = load(str(polku))
    osat = [teletype.extractText(e) for e in d.getElementsByType(H) + d.getElementsByType(P)]
    return [(1, "\n\n".join(osat))]


def poimi_teksti(polku: Path) -> list[tuple[int, str]]:
    raaka = polku.read_bytes()
    for koodaus in ("utf-8", "cp1252", "latin-1"):
        try:
            return [(1, raaka.decode(koodaus))]
        except UnicodeDecodeError:
            continue
    return [(1, "")]


POIMIJAT = {"pdf": poimi_pdf, "docx": poimi_docx, "pptx": poimi_pptx, "odt": poimi_odt, "txt": poimi_teksti, "md": poimi_teksti}

# ---------------------------------------------------------------- pilkkominen


def pilko(teksti: str, pituus: int, limitys: int) -> list[str]:
    """Kappaleittain noin `pituus` merkin paloiksi, `limitys` merkkiä edellisestä palasta mukaan."""
    teksti = re.sub(r"[ \t]+", " ", teksti.replace("\r", ""))
    kappaleet = [k.strip() for k in re.split(r"\n\s*\n", teksti) if k.strip()]
    # Pitkät kappaleet (esim. PDF:n rivit ilman tyhjiä rivejä) pilkotaan lauseittain.
    osat: list[str] = []
    for k in kappaleet:
        k = re.sub(r"\s*\n\s*", " ", k)
        if len(k) <= pituus:
            osat.append(k)
            continue
        lause = ""
        for s in re.split(r"(?<=[.!?])\s+", k):
            while len(s) > pituus:  # yksittäinen ylipitkä "lause"
                osat.append(s[:pituus])
                s = s[pituus:]
            if len(lause) + len(s) + 1 > pituus and lause:
                osat.append(lause)
                lause = s
            else:
                lause = f"{lause} {s}".strip()
        if lause:
            osat.append(lause)

    palat: list[str] = []
    nykyinen = ""
    for o in osat:
        if nykyinen and len(nykyinen) + len(o) + 2 > pituus:
            palat.append(nykyinen)
            hanta = nykyinen[-limitys:]
            hanta = hanta[hanta.find(" ") + 1 :] if " " in hanta else hanta
            nykyinen = f"{hanta}\n\n{o}"
        else:
            nykyinen = f"{nykyinen}\n\n{o}" if nykyinen else o
    if nykyinen.strip():
        palat.append(nykyinen)
    return palat

# ---------------------------------------------------------------- metatiedot

TILAT = ["Haastattelu", "Työn alla", "Haettu", "Odottaa", "Ei vastausta", "Hylätty", "Vetäydyin",
         "Päättynyt", "Peruttu", "Ei haettu", "Johti työpaikkaan"]
EI_HAASTATTELUA = re.compile(r"ei (valittu |kutsua |jatkoon )?haastattel", re.I)


@dataclass
class Haku:
    tyonantaja: str
    rooli: str
    tila: str
    haastattelu: bool
    aiempi: bool = False  # aiemman hakukierroksen historiataulukosta


def lue_lopputulokset(polku: Path | None) -> list[Haku]:
    """Lukee hakemukset.md:n taulukkorivit: työnantaja, rooli, tila ja pääsikö haastatteluun."""
    if not polku or not polku.exists():
        return []
    haut = []
    for rivi in polku.read_text(encoding="utf-8").splitlines():
        if not rivi.startswith("|") or rivi.startswith("|---"):
            continue
        solut = [s.strip() for s in rivi.strip("|").split("|")]
        if len(solut) < 4:
            continue
        teksti = " ".join(solut)
        tila = next((s for s in solut if any(s.startswith(t) for t in TILAT)), "")
        # Historiataulukossa ensimmäinen sarake on aikaväli eikä tilasaraketta ole.
        aiempi = re.match(r"^\d{4}-\d{2}", solut[0]) is not None
        if aiempi:
            tyonantaja, rooli = solut[1], solut[2]
            tila = tila or ("Johti työpaikkaan" if "Johti työpaikkaan" in teksti else "Aiempi kierros")
        elif tila:
            tyonantaja, rooli = solut[0], solut[1]
        else:
            continue
        haastattelu = tila.startswith("Haastattelu") or "Johti työpaikkaan" in teksti or (
            re.search(r"haastattelu", teksti, re.I) is not None and not EI_HAASTATTELUA.search(teksti)
            and tila not in ("Ei haettu", "Työn alla", "Haettu")
        )
        haut.append(Haku(tyonantaja, rooli, tila, haastattelu, aiempi))
    return haut


def sanat(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-zåäö0-9]{3,}", s.lower())}


def yhdista_hakuun(tyonantaja: str | None, rooli: str | None, haut: list[Haku],
                   aliakset: dict[str, str], aiempi: bool = False) -> Haku | None:
    if not tyonantaja:
        return None
    nimi = aliakset.get(tyonantaja, tyonantaja).lower()
    ehdokkaat = [h for h in haut if nimi in h.tyonantaja.lower() or h.tyonantaja.lower().startswith(nimi.split()[0])]
    if not ehdokkaat:
        return None
    # Aiemman kierroksen kansio yhdistetään ensisijaisesti historiataulukon riviin.
    samalta_kierrokselta = [h for h in ehdokkaat if h.aiempi == aiempi]
    ehdokkaat = samalta_kierrokselta or ehdokkaat
    if rooli:
        r = sanat(rooli)
        paras = max(ehdokkaat, key=lambda h: len(r & sanat(h.rooli)))
        if len(r & sanat(paras.rooli)) > 0:
            return paras
    # Ei roolia tai ei osumaa: työnantajan "paras" lopputulos (haastattelu voittaa).
    return max(ehdokkaat, key=lambda h: h.haastattelu)


def tyyppi(polku: Path, suhteellinen: Path, tyonantaja: str | None = None, rooli: str | None = None,
           haun_rooli: str | None = None) -> str:
    n = polku.name.lower()
    osat = [o.lower() for o in suhteellinen.parts]
    if polku.suffix == ".md":
        for avain, t in (("luonnokset", "luonnos"), ("retrot", "retro"), ("valmistelu", "valmistelu"),
                         ("aamuhaut", "aamuhaku")):
            if avain in osat:
                return t
        return "muistiinpano"
    if re.search(r"(?<![a-z])(cv|resume|profile)", n):
        return "cv"
    if re.search(r"ilmoitus|(?<![a-z])ad(?![a-z])|job add|jod ad|vacancy|job description|^f\.txt", n):
        return "ilmoitus"
    if re.search(r"hakemus|cover|application|vapaamuotoinen|hakijaportaali|rekrytointijärjestelmä|message|draft|vahvuu", n):
        return "hakemus"
    if re.search(r"suosittelij|todistus|_johtaja_|engineering_director", n):
        return "liite"
    if re.search(r"motivaatio|arvio|assessment", n):
        return "arviointi"
    if re.search(r"gradu|thesis|tutkielma|opintosuoritus|todistus_tutkinto", n):
        return "koulutus"
    # Ilmoitus on usein tallennettu roolin nimellä: "<rooli> - <työnantaja>.pdf" tai "<rooli> @ <työnantaja>.pdf".
    if rooli and len(sanat(rooli) & sanat(polku.stem)) >= max(1, len(sanat(rooli)) // 2):
        return "ilmoitus"
    if tyonantaja and re.search(rf"( - | @ ){re.escape(tyonantaja.lower())}", n):
        return "ilmoitus"
    if re.search(r"interview|call |haastattelu|hands on", n):
        return "haastattelu"
    if re.search(r"assignment|assigment|case|principles|kokonaisarkkitehtuuri", n + " " + " ".join(osat)):
        return "tehtava"
    # Ilman roolikansiota: tiedostonimi = haun rooli hakemukset.md:ssä (esim. "Director of Engineering, Health OS.docx").
    if haun_rooli and len(sanat(haun_rooli) & sanat(polku.stem)) >= max(1, len(sanat(haun_rooli)) // 2):
        return "ilmoitus"
    return "muu"


KAAREKANSIOT = {"Hakemukset 2025", "Applications_Drivesta"}  # kansiot, joiden alla on työnantajakansioita


def tyonantaja_ja_rooli(suhteellinen: Path, lahde_nimi: str) -> tuple[str | None, str | None]:
    osat = list(suhteellinen.parts[:-1])
    if lahde_nimi == "tyo-ura":
        if "luonnokset" in osat:
            i = osat.index("luonnokset")
            if len(osat) > i + 1:
                slug = osat[i + 1]
                return slug.split("-")[0].capitalize(), " ".join(slug.split("-")[1:])
        return None, None
    if osat and osat[0] in KAAREKANSIOT:
        osat = osat[1:]
    if not osat:
        return None, None
    rooli = next((o for o in osat[1:] if o.lower() not in ("files", "files 2", "files3", "docs", "assigment")), None)
    return osat[0], rooli


def paivamaara(polku: Path) -> str:
    m = re.search(r"(20\d{2})[-.]?(\d{2})[-.]?(\d{2})", polku.name)
    if m:
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError:
            pass
    return dt.date.fromtimestamp(polku.stat().st_mtime).isoformat()

# ---------------------------------------------------------------- upotukset


def upota(tekstit: list[str], osoite: str, malli: str) -> np.ndarray:
    data = json.dumps({"model": malli, "input": tekstit}).encode()
    pyynto = urllib.request.Request(f"{osoite}/api/embed", data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(pyynto, timeout=600) as v:
        vektorit = np.array(json.load(v)["embeddings"], dtype=np.float32)
    return vektorit / np.linalg.norm(vektorit, axis=1, keepdims=True)

# ---------------------------------------------------------------- tietokanta

SKEEMA = """
CREATE TABLE IF NOT EXISTS asiakirjat (
  id INTEGER PRIMARY KEY, polku TEXT UNIQUE, lahde TEXT, tiiviste TEXT, tyonantaja TEXT, rooli TEXT,
  tyyppi TEXT, tila TEXT, haastattelu INTEGER, paiva TEXT, merkkeja INTEGER, paloja INTEGER, indeksoitu TEXT);
CREATE TABLE IF NOT EXISTS palat (
  id INTEGER PRIMARY KEY, asiakirja_id INTEGER REFERENCES asiakirjat(id) ON DELETE CASCADE,
  sivu INTEGER, jarjestys INTEGER, teksti TEXT, vektori BLOB);
CREATE VIRTUAL TABLE IF NOT EXISTS palat_fts USING fts5(
  teksti, content='palat', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS palat_ai AFTER INSERT ON palat BEGIN
  INSERT INTO palat_fts(rowid, teksti) VALUES (new.id, new.teksti); END;
CREATE TRIGGER IF NOT EXISTS palat_ad AFTER DELETE ON palat BEGIN
  INSERT INTO palat_fts(palat_fts, rowid, teksti) VALUES ('delete', old.id, old.teksti); END;
CREATE TABLE IF NOT EXISTS tiedot (avain TEXT PRIMARY KEY, arvo TEXT);
"""

# ---------------------------------------------------------------- pääohjelma


@dataclass
class Raportti:
    uudet: list[str] = field(default_factory=list)
    ennallaan: int = 0
    tyhjat: list[str] = field(default_factory=list)
    virheet: list[str] = field(default_factory=list)
    poistetut: list[str] = field(default_factory=list)
    ilman_lopputulosta: set[str] = field(default_factory=set)


def tiedostot(asetukset: dict) -> list[tuple[str, Path, Path]]:
    l = asetukset["lahteet"]
    tyypit = {t.lower() for t in l["tiedostotyypit"]}
    ohita = l.get("ohita", [])
    tulos = []
    for kansio in l["kansiot"]:
        juuri = Path(kansio).expanduser()
        for p in sorted(juuri.rglob("*")):
            if not p.is_file() or p.suffix.lower().lstrip(".") not in tyypit:
                continue
            if any(fnmatch.fnmatch(p.name, o) for o in ohita):
                continue
            tulos.append((juuri.name, juuri, p))
    return tulos


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--asetukset", required=True, type=Path)
    ap.add_argument("--vain", type=int, help="käsittele vain N ensimmäistä tiedostoa (testi)")
    ap.add_argument("--ilman-upotuksia", action="store_true", help="vain poiminta ja pilkkominen")
    a = ap.parse_args()

    asetukset = tomllib.loads(a.asetukset.read_text(encoding="utf-8"))
    ix, up = asetukset["indeksi"], asetukset["upotukset"]
    lopputulospolku = asetukset["lahteet"].get("lopputulokset")
    haut = lue_lopputulokset(Path(lopputulospolku) if lopputulospolku else None)
    aliakset = asetukset.get("aliakset", {})

    db = sqlite3.connect(ix["tietokanta"])
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SKEEMA)
    db.execute("INSERT OR REPLACE INTO tiedot VALUES ('malli', ?)", (up["malli"],))

    kaikki = tiedostot(asetukset)
    # Kansiokohtainen haku: jos jonkin kansion tiedoston nimi vastaa haun roolia (yleensä ilmoitus), sama haku
    # koskee kansion muita tiedostoja (CV, kirje), joiden nimessä roolia ei ole.
    kansion_haku: dict[Path, Haku] = {}
    for lahde, juuri, p in kaikki:
        suht = p.relative_to(juuri)
        tyonantaja, rooli = tyonantaja_ja_rooli(suht, lahde)
        if tyonantaja and not rooli:
            ehdokas = yhdista_hakuun(tyonantaja, p.stem, haut, aliakset,
                                     aiempi=lahde != "tyo-ura" and suht.parts[0] == "Hakemukset 2025")
            if ehdokas and sanat(ehdokas.rooli) & sanat(p.stem):
                kansion_haku[p.parent] = ehdokas
    if a.vain:
        kaikki = kaikki[: a.vain]
    rap = Raportti()
    nahdyt = set()
    alku = time.time()
    palat_yht = 0

    for n, (lahde, juuri, p) in enumerate(kaikki, 1):
        suht = p.relative_to(juuri)
        polku = str(p)
        nahdyt.add(polku)
        tiiviste = hashlib.sha256(p.read_bytes()).hexdigest()
        tyonantaja, rooli = tyonantaja_ja_rooli(suht, lahde)
        # Ilman roolikansiota rooli päätellään tiedostonimestä (esim. "Engineering Director, Media Engineering.docx").
        haku = yhdista_hakuun(tyonantaja, rooli or p.stem, haut, aliakset,
                              aiempi=lahde != "tyo-ura" and suht.parts[0] == "Hakemukset 2025")
        if not rooli and p.parent in kansion_haku and not (haku and sanat(haku.rooli) & sanat(p.stem)):
            haku = kansion_haku[p.parent]
        if tyonantaja and not haku:
            rap.ilman_lopputulosta.add(tyonantaja)
        meta = dict(lahde=lahde, tyonantaja=tyonantaja, rooli=rooli, tyyppi=tyyppi(p, suht, tyonantaja, rooli, haku.rooli if haku else None),
                    tila=haku.tila if haku else None, haastattelu=int(haku.haastattelu) if haku else None,
                    paiva=paivamaara(p))

        vanha = db.execute("SELECT id, tiiviste FROM asiakirjat WHERE polku = ?", (polku,)).fetchone()
        if vanha and vanha[1] == tiiviste:
            db.execute("UPDATE asiakirjat SET lahde=:lahde, tyonantaja=:tyonantaja, rooli=:rooli, tyyppi=:tyyppi, "
                       "tila=:tila, haastattelu=:haastattelu, paiva=:paiva WHERE id=:id", meta | {"id": vanha[0]})
            rap.ennallaan += 1
            continue

        try:
            sivut = POIMIJAT[p.suffix.lower().lstrip(".")](p)
        except Exception as e:  # rikkinäinen tiedosto ei saa kaataa koko ajoa
            rap.virheet.append(f"{suht}: {type(e).__name__}: {e}")
            continue
        merkkeja = sum(len(t.strip()) for _, t in sivut)
        palat = [(s, i, t) for s, teksti in sivut
                 for i, t in enumerate(pilko(teksti, ix["palan_pituus"], ix["limitys"]))]
        if merkkeja < 200:
            rap.tyhjat.append(f"{suht} ({merkkeja} merkkiä)")

        vektorit = None
        if palat and not a.ilman_upotuksia:
            erat = [upota([t for _, _, t in palat[i : i + 16]], up["osoite"], up["malli"])
                    for i in range(0, len(palat), 16)]
            vektorit = np.vstack(erat)

        if vanha:
            db.execute("DELETE FROM asiakirjat WHERE id = ?", (vanha[0],))
        cur = db.execute(
            "INSERT INTO asiakirjat (polku, lahde, tiiviste, tyonantaja, rooli, tyyppi, tila, haastattelu, paiva, "
            "merkkeja, paloja, indeksoitu) VALUES (:polku, :lahde, :tiiviste, :tyonantaja, :rooli, :tyyppi, :tila, "
            ":haastattelu, :paiva, :merkkeja, :paloja, :indeksoitu)",
            meta | dict(polku=polku, tiiviste=tiiviste, merkkeja=merkkeja, paloja=len(palat),
                        indeksoitu=dt.datetime.now().isoformat(timespec="seconds")))
        for k, (sivu, jarj, teksti) in enumerate(palat):
            blob = vektorit[k].tobytes() if vektorit is not None else None
            db.execute("INSERT INTO palat (asiakirja_id, sivu, jarjestys, teksti, vektori) VALUES (?,?,?,?,?)",
                       (cur.lastrowid, sivu, jarj, teksti, blob))
        db.commit()
        palat_yht += len(palat)
        rap.uudet.append(str(suht))
        print(f"[{n}/{len(kaikki)}] {suht} – {len(palat)} palaa ({time.time() - alku:.0f} s)", flush=True)

    if not a.vain:
        for (polku,) in db.execute("SELECT polku FROM asiakirjat").fetchall():
            if polku not in nahdyt:
                db.execute("DELETE FROM asiakirjat WHERE polku = ?", (polku,))
                rap.poistetut.append(polku)
    db.commit()

    # ------------------------------------------------------------ raportti
    yht = db.execute("SELECT COUNT(*), COALESCE(SUM(paloja),0) FROM asiakirjat").fetchone()
    tyypit = db.execute("SELECT tyyppi, COUNT(*), SUM(paloja) FROM asiakirjat GROUP BY tyyppi ORDER BY 2 DESC").fetchall()
    haast = db.execute("SELECT haastattelu, COUNT(*) FROM asiakirjat GROUP BY haastattelu").fetchall()
    rivit = [
        f"# Indeksointiraportti {dt.datetime.now().isoformat(timespec='minutes')}", "",
        f"- Asiakirjoja indeksissä: **{yht[0]}**, paloja **{yht[1]}**",
        f"- Tällä ajolla käsitelty: {len(rap.uudet)} (uusia {palat_yht} palaa), ennallaan {rap.ennallaan}, "
        f"poistettu {len(rap.poistetut)}, kesto {time.time() - alku:.0f} s",
        f"- Upotusmalli: {up['malli']}", "",
        "## Asiakirjat tyypeittäin", "", "| Tyyppi | Asiakirjoja | Paloja |", "|---|---|---|",
        *[f"| {t} | {c} | {s} |" for t, c, s in tyypit], "",
        "## Lopputulos (hakemukset.md)", "",
        *[f"- {({1: 'haastatteluun', 0: 'ei haastatteluun', None: 'ei yhdistetty hakuun'})[h]}: {c}" for h, c in haast], "",
        "## Tiedostot, joista ei saatu tekstiä (alle 200 merkkiä)", "",
        *([f"- {t}" for t in rap.tyhjat] or ["- (ei yhtään)"]), "",
        "## Virheet", "", *([f"- {v}" for v in rap.virheet] or ["- (ei yhtään)"]), "",
        "## Työnantajakansiot, joille ei löytynyt riviä hakemukset.md:stä", "",
        "Lisää tarvittaessa asetuksiin `[aliakset]`, esim. `\"Fiva\" = \"Finanssivalvonta\"`.", "",
        *([f"- {t}" for t in sorted(rap.ilman_lopputulosta)] or ["- (ei yhtään)"]),
    ]
    raportti = "\n".join(rivit) + "\n"
    rp = asetukset["indeksi"].get("raportti")
    if rp:
        Path(rp).write_text(raportti, encoding="utf-8")
    print("\n" + raportti)
    return 0


if __name__ == "__main__":
    sys.exit(main())
