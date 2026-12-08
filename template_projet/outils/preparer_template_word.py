#!/usr/bin/env python3
"""Prépare le template Word à partir du .docx corporate brut (charte Groupe, ex. « Template Groupe.docx »).

- supprime TOUT le contenu d'exemple du corps (paragraphes, tableaux) : le document de sortie
  ne contiendra que le contenu ajouté par produire_livrable.py ;
- conserve intacts : styles (CdD_*, titres, puces...), en-têtes/pieds de page, sections (sectPr),
  numérotation, thèmes — c'est toute la charte ;
- injecte des espacements (w:spacing) dans Normal et les styles CdDTitre1/2/3 : la charte corporate
  ne définit aucun espacement, le rendu markdown serait sinon entièrement « collé » ;
- redirige le sectPr final vers les plus petites parties header/footer (pied standard « Interne »,
  sans tableau) : le dernier sectPr du document corporate référence parfois un pied XXL (grande image,
  ligne de 1770 twips) ;
- écrit <sortie>.docx (corps vide, charte conservée).

Si la charte change : déposer le nouveau .docx corporate et relancer.
Usage (depuis la racine du projet) :
    ./py.bat outils/preparer_template_word.py "<chemin>/Template Groupe.docx" modeles/template_word.docx
"""

import copy
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

# Alias de styles : officecli (add --type markdown) référence les styleId built-in
# Heading1/Heading2/Heading3 pour les titres ATX. On duplique les styles CdD de la charte
# sous ces styleId -> les titres rendus ont la typographie Groupe (et alimentent la TM).
ALIAS_STYLES = {
    "Heading1": ("heading 1", "CdDTitre1"),
    "Heading2": ("heading 2", "CdDTitre2"),
    "Heading3": ("heading 3", "CdDTitre3"),
}

# Espacements injectés car la charte corporate n'en définit aucun (contenu sinon collé) :
# valeurs en twentièmes de point (after=160 -> 8 pt), line en 240èmes (276 -> 1,15 interligne).
ESPACEMENTS = {
    "Normal":    {"after": "160", "line": "276", "lineRule": "auto"},
    "CdDTitre1": {"before": "360", "after": "120"},
    "CdDTitre2": {"before": "280", "after": "100"},
    "CdDTitre3": {"before": "200", "after": "80"},
}
KEEPNEXT_TITRES = {"CdDTitre1", "CdDTitre2", "CdDTitre3"}  # titre jamais orphelin en bas de page

# balises qui doivent suivre w:spacing dans l'ordre du schéma w:pPr
_APRES_SPACING = {qn("w:ind"), qn("w:contextualSpacing"), qn("w:jc"), qn("w:outlineLvl"),
                  qn("w:rPr"), qn("w:sectPr"), qn("w:pPrChange")}


def ajuster_spacements(doc: Document) -> list[str]:
    """Injecte w:spacing (et keepNext pour les titres) dans Normal + CdDTitre1/2/3.

    Doit être appelé AVANT ajouter_alias_styles pour que les alias Heading1/2/3 en héritent."""
    styles_el = doc.styles.element
    modifies = []
    for sid, attrs in ESPACEMENTS.items():
        st = next((s for s in styles_el.findall(qn("w:style"))
                   if s.get(qn("w:styleId")) == sid), None)
        if st is None:
            continue
        ppr = st.find(qn("w:pPr"))
        if ppr is None:
            ppr = OxmlElement("w:pPr")
            st.insert(0, ppr)
        if sid in KEEPNEXT_TITRES and ppr.find(qn("w:keepNext")) is None:
            ppr.insert(0, OxmlElement("w:keepNext"))
        sp = ppr.find(qn("w:spacing"))
        if sp is None:
            sp = OxmlElement("w:spacing")
            pos = next((i for i, ch in enumerate(ppr) if ch.tag in _APRES_SPACING), len(ppr))
            ppr.insert(pos, sp)
        for k, v in attrs.items():
            sp.set(qn("w:" + k), v)
        modifies.append(sid)
    return modifies


