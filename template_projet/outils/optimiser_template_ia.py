#!/usr/bin/env python3
"""Rend un .pptx corporate (charte) directement exploitable par une IA, sans toucher au design.

Entree : le .pptx de la charte tel que livre (slides d'exemple, consignes « [Arial bold 35 pt] »,
placeholders nommes « Espace reserve du texte 10 » en double, decors poses sur les slides).
Sortie : un .pptx « source IA » dont les layouts se suffisent a eux-memes :

  1. surcharges des slides d'exemple (cadre, position, couleur) integrees aux layouts : une slide
     creee par add_slide(layout) a directement le bon rendu ;
  2. decors poses AU-DESSUS de la photo sur les slides d'exemple (layouts de SURCOUCHES) deplaces dans
     le layout sous le nom « SURCOUCHE n » : generer_deck.py les repose au-dessus de la photo inseree
     (un layout est toujours dessine sous le contenu de la slide, d'ou cette convention) ;
  3. placeholders renommes d'apres les champs du contrat (title, subtitle, body, chart, table, image,
     caption, chapter1_number...) : noms uniques et stables, identiques a ceux du content.json ;
  4. textes d'invite remplaces par la consigne du champ (nom JSON + limite de longueur) ;
  5. decors du layout nommes « DECOR ... » et marques decoratifs (accessibilite, ignores par l'IA) ;
  6. toutes les slides d'exemple supprimees (drop_rel) : 0 slide, aucune consigne a recopier.

Le mapping champs -> idx vient de TYPES (preparer_template.py) : une seule source de verite.
Enchainement :
  python outils/optimiser_template_ia.py "Template Groupe.pptx" "Template Groupe - IA.pptx"
  python outils/preparer_template.py "Template Groupe - IA.pptx" modeles/template_groupe.pptx
"""

import copy
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lxml import etree  # noqa: E402
from pptx import Presentation  # noqa: E402
from pptx.enum.shapes import PP_PLACEHOLDER as PP  # noqa: E402
from pptx.oxml.ns import qn  # noqa: E402

from preparer_template import (BODY_STYLES, DEFAUT_LAYOUT, PREFIXE_SURCOUCHE, TYPES,  # noqa: E402
                               relever_looks, supprimer_slide)

# Layouts dont les decors recouvrent la photo : ces decors sont sur les slides d'exemple, pas dans le
# layout. Ils deviennent des SURCOUCHES du layout (cf. docstring, point 2).
SURCOUCHES = {"Texte en exergue avec photo", "Photo avec légende"}

R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
ORDRE_SPPR = ["xfrm", "custGeom", "prstGeom", "noFill", "solidFill", "gradFill", "blipFill", "pattFill",
              "grpFill", "ln", "effectLst", "effectDag", "scene3d", "sp3d", "extLst"]
REMPLISSAGES = {"noFill", "solidFill", "gradFill", "blipFill", "pattFill", "grpFill"}
URI_DECORATIF = "{C183D7F6-B498-43B3-948B-1728B52AA6E4}"
NS_DECORATIF = "http://schemas.microsoft.com/office/drawing/2017/decorative"

LIBELLES = {"title": "Titre", "subtitle": "Sous-titre", "body": "Corps de texte", "chart": "Graphique",
            "table": "Tableau", "caption": "Légende", "image": "Photo", "text": "Message clé",
            "number": "Numéro de chapitre (automatique)"}
CONSIGNES_BODY = {  # niveau -> consigne (style du content.json)
    "chapeau": "phrase d'introduction",
    "texte": "texte courant",
    "titre": "titre de paragraphe (numéroté)",
    "puce": "puce (style par défaut)",
    "tiret": "tiret : sous-point",
}


# ---------------------------------------------------------------- utilitaires XML

def local(el):
    return etree.QName(el).localname


def fusionner_sppr(cible, source):
    """Fusionne les enfants de source dans cible (meme balise ou meme famille remplacee), ordre OOXML."""
    for el in source:
        nom = local(el)
        famille = REMPLISSAGES if nom in REMPLISSAGES else {"custGeom", "prstGeom"} if nom.endswith("Geom") else {nom}
        for ancien in [e for e in cible if local(e) in famille]:
            cible.remove(ancien)
        rang = ORDRE_SPPR.index(nom) if nom in ORDRE_SPPR else len(ORDRE_SPPR)
        pos = next((i for i, e in enumerate(cible)
                    if (ORDRE_SPPR.index(local(e)) if local(e) in ORDRE_SPPR else len(ORDRE_SPPR)) > rang), len(cible))
        cible.insert(pos, copy.deepcopy(el))


