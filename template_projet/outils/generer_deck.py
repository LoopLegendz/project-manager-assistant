#!/usr/bin/env python3
"""Genere un deck .pptx a la charte depuis un content.json, SANS cloner de slides.

Chaque slide est creee par add_slide(layout) puis ses placeholders sont remplis par idx :
le design (fonds, images, bandeaux, logos, marquage) est herite du masque et des layouts,
le package reste coherent par construction (aucune part copiee, aucune slide supprimee).

Le contrat (types de slides, champs, limites) est lu dans <template>.contract.json, produit par
preparer_template.py. Le content.json est valide strictement : toute erreur est listee avec
son chemin (slides[3].body[2]...) pour que l'agent corrige et relance.

content.json :
  {"deck_title": "...", "footer": "texte de pied de page (defaut: deck_title)",
   "slides": [{"type": "cover", "title": "...", "subtitle": "..."},
              {"type": "content", "title": "...", "body": ["puce", {"text": "...", "style": "chapeau"}]},
              ...]}

Usage : python outils/generer_deck.py <content.json> <sortie.pptx> <template.pptx>
"""

import copy
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

from lxml import etree
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.dml import MSO_THEME_COLOR
from pptx.enum.lang import MSO_LANGUAGE_ID
from pptx.enum.shapes import PP_PLACEHOLDER as PP
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