def repointer_entetes_pieds(doc: Document) -> list[str]:
    """Redirige le sectPr final vers les plus petites parties header/footer.

    Après vider_corps, le sectPr restant est celui de la DERNIERE section du document corporate,
    qui peut référencer un pied de page XXL (grande image, ligne de 1770 twips). On choisit la plus
    petite partie header, et la plus petite partie footer SANS tableau (pied standard « Interne »)."""
    sectPr = doc.element.body.find(qn("w:sectPr"))
    if sectPr is None:
        return []

    def choisir(kind: str, sans_table: bool = False):
        best = None
        for rid, rel in doc.part.rels.items():
            if not rel.reltype.endswith("/" + kind):
                continue
            blob = rel.target_part.blob
            if sans_table and b"<w:tbl>" in blob:
                continue
            if best is None or len(blob) < best[0]:
                best = (len(blob), rid)
        return best[1] if best else None

    hr = choisir("header")
    fr = choisir("footer", sans_table=True)
    for tag in ("w:headerReference", "w:footerReference", "w:titlePg"):
        for el in sectPr.findall(qn(tag)):
            sectPr.remove(el)
    pos = 0
    for rid, tag in ((hr, "w:headerReference"), (fr, "w:footerReference")):
        if rid is None:
            continue
        el = OxmlElement(tag)
        el.set(qn("w:type"), "default")
        el.set(qn("r:id"), rid)
        sectPr.insert(pos, el)
        pos += 1
    return [r for r in (hr, fr) if r]


def vider_corps(doc: Document) -> int:
    """Supprime tous les éléments du corps sauf le sectPr final. Retourne le nb supprimé."""
    body = doc.element.body
    n = 0
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            continue
        body.remove(child)
        n += 1
    return n


def ajouter_alias_styles(doc: Document) -> list[str]:
    """Duplique les styles CdD de la charte sous les styleId attendus par officecli."""
    styles_el = doc.styles.element
    ajoutes = []
    for alias_id, (alias_name, base_id) in ALIAS_STYLES.items():
        base = None
        for st in styles_el.findall(qn("w:style")):
            if st.get(qn("w:styleId")) == base_id:
                base = st
                break
        if base is None:
            continue
        new = copy.deepcopy(base)
        new.set(qn("w:styleId"), alias_id)
        name_el = new.find(qn("w:name"))
        if name_el is not None:
            name_el.set(qn("w:val"), alias_name)
        link = new.find(qn("w:link"))
        if link is not None:
            new.remove(link)
        styles_el.append(new)
        ajoutes.append(alias_id)
    return ajoutes


def main_test() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2])
    if not src.is_file():
        print(f"ERREUR : template source introuvable : {src}")
        return 1
    doc = Document(str(src))
    n_styles = len(doc.styles)
    n_sections = len(doc.sections)
    supprimes = vider_corps(doc)
    espacements = ajuster_spacements(doc)  # avant les alias : Heading1/2/3 en héritent
    alias = ajouter_alias_styles(doc)
    entetes_pieds = repointer_entetes_pieds(doc)
    dst.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dst))
    # contrôle : le fichier produit est un docx valide au corps vide, charte conservée
    check = Document(str(dst))
    corps_vide = all(not p.text.strip() for p in check.paragraphs) and len(check.tables) == 0
    print(f"OK : {dst} ({dst.stat().st_size} octets) — {supprimes} éléments d'exemple supprimés, "
          f"{n_styles} styles et {n_sections} section(s) conservés, alias officecli : {alias}, "
          f"espacements injectés : {espacements}, header/footer retenus : {entetes_pieds}, "
          f"corps vide : {corps_vide}")
    return 0 if corps_vide else 1


if __name__ == "__main__":
    sys.exit(main_test())
