#!/usr/bin/env python3
"""Derive readable community names from graph.json and write graphify-out/labels.json.

Each community is named after the statute outline level (Abschnitt) its paragraphs
mostly belong to. Feed the result back in:

    python tools\\community_labels.py
    python "<graphify>\\scripts\\graphify_build.py" build . --labels graphify-out/labels.json
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "graphify-out"
LEVEL = 2  # 1 = Teil, 2 = Abschnitt, 3 = Titel


def main() -> None:
    graph = json.loads((OUT / "graph.json").read_text(encoding="utf-8"))
    nodes = {n["id"]: n for n in graph["nodes"]}
    edges = graph.get("links") or graph.get("edges") or []

    parent: dict[str, str] = {}
    for e in edges:
        if e.get("relation") == "part_of":
            parent[e["source"]] = e["target"]

    def outline(nid: str) -> str:
        """Nearest enclosing Abschnitt (or Titel for BtMG, which has no Teil level)."""
        seen = nid
        while seen in parent and seen != parent[seen]:
            seen = parent[seen]
            node = nodes.get(seen, {})
            if node.get("kind") == "gliederung" and node.get("depth", 0) <= LEVEL:
                return node.get("label", "")
            if node.get("kind") == "statute":
                break
        return ""

    buckets: dict[int, Counter] = {}
    for nid, node in nodes.items():
        if node.get("kind") not in ("paragraph", "annex"):
            continue
        cid = node.get("community")
        if cid is None:
            continue
        name = outline(nid) or node.get("label", "")
        buckets.setdefault(cid, Counter())[name] += 1

    labels: dict[str, str] = {}
    for cid in sorted({n.get("community") for n in nodes.values() if n.get("community") is not None}):
        counter = buckets.get(cid)
        if not counter:
            labels[str(cid)] = f"Community {cid}: externe Verweisungen"
            continue
        ranked = counter.most_common(2)
        top, count = ranked[0]
        total = sum(counter.values())
        label = top
        if count / total < 0.6 and len(ranked) > 1:
            label = f"{top} + {ranked[1][0]}"
        labels[str(cid)] = label

    (OUT / "labels.json").write_text(json.dumps(labels, ensure_ascii=False, indent=1), encoding="utf-8")
    for cid in sorted(labels, key=int):
        print(f"  {cid:>3}  {labels[cid]}")
    print(f"wrote {OUT / 'labels.json'}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
