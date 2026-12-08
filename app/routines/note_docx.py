"""Routine « note / document Word (.docx) » en appel direct à l'API Mistral (plan 18, étape 2).

Pipeline : données calculées en Python (outils/donnees_copil.py) -> 1 appel LLM court
(json_schema strict) qui rédige le markdown de la note -> fichier maître .md dans
2_Projet/Livrables/ -> rendu .docx par outils/produire_livrable.py (template charte
modeles/template_word.docx utilisé PAR DÉFAUT) -> déposé dans 3_Direction/.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import date
from pathlib import Path

from . import api_mistral

MODELE = os.environ.get("CDP_MODELE_ROUTINE", "mistral-small-latest")
RAISONNEMENT = "none" if MODELE.startswith("mistral-small") else None
MAX_TOKENS = 3072

SCHEMA_NOTE = {
    "type": "json_schema",
    "json_schema": {
        "name": "redaction_note",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["titre", "chapeau", "contenu_md"],
            "properties": {
                "titre": {"type": "string", "description": "titre de la note, max 80 caractères"},
                "chapeau": {"type": "string", "description": "chapeau introductif, 2-3 phrases, max 300 caractères"},
                "contenu_md": {"type": "string",
                               "description": "corps de la note en Markdown : sections ##, listes à puces, "
                                              "éventuellement UN tableau GFM ; factuel, chiffres issus des données fournies"},
            },
        },
    },
}

SYSTEM_PROMPT = """Tu es l'assistant chef de projet. On te donne les données calculées de l'état du projet
(jalons, risques, décisions à prendre, actions ouvertes, réunions à venir) et la demande du chef
de projet (quel document rédiger, pour quelle audience). Tu rédiges une NOTE professionnelle en
Markdown : un titre, un chapeau introductif, puis un corps structuré (## sections, puces, un
tableau GFM maximum). Le champ contenu_md est le CORPS uniquement : ne commence PAS par un titre #
(le titre est fourni à part) — commencer directement par la première section ##. Style factuel,
orienté décision. Aucun chiffre inventé : réutilise ceux fournis. Réponds en JSON (schéma imposé)."""


def _slug(texte: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", texte, flags=re.UNICODE).strip("_")
    return re.sub(r"_+", "_", s)[:50] or "note"


def produire_note(projet: Path, message: str = "", log=print) -> dict:
    t0 = time.monotonic()
    date_iso = date.today().isoformat()

    # 1. données calculées en Python
    with tempfile.TemporaryDirectory() as tmp:
        data_path = Path(tmp) / "copil.json"
        r = subprocess.run([sys.executable, "outils/donnees_copil.py", str(data_path), date_iso],
                           cwd=projet, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            return {"ok": False, "reponse": f"donnees_copil.py a échoué : {(r.stdout + r.stderr)[-400:]}",
                    "duree_s": round(time.monotonic() - t0, 1), "usage": {}, "details": {}}
        data = json.loads(data_path.read_text(encoding="utf-8"))
    prj = data.get("projet", {})
    log(f"[note-docx] données : {len(data.get('jalons', []))} jalons, "
        f"{data.get('nb_risques_ouverts', 0)} risques ouverts, {len(data.get('actions_ouvertes', []))} actions")

    # 2. rédaction markdown par l'API
    log("[note-docx] appel API Mistral (rédaction de la note en markdown)...")
    res, usage = api_mistral.appel_json(
        MODELE,
        [{"role": "system", "content": SYSTEM_PROMPT},
         {"role": "user", "content": f"Date du jour : {date_iso}\nDemande du chef de projet : "
                                     f"{message or 'rédige une note de synthèse pour la direction en docx'}\n\n"
                                     f"Données du projet {prj.get('code', '')} — {prj.get('nom', '')} :\n"
                                     + json.dumps(data, ensure_ascii=False)}],
        SCHEMA_NOTE, max_tokens=MAX_TOKENS, temperature=0.3, reasoning=RAISONNEMENT, log=log)
    log(f"[note-docx] rédaction reçue ({usage})")

    # 3. fichier maître .md + rendu .docx à la charte (template par défaut)
    titre = (res.get("titre") or "Note")[:80]
    base = f"Note_{_slug(titre)}_{date_iso}"
    livrables = projet / "2_Projet" / "Livrables"
    livrables.mkdir(parents=True, exist_ok=True)
    md_path = livrables / f"{base}.md"
    # de-duplique un éventuel titre H1 répété en tête du corps (le titre est déjà préfixé en #)
    contenu_md = res.get("contenu_md", "")
    lignes = contenu_md.splitlines()
    if lignes and re.match(r"^#\s+", lignes[0].lstrip()):
        h1 = re.sub(r"^#\s+", "", lignes[0]).strip().lower()
        if h1 == titre.strip().lower():
            lignes = lignes[1:]
    contenu = f"# {titre}\n\n{res.get('chapeau', '')}\n\n" + "\n".join(lignes).strip() + "\n"
    md_path.write_text(contenu, encoding="utf-8")

    docx_rel = f"3_Direction/{base}.docx"
    log("[note-docx] rendu du .docx (produire_livrable.py, charte Word par défaut)...")
    r = subprocess.run([sys.executable, "outils/produire_livrable.py",
                        md_path.relative_to(projet).as_posix(), docx_rel, "direction"],
                       cwd=projet, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return {"ok": False,
                "reponse": f"Le rendu du .docx a échoué : {(r.stdout + r.stderr).strip()[-600:]}",
                "duree_s": round(time.monotonic() - t0, 1), "usage": usage,
                "details": {"md": md_path.relative_to(projet).as_posix()}}
    docx = projet / docx_rel
    if not docx.exists() or not zipfile.is_zipfile(docx):
        return {"ok": False, "reponse": f"Le fichier produit n'est pas un .docx valide : {docx_rel}",
                "duree_s": round(time.monotonic() - t0, 1), "usage": usage, "details": {}}
    # pas de copie parasite à la racine : produce_livrable a déposé directement dans 3_Direction
    racine_copy = projet / f"{base}.docx"
    if racine_copy.exists():
        racine_copy.unlink()
    log(f"[note-docx] note déposée : {docx_rel} ({docx.stat().st_size} octets)")

    reponse = (f"Note Word générée : `{docx_rel}` (rendu à la charte Groupe via `modeles/template_word.docx`). "
               f"Fichier maître : `2_Projet/Livrables/{md_path.name}`.\n\n**{titre}**\n\n{res.get('chapeau', '')}")
    return {"ok": True, "reponse": reponse, "duree_s": round(time.monotonic() - t0, 1),
            "usage": usage,
            "details": {"docx": docx_rel, "md": md_path.relative_to(projet).as_posix(),
                        "titre": titre}}