CHARTS = {"bar": XL_CHART_TYPE.BAR_CLUSTERED, "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
          "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE}
SANS_SOMMAIRE = {"cover", "agenda", "section", "closing"}  # slides non listees dans un sommaire auto


# ---------------------------------------------------------------- validation

def item_body(item, styles):
    """-> (texte, niveau) ; leve ValueError si invalide."""
    if isinstance(item, str):
        return item, styles["puce"]
    if isinstance(item, dict) and isinstance(item.get("text"), str) and set(item) <= {"text", "style"}:
        style = item.get("style", "puce")
        if style not in styles:
            raise ValueError(f"style {style!r} inconnu (valides : {sorted(styles)})")
        return item["text"], styles[style]
    raise ValueError('item attendu : "texte" ou {"text": "...", "style": "chapeau|texte|titre|puce|tiret"}')


def valider(content, contrat, base_dir):
    err = []
    types, styles = contrat["types"], contrat["body_styles"]
    if not isinstance(content, dict):
        return ["la racine doit etre un objet"]
    for k in set(content) - {"deck_title", "footer", "slides"}:
        err.append(f"cle racine inconnue {k!r} (valides : deck_title, footer, slides)")
    if not isinstance(content.get("deck_title"), str) or not content["deck_title"].strip():
        err.append("deck_title (chaine non vide) obligatoire")
    if "footer" in content and not isinstance(content["footer"], str):
        err.append("footer doit etre une chaine")
    slides = content.get("slides")
    if not isinstance(slides, list) or not slides:
        return err + ["slides (liste non vide) obligatoire"]

    for i, s in enumerate(slides):
        at = f"slides[{i}]"
        if not isinstance(s, dict) or s.get("type") not in types:
            err.append(f"{at}.type invalide {s.get('type') if isinstance(s, dict) else s!r} "
                       f"(valides : {', '.join(types)})")
            continue
        champs = types[s["type"]]["fields"]
        for k in set(s) - set(champs) - {"type"}:
            err.append(f"{at} ({s['type']}) : champ inconnu {k!r} (valides : {', '.join(champs)})")
        for nom, f in champs.items():
            v, p = s.get(nom), f"{at}.{nom}"
            if v is None:
                if f.get("required"):
                    err.append(f"{p} obligatoire pour le type {s['type']}")
                continue
            kind = f["kind"]
            if kind == "text":
                if not isinstance(v, str):
                    err.append(f"{p} doit etre une chaine")
                elif len(v) > f["max"]:
                    err.append(f"{p} trop long ({len(v)} > {f['max']} caracteres) : raccourcir")
            elif kind in ("body", "lines"):
                if not isinstance(v, list) or not v:
                    err.append(f"{p} doit etre une liste non vide")
                    continue
                if len(v) > f["max"]:
                    err.append(f"{p} : {len(v)} items > {f['max']} : scinder sur 2 slides")
                total = 0
                for j, it in enumerate(v):
                    try:
                        txt = item_body(it, styles)[0] if kind == "body" else it
                        if not isinstance(txt, str):
                            raise ValueError("chaine attendue")
                        total += len(txt)
                    except ValueError as e:
                        err.append(f"{p}[{j}] : {e}")
                if total > f["max_chars"]:
                    err.append(f"{p} trop long ({total} > {f['max_chars']} caracteres au total) : "
                               "raccourcir ou scinder sur 2 slides")
            elif kind == "table":
                if (not isinstance(v, list) or len(v) < 2
                        or not all(isinstance(r, list) and r for r in v)):
                    err.append(f"{p} : liste de lignes attendue (1re ligne = en-tetes, au moins 1 ligne de donnees)")
                    continue
                if len(v) > f["max"]:
                    err.append(f"{p} : {len(v)} lignes > {f['max']} (en-tete compris) : scinder")
                ncol = len(v[0])
                if ncol > f["max_cols"]:
                    err.append(f"{p} : {ncol} colonnes > {f['max_cols']}")
                # limite PAR CELLULE (les colonnes sont au prorata du contenu : une longue cellule
                # tombe dans une colonne large) + total par ligne pour borner la hauteur de la slide
                lim_cell = f["max_chars_cell"]
                lim_row = f["max_chars_row"]
                for j, r in enumerate(v):
                    if len(r) != ncol:
                        err.append(f"{p}[{j}] : {len(r)} cellules, {ncol} attendues (comme l'en-tete)")
                    for c in r:
                        if not isinstance(c, (str, int, float)) or len(str(c)) > lim_cell:
                            err.append(f"{p}[{j}] : cellule invalide ou > {lim_cell} caracteres : {c!r}")
                    if sum(len(str(c)) for c in r) > lim_row:
                        err.append(f"{p}[{j}] : ligne trop longue ({sum(len(str(c)) for c in r)} > "
                                   f"{lim_row} caracteres au total) : raccourcir")
            elif kind == "chart":
                err += valider_chart(v, p, f)
            elif kind == "image":
                if not isinstance(v, str) or not (base_dir / v).is_file():
                    err.append(f"{p} : fichier image introuvable {v!r} (chemin relatif au content.json)")
            elif kind == "chapters":
                if not isinstance(v, list) or not v or len(v) > f["max"]:
                    err.append(f"{p} : liste de 1 a {f['max']} chapitres attendue")
                    continue
                for j, ch in enumerate(v):
                    ok = (isinstance(ch, dict) and isinstance(ch.get("title"), str)
                          and set(ch) <= {"title", "items"}
                          and isinstance(ch.get("items", []), list)
                          and all(isinstance(x, str) for x in ch.get("items", []))
                          and len(ch.get("items", [])) <= f["max_items"])
                    if not ok:
                        err.append(f'{p}[{j}] : {{"title": "...", "items": [max {f["max_items"]} chaines]}} attendu')
                    elif (len(ch["title"]) > f["max_chars_title"]
                          or any(len(x) > f["max_chars_item"] for x in ch.get("items", []))):
                        err.append(f"{p}[{j}] trop long : titre <= {f['max_chars_title']} caracteres, "
                                   f"items <= {f['max_chars_item']} caracteres")
    return err


def valider_chart(v, p, f):
    if not isinstance(v, dict) or set(v) - {"type", "categories", "series", "number_format"}:
        return [f'{p} : {{"type", "categories", "series": [{{"name", "values"}}], "number_format"?}} attendu']
    err = []
    if v.get("type") not in CHARTS:
        err.append(f"{p}.type : {v.get('type')!r} (valides : {', '.join(CHARTS)})")
    cats = v.get("categories")
    if not isinstance(cats, list) or not cats or len(cats) > f["max"]:
        err.append(f"{p}.categories : liste de 1 a {f['max']} libelles")
        return err
    series = v.get("series")
    if not isinstance(series, list) or not series or len(series) > 6:
        return err + [f"{p}.series : liste de 1 a 6 series"]
    if v.get("type") == "pie" and len(series) != 1:
        err.append(f"{p} : un camembert (pie) n'a qu'une serie")
    for j, se in enumerate(series):
        vals = se.get("values") if isinstance(se, dict) else None
        if (not isinstance(se, dict) or not isinstance(se.get("name"), str) or not isinstance(vals, list)
                or len(vals) != len(cats)
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in vals)):
            err.append(f"{p}.series[{j}] : {{\"name\": \"...\", \"values\": [{len(cats)} nombres]}} attendu")
    return err


