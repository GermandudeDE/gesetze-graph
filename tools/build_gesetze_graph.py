#!/usr/bin/env python3
"""Rebuild the StGB + BtMG corpus and the graphify semantic extraction.

    python tools\\build_gesetze_graph.py            # fetch XML if missing, write md + semantic.json
    python tools\\build_gesetze_graph.py --stats     # only print diagnostics

Corpus layout (this folder is what graphify indexes):

    stgb.md   full StGB, one heading per Gliederungsebene and per paragraph
    btmg.md   full BtMG incl. Anlagen I-III
    README.md provenance + how the node system is defined

The node system (written to graphify-out/.work/semantic.json):

  nodes  stgb_gesetz / btmg_gesetz          the statute
         stgb_g010030010                    Gliederungseinheit (Teil/Abschnitt/Titel)
         stgb_p242, stgb_p242a              one node per paragraph
         stgb_p346_347                      repelead paragraph ranges "(XXXX) §§ 346 und 347"
         btmg_anlage_i/ii/iii               the BtMG schedules
         stgb_ext_stpo                      statutes outside the corpus that a paragraph cites

  edges  part_of      § -> Gliederung, Gliederung -> overlying Gliederung, top level -> statute
         references   § -> §, same law, from the literal "§ 242"/"§§ 211 bis 213" in the text
         references   BtMG § -> StGB §, from an explicit "… des Strafgesetzbuches" citation
         references   BtMG § -> Anlage I/II/III
         cites_law    § -> external statute node (law named in the text)
         uses_term    § -> § that defines the term it uses (INFERRED, curated + capped)

Everything in the XML is official (gesetze-im-internet.de LegalDocML export), so every
node and every `references` / `part_of` edge is EXTRACTED. Only `uses_term` is INFERRED.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
XML_DIR = Path(__file__).resolve().parent / "xml"

LAWS = {
    "StGB": {
        "prefix": "stgb",
        "title": "StGB – Strafgesetzbuch",
        "long": "Strafgesetzbuch",
        "doc": "stgb.md",
        "url": "https://www.gesetze-im-internet.de/stgb/",
        "zip": "https://www.gesetze-im-internet.de/stgb/xml.zip",
    },
    "BtMG": {
        "prefix": "btmg",
        "title": "BtMG – Betäubungsmittelgesetz",
        "long": "Betäubungsmittelgesetz",
        "doc": "btmg.md",
        "url": "https://www.gesetze-im-internet.de/btmg_1981/",
        "zip": "https://www.gesetze-im-internet.de/btmg_1981/xml.zip",
    },
}

# ---------------------------------------------------------------- XML helpers

BLOCK_TAGS = {"P", "DD", "DT", "LA", "TD", "TH", "entry", "row", "pre"}


def _walk(el, out):
    if el.text:
        out.append(el.text)
    for child in el:
        tag = child.tag.split("}")[-1]
        if tag in BLOCK_TAGS:
            out.append("\n")
        _walk(child, out)
        if tag in BLOCK_TAGS:
            out.append("\n")
        if child.tail:
            out.append(child.tail)


def _blocks(el):
    """Paragraph-level plain text of a <Content> element, in document order."""
    out = []
    for p in el:
        buf = []
        _walk(p, buf)
        txt = " ".join("".join(buf).split())
        if txt and txt != "-":
            out.append(txt)
    return out


def body_text(norm):
    td = norm.find("textdaten")
    if td is None:
        return []
    t = td.find("text")
    if t is None:
        return []
    c = t.find("Content")
    return _blocks(c) if c is not None else []


def footnote_text(norm):
    td = norm.find("textdaten")
    if td is None:
        return []
    fn = td.find("fussnoten")
    if fn is None:
        return []
    return [_norm_ws(" ".join("".join(p.itertext()).split())) for p in fn.iter("P")
            if " ".join("".join(p.itertext()).split())]


def _norm_ws(s):
    return " ".join(s.split())


def meta(norm, tag):
    md = norm.find("metadaten")
    if md is None:
        return ""
    el = md.find(tag)
    if el is None:
        return ""
    return _norm_ws("".join(el.itertext()))


# --------------------------------------------------------------- law model

@dataclass
class Level:
    kennzahl: str
    bez: str
    titel: str
    depth: int

    @property
    def label(self):
        if self.titel and self.titel.rstrip(".") and self.bez:
            return f"{self.bez}: {self.titel}"
        return self.titel or self.bez

    @property
    def parent_kennzahl(self):
        return self.kennzahl[:-3] if self.depth > 1 else ""


@dataclass
class Unit:
    """One node of the graph."""
    id: str
    label: str
    kind: str  # "law" | "gliederung" | "paragraph" | "annex" | "repealed"
    enbez: str = ""
    titel: str = ""
    blocks: list = field(default_factory=list)
    footnotes: list = field(default_factory=list)
    keys: list = field(default_factory=list)  # § numbers this unit stands for
    line: int = 0
    level: Level | None = None
    parent_id: str = ""


@dataclass
class Law:
    code: str
    xml: Path
    header: dict
    units: list
    gi: dict  # kennzahl -> Level
    text_by_sec: dict  # § number -> body text


def load_law(code: str) -> Law:
    spec = LAWS[code]
    xml = XML_DIR / f"{code}.xml"
    tree = ET.parse(xml).getroot()
    norms = tree.findall("norm")

    head = {}
    first = norms[0]
    md = first.find("metadaten")
    head["jurabk"] = meta(first, "jurabk")
    head["langue"] = meta(first, "langue")
    head["ausfertigung"] = meta(first, "ausfertigung-datum")
    head["builddate"] = tree.get("builddate", "")
    head["doknr"] = tree.get("doknr", "")
    for sa in md.findall("standangabe"):
        head.setdefault("stand", []).append(
            (_norm_ws(sa.findtext("standtyp") or ""), _norm_ws(sa.findtext("standkommentar") or ""))
        )
    fs = md.find("fundstelle")
    if fs is not None:
        head["fundstelle"] = f"{_norm_ws(fs.findtext('periodikum') or '')} {_norm_ws(fs.findtext('zitstelle') or '')}".strip()
    td = first.find("textdaten")
    if td is not None:
        raw = " ".join(" ".join("".join(p.itertext()).split()) for p in td.iter("P"))
        parts = [part.strip() for part in raw.split("+++") if part.strip()]
        head["textnachweis"] = " | ".join(parts)

    gi: dict[str, Level] = {}
    units: list[Unit] = []
    numbers: dict[str, Unit] = {}
    text_by_sec: dict[str, str] = {}
    current: list[str] = []  # kennzahl path of the enclosing Gliederung

    for norm in norms:
        ebez = meta(norm, "enbez").strip()
        gl = norm.find("metadaten/gliederungseinheit")
        if gl is not None and not ebez:
            kennzahl = (gl.findtext("gliederungskennzahl") or "").strip()
            bez = _norm_ws(gl.findtext("gliederungsbez") or "")
            titel = _norm_ws(gl.findtext("gliederungstitel") or "").replace("\n", " ")
            lvl = Level(kennzahl, bez, titel, max(1, len(kennzahl) // 3))
            gi[kennzahl] = lvl
            current.append(kennzahl)
            uid = f"{spec['prefix']}_g{kennzahl}"
            units.append(
                Unit(
                    id=uid,
                    label=lvl.label,
                    kind="gliederung",
                    titel=lvl.label,
                    level=lvl,
                    parent_id=f"{spec['prefix']}_g{lvl.parent_kennzahl}" if lvl.parent_kennzahl else f"{spec['prefix']}_gesetz",
                )
            )
            continue

        if not ebez or ebez in ("Inhaltsübersicht",):
            continue  # front matter run into the header, the ToC carries no norm

        titel = meta(norm, "titel")
        blocks = body_text(norm)
        notes = footnote_text(norm)

        if ebez.startswith("§"):
            num = ebez.lstrip("§ ").strip()
            uid = f"{spec['prefix']}_p{_idnum(num)}"
            top = current[-1] if current else ""
            u = Unit(
                id=uid,
                label=f"§ {num} {code}" + (f" – {titel}" if titel else ""),
                kind="paragraph",
                enbez=ebez,
                titel=titel,
                blocks=blocks,
                footnotes=notes,
                keys=[num],
                parent_id=f"{spec['prefix']}_g{top}" if top else f"{spec['prefix']}_gesetz",
            )
            numbers[num] = u
            text_by_sec[num] = " ".join(blocks)
            units.append(u)
        elif ebez.startswith("Anlage"):
            key = ebez.replace("Anlage", "").strip()
            uid = f"{spec['prefix']}_anlage_{key.lower()}"
            parent = current[-1] if current else ""
            units.append(
                Unit(
                    id=uid,
                    label=f"Anlage {key} BtMG" + (f" – {titel}" if titel else ""),
                    kind="annex",
                    enbez=ebez,
                    titel=titel,
                    blocks=blocks,
                    footnotes=notes,
                    keys=[f"Anlage {key}"],
                    parent_id=f"{spec['prefix']}_g{parent}" if parent else f"{spec['prefix']}_gesetz",
                )
            )
        elif ebez.startswith("(XXXX)"):
            raw = ebez.replace("(XXXX)", "").strip()
            nums = re.findall(r"\d+[a-z]?", raw)
            uid = f"{spec['prefix']}_p" + "_".join(_idnum(n) for n in nums)
            top = current[-1] if current else ""
            units.append(
                Unit(
                    id=uid,
                    label=f"§§ {', '.join(nums)} {code} (weggefallen)",
                    kind="repealed",
                    enbez=ebez,
                    titel="(weggefallen)",
                    keys=nums,
                    parent_id=f"{spec['prefix']}_g{top}" if top else f"{spec['prefix']}_gesetz",
                )
            )
        else:
            raise SystemExit(f"unhandled enbez: {ebez!r}")

    return Law(code=code, xml=xml, header=head, units=units, gi=gi, text_by_sec=text_by_sec)


def _idnum(num: str) -> str:
    return num.strip().lower().replace(" ", "")


# ------------------------------------------------------------ markdown output

def render(law: Law) -> tuple[list[str], dict[str, int]]:
    """Return the markdown lines and the line number (1-based) of every node."""
    spec = LAWS[law.code]
    h = law.header
    lines: list[str] = []
    lines.append(f"# {spec['title']}")
    lines.append("")
    lines.append(f"Amtliche Fassung von gesetze-im-internet.de, XML-Export (`{h['doknr']}`, builddate `{h['builddate']}`).")
    lines.append("")
    lines.append(f"- Ausfertigung: {h['ausfertigung']}")
    if h.get("fundstelle"):
        lines.append(f"- Fundstelle: {h['fundstelle']}")
    for typ, kommentar in h.get("stand", []):
        lines.append(f"- {typ}: {kommentar}")
    lines.append(f"- Quelle: {spec['url']}")
    lines.append("")
    lines.append("## Struktur")
    lines.append("")
    lines.append(STRUCTURE_NOTE[law.code])
    lines.append("")
    if h.get("textnachweis"):
        lines.append(f"> Amtlicher Textnachweis: {h['textnachweis']}")
        lines.append("")

    marks: dict[str, int] = {}
    for u in law.units:
        if u.kind == "gliederung":
            level = min(1 + u.level.depth, 5)
            lines.append("")
            lines.append(f"{'#' * level} {u.label}")
            marks[u.id] = len(lines)
            lines.append("")
        elif u.kind in ("paragraph", "repealed"):
            lines.append("")
            lines.append(f"###### {u.label}")
            marks[u.id] = len(lines)
            lines.append("")
            if u.blocks:
                for b in u.blocks:
                    lines.append(b)
                    lines.append("")
            if u.footnotes:
                for n in u.footnotes:
                    lines.append(f"> Fußnote: {n}")
                lines.append("")
            if not u.blocks and not u.footnotes:
                lines.append("(weggefallen)")
                lines.append("")
        elif u.kind == "annex":
            lines.append("")
            lines.append(f"## {u.label}")
            marks[u.id] = len(lines)
            lines.append("")
            for b in u.blocks:
                lines.append(b)
                lines.append("")
            for n in u.footnotes:
                lines.append(f"> Fußnote: {n}")
                lines.append("")
    return lines, marks


STRUCTURE_NOTE = {
    "StGB": (
        "Ein Knoten je Paragraph, dazu die Gliederung (Teil → Abschnitt → Titel) als eigene Knoten. "
        "Die Kanten `references` sind die im Text ausdrücklich genannten Paragraphen "
        "(\"§ 242\", \"§§ 211 bis 213\"), `uses_term` verweist auf die Paragraphen, die einen "
        "verwendeten Begriff definieren (§ 11, § 12)."
    ),
    "BtMG": (
        "Ein Knoten je Paragraph und je Anlage (I–III). `references` folgt den im Text genannten "
        "Paragraphen und Anlagen, `cites_section` den ausdrücklichen Verweisungen ins StGB "
        "(\"§ 49 Abs. 1 des Strafgesetzbuches\")."
    ),
}


# ------------------------------------------------------- reference extraction

NUM_RE = re.compile(r"\s*(\d{1,3})([a-z])?(?![A-Za-zÄÖÜäöüß0-9])")
SEP_RE = re.compile(r"\s*(bis|und|oder|sowie|,|/)\s*")
QUAL_RE = re.compile(
    r"\s*,?\s*(Abs\.|Absatz|Absätze|Satz|Sätze|Nr\.|Nummer|Nummern|Buchst\.|Buchstabe|Buchstaben|"
    r"Alt\.|Alternative|Halbsatz|Halbs\.|Var\.|Variante|S\.)\s*"
)
QUAL_VALUE_RE = re.compile(r"\s*(?:[a-z](?![A-Za-zÄÖÜäöüß])|\d{1,3}[a-z]?)(?![A-Za-zÄÖÜäöüß])")
VALUE_SEP_RE = re.compile(r"\s*(?:,|und|oder|bis|sowie)\s*")
SECTION_RE = re.compile(r"§§?")

# words that may legitimately follow a bare paragraph number inside a citation
REF_TAIL = {
    "abs", "absatz", "satz", "nr", "nummer", "buchst", "buchstabe", "buchstaben", "alt",
    "alternative", "halbsatz", "halbs", "var", "variante", "des", "der", "dem", "den",
    "ist", "sind", "war", "waren", "wird", "werden", "kann", "können", "muss", "müssen",
    "gilt", "gelten", "gilt", "bleibt", "bleiben", "anzuwenden", "entsprechend", "sinngemäß",
    "stgb", "btmg", "stpo", "jgg", "gg", "owig", "vstgb", "inso", "bgb", "amg", "waffg",
    "vergehen", "verbrechen", "oder", "und", "sowie", "bis", "i", "s", "d", "h",
}

LAW_NAMES = {
    "Strafgesetzbuch": "stgb",
    "Strafgesetzbuches": "stgb",
    "Strafgesetzbuchs": "stgb",
    "StGB": "stgb",
    "Strafprozessordnung": "stpo",
    "Strafprozeßordnung": "stpo",
    "StPO": "stpo",
    "Betäubungsmittelgesetz": "btmg",
    "Betäubungsmittelgesetzes": "btmg",
    "BtMG": "btmg",
    "Jugendgerichtsgesetz": "jgg",
    "Jugendgerichtsgesetzes": "jgg",
    "JGG": "jgg",
    "Grundgesetz": "gg",
    "Grundgesetzes": "gg",
    "GG": "gg",
    "Völkerstrafgesetzbuch": "vstgb",
    "Völkerstrafgesetzbuches": "vstgb",
    "VStGB": "vstgb",
    "Ordnungswidrigkeitengesetz": "owig",
    "Ordnungswidrigkeitengesetzes": "owig",
    "OWiG": "owig",
    "Waffengesetz": "waffg",
    "Waffengesetzes": "waffg",
    "WaffG": "waffg",
    "Arzneimittelgesetz": "amg",
    "Arzneimittelgesetzes": "amg",
    "AMG": "amg",
    "Tierarzneimittelgesetz": "tamg",
    "Aufenthaltsgesetz": "aufenthg",
    "Aufenthaltsgesetzes": "aufenthg",
    "Asylgesetz": "asylg",
    "Asylgesetzes": "asylg",
    "Bürgerliches Gesetzbuch": "bgb",
    "Bürgerlichen Gesetzbuchs": "bgb",
    "BGB": "bgb",
    "Insolvenzordnung": "inso",
    "InsO": "inso",
    "Abgabenordnung": "ao",
    "AO": "ao",
    "Außenwirtschaftsgesetz": "awg",
    "Außenwirtschaftsgesetzes": "awg",
    "AWG": "awg",
    "Kriegswaffenkontrollgesetz": "krwaffkg",
    "Kriegswaffenkontrollgesetzes": "krwaffkg",
    "Sprengstoffgesetz": "sprengg",
    "Sprengstoffgesetzes": "sprengg",
    "SprengG": "sprengg",
    "Parteiengesetz": "partg",
    "Schwangerschaftskonfliktgesetz": "schkg",
    "Konsumcannabisgesetz": "kcang",
    "Medizinal-Cannabisgesetz": "medcang",
    "Strafvollzugsgesetz": "stvollzg",
    "Gerichtsverfassungsgesetz": "gvg",
    "Zivilprozessordnung": "zpo",
    "Zivilprozeßordnung": "zpo",
    "Strafgesetz": "stgb",
    "Wehrstrafgesetz": "wstg",
    "Wehrstrafgesetzes": "wstg",
    "Anti-Doping-Gesetz": "antidopg",
    "Anti-Doping-Gesetzes": "antidopg",
    "AntiDopG": "antidopg",
    "Bundesjagdgesetz": "bjagd",
    "Bundesjagdgesetzes": "bjagd",
    "Bundespolizeigesetz": "bpolg",
    "Bundespolizeigesetzes": "bpolg",
    "Gesetz über Ordnungswidrigkeiten": "owig",
    "Gesetzes über Ordnungswidrigkeiten": "owig",
    "Rechtshilfe in Strafsachen": "irg",
    "Kontrolle von Kriegswaffen": "krwaffkg",
}

LAW_ALT = "|".join(sorted((re.escape(k) for k in LAW_NAMES), key=len, reverse=True))
LAW_RE = re.compile(r"\s*(?:des|der|dem|den)?\s*(" + LAW_ALT + r")(?![A-Za-zÄÖÜäöüß])")
LAW_MENTION_RE = re.compile(r"(" + LAW_ALT + r")(?![A-Za-zÄÖÜäöüß])")

EXTERNAL_LABEL = {
    "stpo": ("StPO – Strafprozessordnung", "https://www.gesetze-im-internet.de/stpo/"),
    "jgg": ("JGG – Jugendgerichtsgesetz", "https://www.gesetze-im-internet.de/jgg/"),
    "gg": ("GG – Grundgesetz", "https://www.gesetze-im-internet.de/gg/"),
    "vstgb": ("VStGB – Völkerstrafgesetzbuch", "https://www.gesetze-im-internet.de/vstgb/"),
    "owig": ("OWiG – Ordnungswidrigkeitengesetz", "https://www.gesetze-im-internet.de/owig_1968/"),
    "waffg": ("WaffG – Waffengesetz", "https://www.gesetze-im-internet.de/waffg_2002/"),
    "amg": ("AMG – Arzneimittelgesetz", "https://www.gesetze-im-internet.de/amg_1976/"),
    "tamg": ("TAMG – Tierarzneimittelgesetz", "https://www.gesetze-im-internet.de/tamg/"),
    "aufenthg": ("AufenthG – Aufenthaltsgesetz", "https://www.gesetze-im-internet.de/aufenthg_2004/"),
    "asylg": ("AsylG – Asylgesetz", "https://www.gesetze-im-internet.de/asylvfg_1992/"),
    "bgb": ("BGB – Bürgerliches Gesetzbuch", "https://www.gesetze-im-internet.de/bgb/"),
    "inso": ("InsO – Insolvenzordnung", "https://www.gesetze-im-internet.de/inso/"),
    "ao": ("AO – Abgabenordnung", "https://www.gesetze-im-internet.de/ao_1977/"),
    "awg": ("AWG – Außenwirtschaftsgesetz", "https://www.gesetze-im-internet.de/awg_2013/"),
    "krwaffkg": ("KrWaffKontrG – Kriegswaffenkontrollgesetz", "https://www.gesetze-im-internet.de/krwaffkontrg/"),
    "sprengg": ("SprengG – Sprengstoffgesetz", "https://www.gesetze-im-internet.de/sprengg_1976/"),
    "partg": ("PartG – Parteiengesetz", "https://www.gesetze-im-internet.de/partg/"),
    "schkg": ("SchKG – Schwangerschaftskonfliktgesetz", "https://www.gesetze-im-internet.de/schkg/"),
    "kcang": ("KCanG – Konsumcannabisgesetz", "https://www.gesetze-im-internet.de/kcang/"),
    "medcang": ("MedCanG – Medizinal-Cannabisgesetz", "https://www.gesetze-im-internet.de/medcang/"),
    "stvollzg": ("StVollzG – Strafvollzugsgesetz", "https://www.gesetze-im-internet.de/stvollzg/"),
    "gvg": ("GVG – Gerichtsverfassungsgesetz", "https://www.gesetze-im-internet.de/gvg/"),
    "zpo": ("ZPO – Zivilprozessordnung", "https://www.gesetze-im-internet.de/zpo/"),
    "wstg": ("WStG – Wehrstrafgesetz", "https://www.gesetze-im-internet.de/wstg/"),
    "antidopg": ("AntiDopG – Anti-Doping-Gesetz", "https://www.gesetze-im-internet.de/antidopg/"),
    "bjagd": ("BJagdG – Bundesjagdgesetz", "https://www.gesetze-im-internet.de/bjagdg/"),
    "bpolg": ("BPolG – Bundespolizeigesetz", "https://www.gesetze-im-internet.de/bpolg/"),
    "irg": ("IRG – Gesetz über die internationale Rechtshilfe in Strafsachen", "https://www.gesetze-im-internet.de/irg/"),
}


def _consume_qualifiers(text: str, pos: int) -> int:
    while True:
        m = QUAL_RE.match(text, pos)
        if not m:
            return pos
        p = m.end()
        v = QUAL_VALUE_RE.match(text, p)
        if not v:
            return m.end()
        p = v.end()
        while True:
            s = VALUE_SEP_RE.match(text, p)
            if not s:
                break
            v2 = QUAL_VALUE_RE.match(text, s.end())
            if not v2:
                break
            p = v2.end()
        pos = p


def _is_enumerated(text: str, pos: int) -> bool:
    """True when the character at pos opens a list enumeration ("6. aus dem ...")."""
    m = re.match(r"\s*\.\s*([A-Za-zÄÖÜäöüß]+)", text[pos:pos + 24])
    return bool(m and m.group(1)[0].islower())


def _ends_ref(text: str, pos: int) -> bool:
    """Does a bare paragraph number at pos end a citation (vs. start a new clause)?"""
    rest = text[pos:pos + 24]
    if rest == "":
        return True
    if _is_enumerated(text, pos):
        return False
    if re.match(r"\s*([,;:.!?)\]/-])", rest):
        return True
    m = re.match(r"\s+([A-Za-zÄÖÜäöüß]+)", rest)
    if not m:
        return False
    return m.group(1).lower() in REF_TAIL



def _law_before(text: str, pos: int, window: int = 280) -> str | None:
    """The statute most recently named before pos - resolves citations whose law
    name stands earlier in the sentence ("aus der Abgabenordnung: ... § 370")."""
    hits = list(LAW_MENTION_RE.finditer(text[max(0, pos - window):pos]))
    if not hits:
        return None
    return LAW_NAMES[hits[-1].group(1)]

def parse_citations(text: str):
    """Yield (literal, items, law_code_or_None, start_offset) per § citation.

    items is a list of ("sec", num) / ("range", fromnum, tonum) tuples.
    law_code is the statute acronym when the text names one, else None (same law).
    """
    i = 0
    n = len(text)
    while i < n:
        m = SECTION_RE.search(text, i)
        if not m:
            return
        start = m.start()
        plural = m.group(0) == "§§"
        pos = m.end()
        nm = NUM_RE.match(text, pos)
        if not nm:
            i = m.end()
            continue
        first = nm.group(1) + (nm.group(2) or "")
        items = [("sec", first)]
        pos = _consume_qualifiers(text, nm.end())
        while True:
            sep = SEP_RE.match(text, pos)
            if not sep:
                break
            nm2 = NUM_RE.match(text, sep.end())
            if not nm2:
                break
            nxt = nm2.group(1) + (nm2.group(2) or "")
            if sep.group(1) == "bis":
                if items[-1][0] != "sec":
                    break
                items[-1] = ("range", items[-1][1], nxt)
                pos = _consume_qualifiers(text, nm2.end())
                continue
            if _is_enumerated(text, nm2.end()):
                break
            if not plural and not nm2.group(2) and not _ends_ref(text, nm2.end()):
                break
            items.append(("sec", nxt))
            pos = _consume_qualifiers(text, nm2.end())

        law = None
        lm = LAW_RE.match(text, pos)
        if lm:
            law = LAW_NAMES[lm.group(1)]
            pos = lm.end()
        yield text[start:pos].strip(), items, law, start
        i = max(pos, m.end())


_NUMLETTER = "abcdefghijklmnopqrstuvwxyz"


def expand_targets(items):
    """Expand ("sec", x) / ("range", a, b) into plain § number strings."""
    out = []
    for item in items:
        if item[0] == "sec":
            out.append(item[1])
            continue
        _, a, b = item
        ma = re.match(r"(\d+)([a-z]?)$", a)
        mb = re.match(r"(\d+)([a-z]?)$", b)
        if not ma or not mb:
            continue
        n1, s1 = int(ma.group(1)), ma.group(2)
        n2, s2 = int(mb.group(1)), mb.group(2)
        if n2 < n1 or n2 - n1 > 60:
            continue
        if n1 == n2:
            if s1 and s2 and s1 <= s2:
                out.extend(f"{n1}{c}" for c in _NUMLETTER[_NUMLETTER.index(s1):_NUMLETTER.index(s2) + 1])
            elif s1 and not s2:
                out.append(f"{n1}{s1}")
                out.append(str(n1))
            else:
                out.append(str(n1))
                if s2:
                    out.extend(f"{n1}{c}" for c in _NUMLETTER[:_NUMLETTER.index(s2) + 1])
            continue
        for n in range(n1, n2 + 1):
            if n == n1 and s1:
                out.append(f"{n}{s1}")
            elif n == n2 and s2:
                out.append(str(n))
                out.append(f"{n}{s2}")
            else:
                out.append(str(n))
    # stable de-dup
    seen, res = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            res.append(x)
    return res


# --------------------------------------------------------------- term linking

# Curated: the defining § and the wording that marks a use of the defined term.
# Only terms that stay selective (<= TERM_MAX_SECTIONS paragraphs) are linked.
TERM_DEFS = [
    ("StGB", "§ 11", "Angehörige", r"\bAngehörige(?:r|n|s)?\b"),
    ("StGB", "§ 11", "Amtsträger", r"\bAmtsträger(?:n|s)?\b"),
    ("StGB", "§ 11", "Richter", r"\bRichter(?:n|s)?\b"),
    ("StGB", "§ 11", "für den öffentlichen Dienst besonders Verpflichteter",
     r"\bVerpflichtete(?:r|n)?\b"),
    ("StGB", "§ 11", "Unternehmen einer Tat", r"\bUnternehmen einer Tat\b"),
    ("StGB", "§ 12", "Verbrechen", r"\bVerbrechen\b"),
    ("StGB", "§ 12", "Vergehen", r"\bVergehen\b"),
    ("BtMG", "§ 2", "Stoff", r"\bStoff(?:e|en|es)?\b"),
    ("BtMG", "§ 2", "Zubereitung", r"\bZubereitung(?:en)?\b"),
    ("BtMG", "§ 2", "Herstellen", r"\bHerstellen\b|\bherstellen\b|\bherzustellen\b"),
]
TERM_MAX_SECTIONS = 60


# ------------------------------------------------------------------- assembly

def build_semantic(laws: dict[str, Law], marks: dict[str, dict[str, int]]):
    nodes: list[dict] = []
    edges: list[dict] = []
    stats = {
        "citations": 0, "resolved": 0, "dangling": 0, "cross_law": 0,
        "external_citations": 0, "law_mentions": 0, "term_edges": 0,
        "top_dangling": {},
    }
    ext_nodes: dict[str, dict] = {}
    edge_keys: set = set()
    unit_by_key = {}
    for code, law in laws.items():
        for u in law.units:
            if u.kind == "paragraph":
                unit_by_key[(code, u.keys[0])] = u

    for code, law in laws.items():
        spec = LAWS[code]
        doc = spec["doc"]
        h = law.header

        def node(**kw):
            kw.setdefault("file_type", "document")
            kw.setdefault("source_file", doc)
            kw.setdefault("source_location", None)
            kw.setdefault("source_url", spec["url"])
            kw.setdefault("law", code)
            if "line" in kw:
                kw["location"] = f"{doc}:L{kw['line']}"
            nodes.append(kw)

        node(
            id=f"{spec['prefix']}_gesetz",
            label=spec["title"],
            kind="statute",
            source_url=spec["url"],
            wordmark=h.get("jurabk", code),
            stand="; ".join(k for _, k in h.get("stand", []) if k),
            ausfertigung=h.get("ausfertigung", ""),
            xml_builddate=h.get("builddate", ""),
            rationale=(
                f"Amtliche Fassung ({spec['long']}), XML-Export von gesetze-im-internet.de, "
                f"Stand: {'; '.join(k for _, k in h.get('stand', []) if k)}."
            ),
            parent="",
        )

        for u in law.units:
            fields = dict(
                id=u.id,
                label=u.label,
                kind=u.kind,
                source_file=doc,
                source_location=None,
                source_url=spec["url"],
                law=code,
            )
            if u.enbez:
                fields["enbez"] = u.enbez
            if u.titel:
                fields["titel"] = u.titel
            if u.id in marks[code]:
                fields["line"] = marks[code][u.id]
                fields["location"] = f"{doc}:L{marks[code][u.id]}"
            if u.kind == "paragraph":
                fields["absaetze"] = sum(1 for b in u.blocks if re.match(r"^\(\d+[a-z]?\)", b))
                fields["words"] = len(" ".join(u.blocks).split())
                if not u.blocks:
                    fields["status"] = "text empty"
            if u.kind == "repealed":
                fields["status"] = "weggefallen"
            if u.kind == "gliederung":
                fields["gliederungskennzahl"] = u.level.kennzahl
                fields["depth"] = u.level.depth
            node(**fields)

            if u.parent_id:
                edges.append(
                    dict(
                        source=u.id, target=u.parent_id, relation="part_of",
                        confidence="EXTRACTED", source_file=doc, source_location=None,
                        weight=1.0, cite=u.label,
                    )
                )

        # ---- citations inside every paragraph body
        for u in law.units:
            if u.kind not in ("paragraph", "annex"):
                continue
            text = " ".join(u.blocks)
            if not text:
                continue
            seen_targets: dict[tuple[str, str], list[str]] = {}
            for literal, items, law_code, cstart in parse_citations(text):
                stats["citations"] += 1
                targets = expand_targets(items)
                if law_code in (None, spec["prefix"]):
                    for t in targets:
                        tu = unit_by_key.get((code, t))
                        if tu is None:
                            back_law = _law_before(text, cstart)
                            if back_law and back_law != spec["prefix"]:
                                if back_law in ("stgb", "btmg"):
                                    other = "StGB" if back_law == "stgb" else "BtMG"
                                    tu2 = unit_by_key.get((other, t))
                                    if tu2 is not None and tu2.id != u.id:
                                        stats["cross_law"] += 1
                                        seen_targets.setdefault(("references", tu2.id), []).append(literal)
                                        continue
                                else:
                                    ext_id = _external_node(ext_nodes, nodes, back_law, code, doc, u)
                                    seen_targets.setdefault(("cites_law", ext_id), []).append(literal)
                                    continue
                            stats["dangling"] += 1
                            stats["top_dangling"][t] = stats["top_dangling"].get(t, 0) + 1
                            continue
                        if tu.id == u.id:
                            continue
                        stats["resolved"] += 1
                        seen_targets.setdefault(("references", tu.id), []).append(literal)
                elif law_code in ("stgb", "btmg"):
                    other = "StGB" if law_code == "stgb" else "BtMG"
                    for t in targets:
                        tu = unit_by_key.get((other, t))
                        if tu is None:
                            stats["dangling"] += 1
                            stats["top_dangling"][f"{other} {t}"] = stats["top_dangling"].get(f"{other} {t}", 0) + 1
                            continue
                        if tu.id == u.id:
                            continue
                        stats["cross_law"] += 1
                        seen_targets.setdefault(("references", tu.id), []).append(literal)
                else:
                    stats["external_citations"] += 1
                    ext_id = _external_node(ext_nodes, nodes, law_code, code, doc, u)
                    seen_targets.setdefault(("cites_law", ext_id), []).append(literal)

            # annex mentions in BtMG
            if code == "BtMG":
                for m in re.finditer(r"Anlage[n]?\s+(I{1,3}|IV)\b", text):
                    key = m.group(1)
                    target = f"btmg_anlage_{key.lower()}"
                    if target != u.id:
                        seen_targets.setdefault(("references", target), []).append(m.group(0))

            for (relation, target), literals in seen_targets.items():
                key = (u.id, target, relation)
                if key in edge_keys:
                    continue
                edge_keys.add(key)
                edges.append(
                    dict(
                        source=u.id, target=target, relation=relation,
                        confidence="EXTRACTED", source_file=doc, source_location=None,
                        weight=float(len(literals)), cite="; ".join(dict.fromkeys(literals)),
                    )
                )

        # ---- bare law-name mentions (§-less) -> cites_law
        for u in law.units:
            if u.kind not in ("paragraph", "annex"):
                continue
            text = " ".join(u.blocks)
            hits = {}
            for m in LAW_MENTION_RE.finditer(text):
                target = LAW_NAMES[m.group(1)]
                if target == spec["prefix"]:
                    continue
                if target in ("stgb", "btmg"):
                    other = "StGB" if target == "stgb" else "BtMG"
                    tid = f"{LAWS[other]['prefix']}_gesetz"
                    if tid == u.id:
                        continue
                    hits.setdefault(tid, set()).add(m.group(0))
                else:
                    tid = _external_node(ext_nodes, nodes, target, code, doc, u)
                    hits.setdefault(tid, set()).add(m.group(0))
            for tid, literals in hits.items():
                key = (u.id, tid, "cites_law")
                if key in edge_keys:
                    continue
                edge_keys.add(key)
                stats["law_mentions"] += 1
                edges.append(
                    dict(
                        source=u.id, target=tid, relation="cites_law",
                        confidence="EXTRACTED", source_file=doc, source_location=None,
                        weight=float(len(literals)), cite="; ".join(sorted(literals)),
                    )
                )

    # ---- definition-term links (INFERRED, curated, selectivity-capped)
    texts = {}
    for code, law in laws.items():
        for u in law.units:
            if u.kind == "paragraph":
                texts[(code, u.keys[0])] = " ".join(u.blocks)

    for code, def_sec, term, pattern in TERM_DEFS:
        rx = re.compile(pattern)
        def_unit = unit_by_key.get((code, def_sec.lstrip("§ ").strip()))
        if def_unit is None:
            continue
        users = [k for k, txt in texts.items() if k[0] == code and rx.search(txt)]
        stats.setdefault("term_linked", []).append(f"{term} ← {def_sec} ({len(users)} §§)")
        if len(users) > TERM_MAX_SECTIONS:
            stats.setdefault("term_skipped", []).append(f"{term} ({len(users)} §§)")
            continue
        for k in sorted(users):
            u = unit_by_key[k]
            if u.id == def_unit.id:
                continue
            stats["term_edges"] += 1
            edges.append(
                dict(
                    source=u.id, target=def_unit.id, relation="uses_term",
                    confidence="INFERRED", source_file=LAWS[code]["doc"], source_location=None,
                    weight=1.0, cite=term,
                )
            )

    return nodes, edges, stats


def _external_node(ext_nodes, nodes, code, source_law, doc, u):
    """One node per external statute, owned by the corpus file that cites it first."""
    key = f"{source_law}:{code}"
    if key in ext_nodes:
        return ext_nodes[key]["id"]
    label, url = EXTERNAL_LABEL.get(code, (code.upper(), None))
    node = dict(
        id=f"{LAWS[source_law]['prefix']}_ext_{code}",
        label=label,
        file_type="concept",
        kind="external_statute",
        source_file=doc,
        source_location=None,
        source_url=url,
        law=source_law,
        rationale=f"Gesetz außerhalb des Korpus, von {LAWS[source_law]['long']} zitiert.",
    )
    ext_nodes[key] = node
    nodes.append(node)
    return node["id"]


# ------------------------------------------------------------------ readme node

README_ID = "readme_korpus_stgb_btmg"


def add_readme_node(nodes, edges):
    nodes.append(
        dict(
            id=README_ID,
            label="Korpus: StGB + BtMG (graphify)",
            file_type="document",
            source_file="README.md",
            source_location=None,
            source_url=None,
            kind="readme",
            rationale="Korpusbeschreibung: Quellen, Knotensystem, Kantentypen, Rebuild.",
        )
    )
    for target in ("stgb_gesetz", "btmg_gesetz"):
        edges.append(
            dict(
                source=README_ID, target=target, relation="documents",
                confidence="EXTRACTED", source_file="README.md", source_location=None,
                weight=1.0, cite="Korpusbeschreibung",
            )
        )


def readme_text(nodes, edges, stats, laws):
    stgb, btmg = laws["StGB"], laws["BtMG"]
    total = len(edges)
    # graphify merges edges per node pair, so the built graph has one edge per
    # unordered pair; predicting that keeps this README true of graph.json.
    graph_edges = len({frozenset((x["source"], x["target"])) for x in edges})
    units = stgb.units + btmg.units
    para = sum(1 for u in units if u.kind == "paragraph")
    glied = len(stgb.gi) + len(btmg.gi)
    repealed = sum(1 for u in units if u.kind == "repealed")
    ext = sum(1 for x in nodes if x.get("kind") == "external_statute")



    lines = [
        "# StGB + BtMG as a graphify node system",
        "",
        "German Criminal Code (StGB) and Narcotics Act (BtMG) as a queryable graph — "
        f"{len(nodes)} nodes, {graph_edges} edges.",
        "",
        f"Text: amtliche XML-Exporte von gesetze-im-internet.de (StGB `{stgb.header['doknr']}`, "
        f"BtMG `{btmg.header['doknr']}`, builddate `{stgb.header['builddate'][:8]}`) — "
        f"{para} §§, {glied} Gliederungsebenen, {repealed} weggefallene Bereiche, Anlagen I–III, "
        f"{ext} zitierte Fremdgesetze (StPO, OWiG, JGG, AO …).",
        "",
        "## Nodes",
        "",
        "| id | node |",
        "| --- | --- |",
        "| `stgb_p242`, `stgb_p242a` | Paragraph |",
        "| `stgb_g010030010` | Gliederung (Teil/Abschnitt/Titel), digits = amtliche Kennzahl |",
        "| `btmg_anlage_i` … | BtMG Anlagen I–III |",
        "| `stgb_p346_347` | weggefallener Bereich aus `(XXXX) §§ 346 und 347` |",
        "| `stgb_gesetz`, `stgb_ext_stpo` | Gesetz / zitierte Fremdgesetze |",
        "",
        "## Edges",
        "",
        "- `part_of`: § → Abschnitt → Teil → Gesetz",
        "- `references`: im Text genannte §§ („§ 242“, „§§ 211 bis 213“), "
        f"darunter {stats['cross_law']} Verweisungen aus dem BtMG ins StGB",
        "- `cites_law`: zitierte Fremdgesetze (StPO, OWiG, JGG, AO …)",
        "- `uses_term` (INFERRED): § → definierender § (§ 11, § 12 StGB, § 2 BtMG)",
        "",
        "Alle übrigen Kanten sind EXTRACTED; `cite` trägt den Zitatlaut, `weight` die Häufigkeit. "
        "Knoten tragen `enbez`, `titel`, `absaetze`, `words`, `location` (`stgb.md:L3390`).",
        "",
        "## Query",
        "",
        "```",
        "python -m graphify explain \"§ 242 StGB – Diebstahl\" --graph graphify-out/graph.json",
        "python -m graphify query \"Verweisung Betäubungsmittel ins Strafgesetzbuch\" --graph graphify-out/graph.json",
        "python -m graphify path \"§ 242 StGB – Diebstahl\" \"§ 29 BtMG – Straftaten\" --undirected --graph graphify-out/graph.json",
        "```",
        "",
        "`graphify-out/graph.html` = interaktive Ansicht, `graphify-out/GRAPH_REPORT.md` = Audit-Report, "
        "`graphify-out/semantic.json` = die Extraktion selbst.",
        "",
        "## Rebuild",
        "",
        "```",
        "python tools\\build_gesetze_graph.py            # XML -> stgb.md, btmg.md, README.md, semantic.json",
        "python \"<graphify>\\scripts\\graphify_build.py\" build . --semantic graphify-out/semantic.json",
        "python tools\\community_labels.py               # community names from the Abschnitt outline",
        "python \"<graphify>\\scripts\\graphify_build.py\" build . --semantic graphify-out/semantic.json --labels graphify-out/labels.json",
        "```",
        "",
        f"{stats['citations']} citation groups parsed, {stats['dangling']} unresolved and dropped. "
        "Node-system details: docstring of `tools/build_gesetze_graph.py`.",
        "",
    ]
    return "\n".join(lines)

# ----------------------------------------------------------------------- main

def fetch_xml(force=False):
    XML_DIR.mkdir(parents=True, exist_ok=True)
    for code, spec in LAWS.items():
        target = XML_DIR / f"{code}.xml"
        if target.exists() and not force:
            continue
        print(f"fetching {spec['zip']}")
        req = urllib.request.Request(spec["zip"], headers={"User-Agent": "graphify-gesetze/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            blob = resp.read()
        tmp = XML_DIR / f"{code}.zip"
        tmp.write_bytes(blob)
        with zipfile.ZipFile(tmp) as zf:
            name = next(n for n in zf.namelist() if n.lower().endswith(".xml"))
            target.write_bytes(zf.read(name))
        tmp.unlink()
        print(f"  -> {target} ({target.stat().st_size} bytes)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force-fetch", action="store_true")
    ap.add_argument("--stats", action="store_true", help="diagnostics only, write nothing")
    args = ap.parse_args()

    fetch_xml(force=args.force_fetch)

    laws = {code: load_law(code) for code in LAWS}
    marks = {}
    for code, law in laws.items():
        lines, mk = render(law)
        marks[code] = mk
        if not args.stats:
            (ROOT / LAWS[code]["doc"]).write_text("\n".join(lines) + "\n", encoding="utf-8")

    nodes, edges, stats = build_semantic(laws, marks)
    add_readme_node(nodes, edges)

    for code, law in laws.items():
        counts = {}
        for u in law.units:
            counts[u.kind] = counts.get(u.kind, 0) + 1
        print(f"{code}: {len(law.gi)} Gliederungseinheiten, {counts}")
    rel = {}
    for e in edges:
        rel[(e["relation"], e["confidence"])] = rel.get((e["relation"], e["confidence"]), 0) + 1
    print("nodes:", len(nodes), "edges:", len(edges))
    for k in sorted(rel):
        print(f"   {k[0]:<12} {k[1]:<10} {rel[k]}")
    print("citations parsed:", stats["citations"],
          "| resolved:", stats["resolved"],
          "| cross-law:", stats["cross_law"],
          "| external § citations:", stats["external_citations"],
          "| law-name mentions:", stats["law_mentions"],
          "| term edges:", stats["term_edges"])
    print("dangling targets:", stats["dangling"],
          "| top:", sorted(stats["top_dangling"].items(), key=lambda x: -x[1])[:12])
    print("terms linked:", stats.get("term_linked"))
    print("terms skipped (too unselective):", stats.get("term_skipped"))
    if not args.stats:
        (ROOT / "README.md").write_text(readme_text(nodes, edges, stats, laws), encoding="utf-8")

    if args.stats:
        return

    work = ROOT / "graphify-out" / ".work"
    work.mkdir(parents=True, exist_ok=True)
    payload = {
        "nodes": nodes,
        "edges": edges,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    payload_text = json.dumps(payload, ensure_ascii=False, indent=1)
    # Stable copy (survives `build`, which deletes .work) so the build can be re-run
    # with `--semantic graphify-out/semantic.json`.
    (ROOT / "graphify-out").mkdir(parents=True, exist_ok=True)
    (ROOT / "graphify-out" / "semantic.json").write_text(payload_text, encoding="utf-8")
    (work / "semantic.json").write_text(payload_text, encoding="utf-8")
    print(f"wrote {work / 'semantic.json'} and {ROOT / 'graphify-out' / 'semantic.json'}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()

