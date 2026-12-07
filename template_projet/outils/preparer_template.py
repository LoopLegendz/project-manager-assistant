#!/usr/bin/env python3
"""Prepare le template deck a partir du .pptx corporate brut (charte ICDC).

- supprime TOUTES les slides d'exemple (drop_rel : leurs notes, graphiques, images partent avec) ;
  le design vit dans le masque et les layouts, qui sont conserves intacts ;
- verifie que chaque layout du mapping TYPES existe avec les placeholders (idx) attendus ;
- ecrit <sortie>.pptx (0 slide) et <sortie>.contract.json : le contrat lu par generer_deck.py
  et par l'agent (types de slides, champs, limites).

Si la charte change : adapter UNIQUEMENT la constante TYPES ci-dessous.
Usage : python outils/preparer_template.py <corporate.pptx> <modeles/template_deck.pptx>
"""

import copy
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

from lxml import etree
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER as PP
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn

# Types de slides proposes au LLM -> layout(s) de la charte + champs.
# kind : text (chaine) | body (liste d'items a niveaux) | lines (liste de chaines)
#        | table (liste de lignes) | chart (objet) | image (chemin) | chapters (sommaire)
# idx : idx du placeholder dans le layout ; max : longueur max (caracteres) ou nb max d'items.
TYPES = {
    "cover": {
        "layouts": ["Couverture"],
        "description": "Page de garde.",
        "fields": {
            "title":    {"kind": "text", "idx": 0, "required": True, "max": 80},
            "subtitle": {"kind": "text", "idx": 1, "max": 75},
        },
    },
    "agenda": {
        "layouts": ["Sommaire"],
        "description": "Sommaire. Sans 'chapters', il est construit automatiquement depuis les slides "
                       "'section' du deck (titres + numeros de page).",
        "fields": {
            "title":    {"kind": "text", "idx": 0, "max": 40, "default": "Sommaire"},
            "chapters": {"kind": "chapters", "max": 6, "max_items": 3, "max_chars_title": 28, "max_chars_item": 34,
                         "slots": [[1, 13, 14], [15, 16, 17], [18, 19, 20],
                                   [21, 22, 23], [24, 25, 26], [27, 28, 29]]},
        },
    },
    "section": {
        "layouts": [f"Ouverture de chapitre N°0{i}" for i in range(1, 7)],
        "description": "Ouverture de chapitre (numero automatique 01, 02... ; photo selon le numero).",
        "fields": {
            "title":  {"kind": "text", "idx": 1, "required": True, "max": 60},
            "number": {"kind": "text", "idx": 0, "max": 2},
        },
    },
    "content": {
        "layouts": ["Texte"],
        "description": "Slide de texte : titre, sous-titre, corps a niveaux.",
        "fields": {
            "title":    {"kind": "text", "idx": 0, "required": True, "max": 45},
            "subtitle": {"kind": "text", "idx": 1, "max": 75},
            "body":     {"kind": "body", "idx": 14, "required": True, "max": 10, "max_chars": 620},
        },
    },
    "chart": {
        "layouts": ["Texte + graphique"],
        "description": "Texte a gauche, graphique (bar, column, line, pie) a droite.",
        "fields": {
            "title":    {"kind": "text", "idx": 0, "required": True, "max": 45},
            "subtitle": {"kind": "text", "idx": 1, "max": 75},
            "body":     {"kind": "body", "idx": 13, "max": 8, "max_chars": 450},
            "chart":    {"kind": "chart", "idx": 14, "required": True, "max": 12},
        },
    },
    "table": {
        "layouts": ["Texte + tableau"],
        "description": "Tableau (1re ligne = en-tetes) avec legende optionnelle.",
        "fields": {
            "title":    {"kind": "text", "idx": 0, "required": True, "max": 45},
            "subtitle": {"kind": "text", "idx": 1, "max": 75},
            "table":    {"kind": "table", "idx": 14, "required": True, "max": 8, "max_cols": 6,
                         "max_chars_row": 150, "style": "{793D81CF-94F2-401A-BA57-92F5A7B2D0C5}"},
            "caption":  {"kind": "lines", "idx": 15, "max": 3, "max_chars": 200},
        },
    },
    "photo": {
        "layouts": ["Texte + photo"],
        "description": "Texte a gauche, photo a droite (image obligatoire, chemin relatif au content.json).",
        "fields": {
            "title":    {"kind": "text", "idx": 0, "required": True, "max": 45},
            "subtitle": {"kind": "text", "idx": 1, "max": 75},
            "body":     {"kind": "body", "idx": 16, "max": 5, "max_chars": 240},
            "image":    {"kind": "image", "idx": 15, "required": True},
            "caption":  {"kind": "lines", "idx": 14, "max": 3, "max_chars": 120},
        },
    },
    "highlight": {
        "layouts": ["Texte en exergue sur fond bleu"],
        "description": "Message cle en grand sur fond bleu (citation, decision, chiffre).",
        "fields": {
            "text": {"kind": "text", "idx": 0, "required": True, "max": 110},
        },
    },
    "closing": {
        "layouts": ["Fin"],
        "description": "Slide de fin (logo).",
        "fields": {
            "title": {"kind": "text", "idx": 0, "max": 60, "default": "icdc.caissedesdepots.fr"},
        },
    },
}