# ---------------------------------------------------------------- remplissage

def ecrire(tf, lignes):
    """lignes : [(texte, niveau)] -> un paragraphe par ligne, style herite du layout par niveau."""
    for i, (texte, niveau) in enumerate(lignes):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.text = texte
        p.level = niveau
        for r in p.runs:
            r.font.language_id = MSO_LANGUAGE_ID.FRENCH


def appliquer_look(ph, look, avec_rpr):
    """Reapplique les surcharges des slides d'exemple (spPr : cadre/position ; rPr : couleur/gras)."""
    if not look:
        return
    if "spPr" in look:
        ancien = ph._element.find(qn("p:spPr"))
        ancien.getparent().replace(ancien, etree.fromstring(look["spPr"]))
    if avec_rpr and "rPr" in look:
        for p in ph.text_frame.paragraphs:
            for r in p.runs:
                ancien = r._r.find(qn("a:rPr"))
                if ancien is not None:
                    r._r.remove(ancien)
                rpr = etree.fromstring(look["rPr"])
                rpr.set("lang", "fr-FR")
                r._r.insert(0, rpr)


def remplir_table(ph, rows, f, slide_width):
    gf = ph.insert_table(len(rows), len(rows[0]))
    tbl = gf.table
    tbl.first_row, tbl.horz_banding = True, True
    gf._element.graphic.graphicData.tbl.tblPr.find(qn("a:tableStyleId")).text = f["style"]
    # etirer le tableau vers la droite (marge 0,5 in) : plus de place pour le texte des cellules
    largeur = max(gf.width, slide_width - gf.left - Inches(0.5))
    # Largeur des colonnes : les colonnes « courtes » (ID, dates, énumérations <= 12 car) ont la
    # largeur d'une ligne complète (sinon 1 caractère par ligne, ex. colonne Échéance) ; les
    # colonnes de texte se partagent le reste au prorata de leur cellule la plus longue.
    # À chaque affectation de colonne, python-pptx recale ext.cx sur la somme des gridCol.
    k, m = Inches(0.10), Inches(0.20)  # ~EMU par caractère à 12 pt + marges gauche/droite de cellule
    plus_longs = [max(len(str(r[j])) for r in rows) for j in range(len(rows[0]))]
    une_ligne = [min(lg * k + m, largeur * 0.6) for lg in plus_longs]
    w = [0.0] * len(plus_longs)
    courtes = [j for j, lg in enumerate(plus_longs) if lg <= 12]
    for j in courtes:
        w[j] = une_ligne[j]
    longues = [j for j in range(len(plus_longs)) if j not in courtes]
    reste = largeur - sum(w)
    if longues:
        s = sum(plus_longs[j] for j in longues) or 1
        for j in longues:
            w[j] = max(reste * plus_longs[j] / s, une_ligne[j] * 0.6)
    for j, wj in enumerate(w):
        tbl.columns[j].width = int(wj)
    # ajustement arrondi sur la colonne la plus large (garde les petites colonnes intactes)
    jmax = max(range(len(w)), key=lambda j: w[j])
    tbl.columns[jmax].width += largeur - sum(c.width for c in tbl.columns)
    gf.width = largeur
    h = min(gf.height // len(rows), Pt(30))  # lignes compactes ; PowerPoint agrandit si besoin
    for r in tbl.rows:
        r.height = h
    gf.height = h * len(rows)
    for i, ligne in enumerate(rows):
        for j, val in enumerate(ligne):
            tf = tbl.cell(i, j).text_frame
            tf.text = str(val)
            for p in tf.paragraphs:
                for r in p.runs:
                    r.font.size = Pt(12)
                    r.font.language_id = MSO_LANGUAGE_ID.FRENCH
                    if i == 0:
                        r._r.get_or_add_rPr().set("cap", "all")
                    else:
                        r.font.color.theme_color = MSO_THEME_COLOR.TEXT_2  # comme l'exemple de la charte


def remplir_chart(ph, v):
    data = CategoryChartData(number_format=v.get("number_format", "General"))
    data.categories = v["categories"]
    for se in v["series"]:
        data.add_series(se["name"], se["values"])
    chart = ph.insert_chart(CHARTS[v["type"]], data).chart
    chart.font.size = Pt(12)
    chart.has_title = False  # le titre de la slide suffit
    chart.has_legend = v["type"] == "pie" or len(v["series"]) > 1
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
    if v["type"] == "pie":
        plot = chart.plots[0]
        plot.has_data_labels = True
        plot.data_labels.show_percentage = True
        plot.data_labels.show_value = False


def couper(texte, n):
    return texte if len(texte) <= n else texte[:n - 1].rstrip() + "…"


def sommaire_auto(slides, f):
    """chapitres [(titre, page, [(titre_slide, page)])] depuis les slides 'section' du deck
    (titres tronques aux limites du sommaire : une ligne par entree)."""
    chapitres = []
    for page, s in enumerate(slides, 1):
        if s["type"] == "section":
            chapitres.append((couper(s["title"], f["max_chars_title"]), page, []))
        elif (chapitres and s["type"] not in SANS_SOMMAIRE and s.get("title")
              and len(chapitres[-1][2]) < f["max_items"]):
            chapitres[-1][2].append((couper(s["title"], f["max_chars_item"]), page))
    return chapitres[:f["max"]]


def remplir_sommaire(slide, s, f, slides, remplis):
    if "chapters" in s:
        chapitres = [(c["title"], None, [(x, None) for x in c.get("items", [])]) for c in s["chapters"]]
    else:
        chapitres = sommaire_auto(slides, f)
        if not chapitres:
            raise SystemExit("agenda sans 'chapters' et sans slide 'section' dans le deck : "
                             "fournir 'chapters' ou ajouter des sections")
    for n, (titre, page, items) in enumerate(chapitres):
        i_num, i_titre, i_pages = f["slots"][n]
        ecrire(slide.placeholders[i_num].text_frame, [(f"{n + 1:02d}", 0)])
        ecrire(slide.placeholders[i_titre].text_frame, [(titre, 0)] + [(t, 1) for t, _ in items])
        remplis |= {i_num, i_titre}
        if page is not None:
            ecrire(slide.placeholders[i_pages].text_frame, [(str(page), 0)] + [(str(p), 1) for _, p in items])
            remplis.add(i_pages)


def nouvel_id(slide):
    return max((int(e.get("id")) for e in slide.shapes._spTree.iter(qn("p:cNvPr"))), default=1) + 1


def sans_relation(el, quoi):
    assert not any(k.startswith("{%s" % "http://schemas.openxmlformats.org/officeDocument/2006/relationships")
                   for e in el.iter() for k in e.attrib), f"{quoi} avec relation"


def ajouter_surcouches(slide, layout):
    """Formes « SURCOUCHE » du layout (decors poses au-dessus de la photo, cf. optimiser_template_ia.py) :
    un layout est dessine SOUS le contenu de la slide, on les recopie donc juste au-dessus de la photo."""
    surcouches = [sh._element for sh in layout.shapes if sh.name.startswith("SURCOUCHE")]
    if not surcouches:
        return
    photo = next((sh._element for sh in slide.placeholders if sh.placeholder_format.type == PP.PICTURE), None)
    if photo is None:
        return
    for el in surcouches:
        el = copy.deepcopy(el)
        sans_relation(el, "surcouche")
        next(el.iter(qn("p:cNvPr"))).set("id", str(nouvel_id(slide)))
        photo.addnext(el)
        photo = el


def nommer_placeholders(slide, layout):
    """Noms des placeholders = ceux du layout (title, body, chart... si le template est optimise IA) :
    une IA qui relit ou retouche le deck retrouve chaque champ par son nom."""
    noms = {ph.placeholder_format.idx: ph.name for ph in layout.placeholders}
    for ph in slide.placeholders:
        nom = noms.get(ph.placeholder_format.idx)
        if nom:
            next(ph._element.iter(qn("p:cNvPr"))).set("name", nom)


def ajouter_pied(slide, layout, footer, page):
    """add_slide ne cree pas pied de page / numero : on recopie ceux du layout (position, style)."""
    ids = [int(e.get("id")) for e in slide.shapes._spTree.iter(qn("p:cNvPr"))]
    for ph in layout.placeholders:
        t = ph.placeholder_format.type
        if t not in (PP.FOOTER, PP.SLIDE_NUMBER):
            continue
        sp = copy.deepcopy(ph._element)
        assert not any(k.startswith("{%s" % "http://schemas.openxmlformats.org/officeDocument/2006/relationships")
                       for e in sp.iter() for k in e.attrib), "placeholder de pied avec relation"
        ids.append(max(ids, default=1) + 1)
        sp.find(".//" + qn("p:cNvPr")).set("id", str(ids[-1]))
        slide.shapes._spTree.append(sp)
        if t == PP.FOOTER:
            tf = slide.shapes[-1].text_frame
            p0 = tf.paragraphs[0]
            rpr = p0.runs[0]._r.find(qn("a:rPr")) if p0.runs else None
            tf.clear()
            r = tf.paragraphs[0].add_run()
            r.text = footer
            if rpr is not None:
                r._r.insert(0, copy.deepcopy(rpr))
            r.font.language_id = MSO_LANGUAGE_ID.FRENCH
        else:
            for fld in sp.iter(qn("a:fld")):
                fld.find(qn("a:t")).text = str(page)  # valeur en cache ; PowerPoint recalcule


def generer(content, contrat, prs, base_dir):
    types = contrat["types"]
    layouts = {l.name: l for m in prs.slide_masters for l in m.slide_layouts}
    footer = content.get("footer") or content["deck_title"]
    slides, n_section = content["slides"], 0
    for page, s in enumerate(slides, 1):
        spec = types[s["type"]]
        if s["type"] == "section":
            n_section += 1
            layout = layouts[spec["layouts"][(n_section - 1) % len(spec["layouts"])]]
            s = {"number": f"{n_section:02d}", **s}
        else:
            layout = layouts[spec["layouts"][0]]
        slide = prs.slides.add_slide(layout)
        look = contrat.get("looks", {}).get(layout.name, {})
        remplis = set()
        for nom, f in spec["fields"].items():
            v = s.get(nom, f.get("default"))
            if f["kind"] == "chapters":
                remplir_sommaire(slide, s, f, slides, remplis)
                continue
            if v is None:
                continue
            ph = slide.placeholders[f["idx"]]
            remplis.add(f["idx"])
            kind = f["kind"]
            if kind == "text":
                ecrire(ph.text_frame, [(v, 0)])
            elif kind == "lines":
                ecrire(ph.text_frame, [(x, 0 if k == 0 else 1) for k, x in enumerate(v)])  # titre + description
            elif kind == "body":
                ecrire(ph.text_frame, [item_body(x, contrat["body_styles"]) for x in v])
            elif kind == "table":
                remplir_table(ph, v, f, prs.slide_width)
            elif kind == "chart":
                remplir_chart(ph, v)
            elif kind == "image":
                ph.insert_picture(str(base_dir / v))
            if kind in ("text", "lines", "body"):
                appliquer_look(ph, look.get(str(f["idx"])), avec_rpr=kind == "text")
        # placeholders non remplis : retires (ni « Cliquez pour ajouter », ni texte d'exemple)
        for sh in list(slide.placeholders):
            if sh.placeholder_format.idx not in remplis:
                sh._element.getparent().remove(sh._element)
        nommer_placeholders(slide, layout)
        ajouter_surcouches(slide, layout)
        ajouter_pied(slide, layout, footer, page)


def main():
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(2)
    content_path, out_path, tpl_path = (Path(a) for a in sys.argv[1:4])
    cpath = tpl_path.with_suffix(".contract.json")
    if not cpath.exists():
        raise SystemExit(f"contrat introuvable : {cpath} (lancer preparer_template.py)")
    contrat = json.loads(cpath.read_text(encoding="utf-8"))
    try:
        content = json.loads(content_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"content.json : JSON invalide : {e}")
    base_dir = content_path.resolve().parent
    err = valider(content, contrat, base_dir)
    if err:
        print(json.dumps({"success": False, "erreurs": err}, ensure_ascii=False, indent=1))
        raise SystemExit("content.json invalide :\n  " + "\n  ".join(err))

    prs = Presentation(str(tpl_path))
    if len(prs.slides._sldIdLst):
        raise SystemExit(f"le template {tpl_path} contient des slides : le preparer avec preparer_template.py")
    generer(content, contrat, prs, base_dir)
    prs.core_properties.title = content["deck_title"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    print(json.dumps({"success": True, "fichier": str(out_path), "nb_slides": len(prs.slides._sldIdLst),
                      "deck_title": content["deck_title"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