def fusionner_rpr_niveau1(ph_el, rpr_xml):
    """rPr releve sur la slide d'exemple -> defRPr du niveau 1 du lstStyle du placeholder de layout."""
    rpr = etree.fromstring(rpr_xml)
    txbody = ph_el.find(qn("p:txBody"))
    lst = txbody.find(qn("a:lstStyle"))
    if lst is None:
        lst = etree.SubElement(txbody, qn("a:lstStyle"))
        txbody.remove(lst)
        txbody.insert(1, lst)  # apres bodyPr
    lvl1 = lst.find(qn("a:lvl1pPr"))
    if lvl1 is None:
        lvl1 = etree.Element(qn("a:lvl1pPr"))
        lst.insert(0, lvl1)
    defrpr = lvl1.find(qn("a:defRPr"))
    if defrpr is None:
        defrpr = etree.Element(qn("a:defRPr"))
        ext = lvl1.find(qn("a:extLst"))
        (ext.addprevious(defrpr) if ext is not None else lvl1.append(defrpr))
    for k, v in rpr.attrib.items():
        defrpr.set(k, v)
    for el in rpr:
        for ancien in defrpr.findall(el.tag):
            defrpr.remove(ancien)
        defrpr.append(copy.deepcopy(el))


def marquer_decoratif(el, nom):
    cnvpr = next(el.iter(qn("p:cNvPr")))
    cnvpr.set("name", nom)
    cnvpr.attrib.pop("descr", None)
    ext_lst = cnvpr.find(qn("a:extLst"))
    if ext_lst is None:
        ext_lst = etree.SubElement(cnvpr, qn("a:extLst"))
    if not any(e.get("uri") == URI_DECORATIF for e in ext_lst):
        ext = etree.SubElement(ext_lst, qn("a:ext"), uri=URI_DECORATIF)
        etree.SubElement(ext, f"{{{NS_DECORATIF}}}decorative", nsmap={"adec": NS_DECORATIF}).set("val", "1")


def ecrire_invite(ph_el, lignes):
    """Remplace le texte d'invite du placeholder de layout par lignes [(texte, niveau)], en gardant
    pPr/rPr des paragraphes existants (meme niveau si possible) pour conserver l'apercu du layout."""
    txbody = ph_el.find(qn("p:txBody"))
    if txbody is None:
        return
    anciens = txbody.findall(qn("a:p"))
    modeles = {}
    for p in anciens:
        ppr = p.find(qn("a:pPr"))
        modeles.setdefault(int(ppr.get("lvl", 0)) if ppr is not None else 0, p)
    for p in anciens:
        txbody.remove(p)
    for texte, niveau in lignes:
        src = modeles.get(niveau, anciens[0] if anciens else etree.Element(qn("a:p")))
        p = etree.SubElement(txbody, qn("a:p"))
        ppr = src.find(qn("a:pPr"))
        ppr = copy.deepcopy(ppr) if ppr is not None else etree.Element(qn("a:pPr"))
        if niveau:
            ppr.set("lvl", str(niveau))
        else:
            ppr.attrib.pop("lvl", None)
        if len(ppr) or ppr.attrib:
            p.append(ppr)
        r = etree.SubElement(p, qn("a:r"))
        rpr0 = next(iter(src.iter(qn("a:rPr"))), None)
        rpr = copy.deepcopy(rpr0) if rpr0 is not None else etree.Element(qn("a:rPr"))
        for a in ("dirty", "err", "smtClean", "noProof"):
            rpr.attrib.pop(a, None)
        rpr.set("lang", "fr-FR")
        r.append(rpr)
        etree.SubElement(r, qn("a:t")).text = texte


# ---------------------------------------------------------------- consignes par champ

def consigne(nom, f):
    lib = LIBELLES.get(nom, nom)
    kind = f["kind"]
    if kind == "text":
        return [(f'{lib} — champ "{nom}" ({f["max"]} car. max)', 0)]
    if kind == "lines":
        return [(f'{lib} — champ "{nom}" : 1re ligne = titre', 0),
                (f'lignes suivantes = description ({f["max"]} lignes, {f["max_chars"]} car. max au total)', 1)]
    if kind == "body":
        lignes = [(f'Niveau {n + 1} — "{s}" : {CONSIGNES_BODY[s]}', n) for s, n in BODY_STYLES.items()]
        t, n = lignes[0]
        lignes[0] = (f'{t} [champ "{nom}" : {f["max"]} items, {f["max_chars"]} car. max]', n)
        return lignes
    if kind == "chart":
        return [(f'{lib} — champ "{nom}" : bar, column, line ou pie ({f["max"]} catégories max)', 0)]
    if kind == "table":
        return [(f'{lib} — champ "{nom}" : 1re ligne = en-têtes ({f["max"]} lignes, {f["max_cols"]} colonnes max)', 0)]
    if kind == "image":
        return [(f'{lib} — champ "{nom}" : chemin d\'image relatif au content.json', 0)]
    return [(lib, 0)]