BODY_STYLES = {"chapeau": 0, "texte": 1, "titre": 2, "puce": 3, "tiret": 4}


def supprimer_slide(prs, slide):
    rId = prs.part.relate_to(slide.part, RT.SLIDE)
    prs.part.drop_rel(rId)  # supprime la relation ET la part (et ses dependances) a la sauvegarde
    for sldId in list(prs.slides._sldIdLst):
        if sldId.rId == rId:
            prs.slides._sldIdLst.remove(sldId)
            return
    raise RuntimeError(f"slide {slide.slide_id} introuvable dans sldIdLst")


def relever_looks(prs, noms_layouts):
    """Surcharges de mise en forme posees sur les slides d'exemple (et absentes des layouts) :
    ex. couverture et chapitres ICDC = cadre blanc + texte rouge. Pour chaque layout, la 1re slide
    d'exemple qui l'utilise donne, par idx de placeholder : spPr (position/remplissage) et rPr du
    1er run (couleur, gras...). Stocke en XML dans le contrat ; generer_deck.py les reapplique."""
    looks = {}
    for s in prs.slides:
        nom = s.slide_layout.name
        if nom not in noms_layouts or nom in looks:
            continue
        looks[nom] = {}
        for ph in s.placeholders:
            if ph.placeholder_format.type in (PP.FOOTER, PP.SLIDE_NUMBER, PP.DATE):
                continue
            look = {}
            sppr = ph._element.find(qn("p:spPr"))
            if sppr is not None and len(sppr) and sppr.find(".//" + qn("a:blip")) is None:
                look["spPr"] = etree.tostring(sppr, encoding="unicode")
            if ph.has_text_frame and ph.text_frame.paragraphs[0].runs:
                rpr = ph.text_frame.paragraphs[0].runs[0]._r.find(qn("a:rPr"))
                if rpr is not None:
                    rpr = copy.deepcopy(rpr)
                    for a in ("lang", "dirty", "smtClean", "err", "noProof"):
                        rpr.attrib.pop(a, None)
                    if len(rpr) or rpr.attrib:
                        look["rPr"] = etree.tostring(rpr, encoding="unicode")
            if look:
                looks[nom][str(ph.placeholder_format.idx)] = look
    return looks


def idx_attendus(spec):
    for f in spec["fields"].values():
        if "idx" in f:
            yield f["idx"]
        for slot in f.get("slots", []):
            yield from slot


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    entree, sortie = Path(sys.argv[1]), Path(sys.argv[2])
    prs = Presentation(str(entree))
    layouts = {l.name: l for m in prs.slide_masters for l in m.slide_layouts}

    erreurs = []
    for typ, spec in TYPES.items():
        for nom in spec["layouts"]:
            lay = layouts.get(nom)
            if lay is None:
                erreurs.append(f"{typ} : layout {nom!r} absent (disponibles : {sorted(layouts)})")
                continue
            dispo = {ph.placeholder_format.idx for ph in lay.placeholders}
            manquants = sorted(set(idx_attendus(spec)) - dispo)
            if manquants:
                erreurs.append(f"{typ} : layout {nom!r} sans placeholder idx {manquants} (dispo : {sorted(dispo)})")
    if erreurs:
        raise SystemExit("template incompatible avec le mapping TYPES :\n  " + "\n  ".join(erreurs))

    looks = relever_looks(prs, {n for spec in TYPES.values() for n in spec["layouts"]})
    for s in list(prs.slides):
        supprimer_slide(prs, s)
    sortie.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(sortie))

    contrat = {
        "template": sortie.name,
        "source": entree.name,
        "body_styles": BODY_STYLES,
        "types": TYPES,
        "looks": looks,
    }
    cpath = sortie.with_suffix(".contract.json")
    cpath.write_text(json.dumps(contrat, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"OK {sortie} (0 slide, {len(layouts)} layouts) + {cpath.name} ({len(TYPES)} types : {', '.join(TYPES)})")


if __name__ == "__main__":
    main()
