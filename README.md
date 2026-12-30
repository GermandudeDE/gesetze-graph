# StGB + BtMG as a graphify node system

German Criminal Code (StGB) and Narcotics Act (BtMG) as a queryable graph — 719 nodes, 2095 edges.

Text: amtliche XML-Exporte von gesetze-im-internet.de (StGB `BJNR001270871`, BtMG `BJNR106810981`, builddate `20261221`) — 600 §§, 74 Gliederungsebenen, 10 weggefallene Bereiche, Anlagen I–III, 29 zitierte Fremdgesetze (StPO, OWiG, JGG, AO …).

<img width="836" height="851" alt="image" src="https://github.com/user-attachments/assets/d908906c-f9c7-483a-8460-ee85f68a9052" />


## Nodes

| id | node |
| --- | --- |
| `stgb_p242`, `stgb_p242a` | Paragraph |
| `stgb_g010030010` | Gliederung (Teil/Abschnitt/Titel), digits = amtliche Kennzahl |
| `btmg_anlage_i` … | BtMG Anlagen I–III |
| `stgb_p346_347` | weggefallener Bereich aus `(XXXX) §§ 346 und 347` |
| `stgb_gesetz`, `stgb_ext_stpo` | Gesetz / zitierte Fremdgesetze |

## Edges

- `part_of`: § → Abschnitt → Teil → Gesetz
- `references`: im Text genannte §§ („§ 242“, „§§ 211 bis 213“), darunter 21 Verweisungen aus dem BtMG ins StGB
- `cites_law`: zitierte Fremdgesetze (StPO, OWiG, JGG, AO …)
- `uses_term` (INFERRED): § → definierender § (§ 11, § 12 StGB, § 2 BtMG)

Alle übrigen Kanten sind EXTRACTED; `cite` trägt den Zitatlaut, `weight` die Häufigkeit. Knoten tragen `enbez`, `titel`, `absaetze`, `words`, `location` (`stgb.md:L3390`).

## Query

```
python -m graphify explain "§ 242 StGB – Diebstahl" --graph graphify-out/graph.json
python -m graphify query "Verweisung Betäubungsmittel ins Strafgesetzbuch" --graph graphify-out/graph.json
python -m graphify path "§ 242 StGB – Diebstahl" "§ 29 BtMG – Straftaten" --undirected --graph graphify-out/graph.json
```

`graphify-out/graph.html` = interaktive Ansicht, `graphify-out/GRAPH_REPORT.md` = Audit-Report, `graphify-out/semantic.json` = die Extraktion selbst.

## Rebuild

```
python tools\build_gesetze_graph.py            # XML -> stgb.md, btmg.md, README.md, semantic.json
python "<graphify>\scripts\graphify_build.py" build . --semantic graphify-out/semantic.json
python tools\community_labels.py               # community names from the Abschnitt outline
python "<graphify>\scripts\graphify_build.py" build . --semantic graphify-out/semantic.json --labels graphify-out/labels.json
```

1131 citation groups parsed, 7 unresolved and dropped. Node-system details: docstring of `tools/build_gesetze_graph.py`.

-
You are free to use this however you like, nothing in this repo is new code. 