def plan_placeholders(spec):
    """-> {idx: (nom, consigne | None)} pour un type de slide."""
    plan = {}
    for nom, f in spec["fields"].items():
        if f["kind"] == "chapters":
            for n, (i_num, i_titre, i_pages) in enumerate(f["slots"], 1):
                plan[i_num] = (f"chapter{n}_number", [(f"{n:02d}", 0)])
                plan[i_titre] = (f"chapter{n}_text",
                                 [(f'Chapitre {n:02d} ({f["max_chars_title"]} car. max)', 0)]
                                 + [(f'Titre de slide ({f["max_chars_item"]} car. max)', 1)] * f["max_items"])
                plan[i_pages] = (f"chapter{n}_pages", [("N°", 0)] + [("N°", 1)] * f["max_items"])
        elif "idx" in f:
            # le texte du layout EST la valeur par defaut (URL de fin) ou le visuel (« 01 ».. « 06 »)
            garder = f.get("default") == DEFAUT_LAYOUT or nom == "number"
            plan[f["idx"]] = (nom, None if garder else consigne(nom, f))
    return plan


NOMS_PIED = {PP.FOOTER: ("footer", [("Pied de page — champ \"footer\" (défaut : deck_title)", 0)]),
             PP.SLIDE_NUMBER: ("slide_number", None), PP.DATE: ("date", None)}


# ---------------------------------------------------------------- traitement

def main():
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    entree, sortie = Path(sys.argv[1]), Path(sys.argv[2])
    prs = Presentation(str(entree))
    layouts = {l.name: l for m in prs.slide_masters for l in m.slide_layouts}
    rapport = []

    # 1. surcharges des slides d'exemple -> layouts
    for nom_layout, par_idx in relever_looks(prs, set(layouts)).items():
        lay = layouts[nom_layout]
        for idx, look in par_idx.items():
            ph = next(p for p in lay.placeholders if p.placeholder_format.idx == int(idx))
            if "spPr" in look:
                fusionner_sppr(ph._element.find(qn("p:spPr")), etree.fromstring(look["spPr"]))
            if "rPr" in look:
                fusionner_rpr_niveau1(ph._element, look["rPr"])
            rapport.append(f"surcharge integree : {nom_layout} idx {idx} ({', '.join(look)})")

    # 2. decors au-dessus de la photo -> SURCOUCHES du layout
    vus = set()
    for s in prs.slides:
        nom_layout = s.slide_layout.name
        if nom_layout not in SURCOUCHES or nom_layout in vus:
            continue
        vus.add(nom_layout)
        lay = s.slide_layout
        photo = next(p for p in lay.placeholders if p.placeholder_format.type == PP.PICTURE)
        ancre = photo._element
        ids = [int(e.get("id")) for e in lay.shapes._spTree.iter(qn("p:cNvPr"))]
        for n, sh in enumerate([sh for sh in s.shapes if not sh.is_placeholder], 1):
            el = copy.deepcopy(sh._element)
            if any(k.startswith(R_NS) for e in el.iter() for k in e.attrib):
                raise SystemExit(f"{nom_layout} : decor {sh.name!r} avec relation (image ?) : non supporte")
            ids.append(max(ids) + 1)
            next(el.iter(qn("p:cNvPr"))).set("id", str(ids[-1]))
            marquer_decoratif(el, f"{PREFIXE_SURCOUCHE} {n} - {sh.name}")
            ancre.addnext(el)
            ancre = el
        rapport.append(f"surcouches : {nom_layout} ({n} formes reposees au-dessus de la photo)")
    manquants = SURCOUCHES - vus
    if manquants:
        raise SystemExit(f"pas de slide d'exemple pour les layouts {sorted(manquants)} : surcouches introuvables")

    # 3-4-5. noms, consignes, decors
    par_layout = {}
    for typ, spec in TYPES.items():
        for nom_layout in spec["layouts"]:
            par_layout.setdefault(nom_layout, {}).update(plan_placeholders(spec))
    for nom_layout, lay in layouts.items():
        plan = par_layout.get(nom_layout, {})
        if not plan:
            rapport.append(f"layout hors contrat (non modifie) : {nom_layout}")
        n_decor = 0
        for sh in lay.shapes:
            if sh.is_placeholder:
                pf = sh.placeholder_format
                nom, invite = plan.get(pf.idx) or NOMS_PIED.get(pf.type) or (None, None)
                if nom is None:
                    continue
                next(sh._element.iter(qn("p:cNvPr"))).set("name", nom)
                if invite:
                    ecrire_invite(sh._element, invite)
            elif not sh.name.startswith(PREFIXE_SURCOUCHE):
                n_decor += 1
                marquer_decoratif(sh._element, f"DECOR {n_decor} - {sh.name}")

    # 6. slides d'exemple supprimees
    n_slides = len(prs.slides._sldIdLst)
    for s in list(prs.slides):
        supprimer_slide(prs, s)
    rapport.append(f"{n_slides} slides d'exemple supprimees")

    cp = prs.core_properties
    cp.title = f"{entree.stem} — modèle optimisé IA"
    cp.subject = "Modèle de présentation sans slide : créer chaque slide depuis un layout et remplir ses placeholders"
    cp.comments = ("Placeholders nommés comme les champs du content.json (title, body, chart...). "
                   "« SURCOUCHE » : à reposer au-dessus de la photo. « DECOR » : décor de la charte.")
    sortie.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(sortie))
    print("\n".join(rapport))
    print(f"OK {sortie} (0 slide, {len(layouts)} layouts)")


if __name__ == "__main__":
    main()
