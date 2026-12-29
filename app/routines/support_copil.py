"""Routine « support de COPIL » en appel direct à l'API Mistral (plan 18, étape 2).

Les données chiffrées sont calculées en Python (outils/donnees_copil.py) : un seul appel LLM
court produit le titre, le sous-titre, les messages clés et la synthèse. Le content.json est
ensuite construit en Python (respect strict du contrat modeles/template_deck.contract.json) puis
rendu à la charte par outils/produire_livrable.py -> generer_deck.py (python-pptx, layouts du
template). Livrable déposé dans 3_Direction/.
"""
from __future__ import annotations

import json
import os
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

SCHEMA_REDACTION = {
    "type": "json_schema",
    "json_schema": {
        "name": "redaction_copil",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["titre", "sous_titre", "messages_cles", "synthese"],
            "properties": {
                "titre": {"type": "string",
                          "description": "titre du support, max 80 caractères (ex. « Comité de pilotage — Migration messagerie S-GE »)"},
                "sous_titre": {"type": "string",
                               "description": "audience + date, max 75 caractères (ex. « 08/12/2026 — Direction des systèmes d'information »)"},
                "messages_cles": {"type": "array", "items": {"type": "string"}, "maxItems": 4,
                                  "description": "3-4 messages clés pour la direction, chacun max 120 caractères, factuels, orientés décision"},
                "synthese": {"type": "string",
                             "description": "synthèse de l'état du projet en un paragraphe, max 600 caractères"},
            },
        },
    },
}

SYSTEM_PROMPT = """Tu es l'assistant chef de projet. On te donne les données calculées de l'état du projet
(jalons, risques, décisions à prendre, actions ouvertes, réunions à venir). Tu rédiges UNIQUEMENT
le contenu rédactionnel du support de comité de pilotage : titre, sous-titre, 3-4 messages clés
et une synthèse. Style professionnel, factuel, orienté décision. Aucun chiffre inventé : réutilise
ceux fournis. Réponds en JSON (schéma imposé)."""


def _jjmm(date_iso: str | None) -> str:
    if not date_iso or len(date_iso) < 10:
        return date_iso or ""
    return f"{date_iso[8:10]}/{date_iso[5:7]}/{date_iso[0:4]}"


def _ligne_table(row: list, max_chars_cell: int = 200) -> list[str]:
    """Tronque chaque cellule à max_chars_cell - 1 (limite PAR CELLULE du contrat generer_deck :
    les colonnes étant au prorata du contenu, une longue cellule a la place de s'afficher)."""
    lim = max_chars_cell - 1
    out = []
    for c in row:
        s = str(c or "")
        out.append(s if len(s) <= lim else s[:lim - 1] + "…")
    return out


def _body_limite(items: list[str], max_items: int = 10, max_chars: int = 620) -> list[str]:
    out: list[str] = []
    total = 0
    for it in items:
        it = it if len(it) <= max_chars else it[: max_chars - 1] + "…"
        if total + len(it) > max_chars and out:
            break
        out.append(it)
        total += len(it)
    return out[:max_items] or ["—"]


def construire_content(data: dict, redac: dict, date_iso: str) -> dict:
    """Assemble le content.json conforme au contrat du template deck."""
    prj = data.get("projet", {})
    code = prj.get("code") or ""
    nom = prj.get("nom") or "Projet"
    date_fr = _jjmm(date_iso)

    jalons_rows = [["Jalon", "Intitulé", "Date", "Statut"]]
    for j in data.get("jalons", []):
        statut = j.get("statut") or ""
        if j.get("en_retard"):
            statut += " (en retard)"
        jalons_rows.append(_ligne_table([j.get("id") or "", j.get("intitule") or "",
                                         _jjmm(j.get("date")), statut]))
    jalons_rows = jalons_rows[:8]  # contrat : max 8 lignes (en-tête compris)

    risques_rows = [["ID", "Risque", "Prob.", "Impact", "Parade"]]
    for r in data.get("risques_principaux", []):
        risques_rows.append(_ligne_table([r.get("id") or "", r.get("intitule") or "",
                                          r.get("probabilite") or "", r.get("impact") or "",
                                          r.get("parade") or ""]))
    risques_rows = risques_rows[:8]
    if len(data.get("risques_principaux", [])) == 0:
        risques_rows = [["ID", "Risque", "Prob.", "Impact", "Parade"], ["—", "Aucun risque principal ouvert", "", "", ""]]

    decisions_items = _body_limite(
        [f"{d.get('id')} — {d.get('intitule')} (décideur : {d.get('decideur') or 'à préciser'})"
         for d in data.get("decisions_a_prendre", [])]
        or ["Aucune décision en attente de ce COPIL."])

    actions_rows = [["ID", "Action", "Porteur", "Échéance"]]
    for a in data.get("actions_ouvertes", []):
        actions_rows.append(_ligne_table([a.get("id") or "", a.get("intitule") or "",
                                          a.get("porteur") or "", _jjmm(a.get("echeance"))]))
    actions_rows = actions_rows[:8]
    if len(actions_rows) == 1:
        actions_rows.append(["—", "Aucune action ouverte", "", ""])

    reunions_items = _body_limite(
        [f"{r.get('id')} — {r.get('intitule')} le {_jjmm(r.get('date'))}"
         for r in data.get("reunions_a_venir", [])]
        or ["Aucune réunion planifiée."])

    def _clip(s, n):
        s = str(s or "")
        return s if len(s) <= n else s[: n - 1] + "…"

    slides = [
        {"type": "cover",
         "title": _clip(redac.get("titre") or f"Comité de pilotage\n{nom}", 80),
         "subtitle": _clip(redac.get("sous_titre") or f"{date_fr} — Comité de pilotage", 75)},
        {"type": "agenda", "title": "Ordre du jour"},
        {"type": "section", "title": "Avancement"},
        {"type": "table", "title": _clip("Jalons", 45), "subtitle": _clip(f"État au {date_fr}", 75),
         "table": jalons_rows},
        {"type": "section", "title": "Risques"},
        {"type": "table", "title": _clip(f"Risques ouverts ({data.get('nb_risques_ouverts', 0)})", 45),
         "subtitle": _clip("Impact fort ou probabilité forte", 75), "table": risques_rows},
        {"type": "section", "title": "Décisions"},
        {"type": "content", "title": _clip("Décisions à prendre ce COPIL", 45),
         "subtitle": _clip(f"{len(data.get('decisions_a_prendre', []))} en attente", 75),
         "body": decisions_items},
        {"type": "section", "title": "Actions et réunions"},
        {"type": "table", "title": _clip("Actions ouvertes", 45), "subtitle": _clip("Triées par échéance", 75),
         "table": actions_rows},
        {"type": "content", "title": "Réunions à venir", "body": reunions_items},
        {"type": "content", "title": "Messages clés", "body": _body_limite(redac.get("messages_cles", []))},
        {"type": "content", "title": "Synthèse", "body": _body_limite([redac.get("synthese", "")])},
        {"type": "closing", "title": "Merci"},
    ]
    return {"deck_title": redac.get("titre") or f"Comité de pilotage — {nom}",
            "footer": f"{date_fr} - Copil {code}".strip(" -"),
            "slides": slides}


def support(projet: Path, message: str = "", log=print) -> dict:
    t0 = time.monotonic()
    date_iso = date.today().isoformat()

    # 1. données calculées en Python
    data_path = projet / "_copil_data.json"
    r = subprocess.run([sys.executable, "outils/donnees_copil.py", "_copil_data.json", date_iso],
                       cwd=projet, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return {"ok": False, "reponse": f"donnees_copil.py a échoué : {(r.stdout + r.stderr)[-400:]}",
                "duree_s": round(time.monotonic() - t0, 1), "usage": {}, "details": {}}
    data = json.loads(data_path.read_text(encoding="utf-8"))
    data_path.unlink(missing_ok=True)
    log(f"[support-copil] données : {len(data.get('jalons', []))} jalons, "
        f"{data.get('nb_risques_ouverts', 0)} risques ouverts, "
        f"{len(data.get('decisions_a_prendre', []))} décisions, {len(data.get('actions_ouvertes', []))} actions")

    # 2. rédaction courte par l'API
    log("[support-copil] appel API Mistral (titre, messages clés, synthèse)...")
    redac, usage = api_mistral.appel_json(
        MODELE,
        [{"role": "system", "content": SYSTEM_PROMPT},
         {"role": "user", "content": f"Date du COPIL : {date_iso}\nDonnées du projet :\n"
                                     + json.dumps(data, ensure_ascii=False)}],
        SCHEMA_REDACTION, max_tokens=1024, temperature=0.3, reasoning=RAISONNEMENT, log=log)
    log(f"[support-copil] rédaction reçue ({usage})")

    # 3. content.json + rendu à la charte
    content = construire_content(data, redac, date_iso)
    livrables = projet / "2_Projet" / "Livrables"
    livrables.mkdir(parents=True, exist_ok=True)
    content_path = livrables / f"Support_copil_{date_iso}_content.json"
    content_path.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")

    sortie = f"Support_COPIL_{date_iso}.pptx"
    log("[support-copil] rendu du deck (generer_deck.py, template de la charte)...")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_out = Path(tmp) / sortie
        r = subprocess.run([sys.executable, "outils/generer_deck.py",
                            content_path.relative_to(projet).as_posix(), str(tmp_out),
                            "modeles/template_deck.pptx"],
                           cwd=projet, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0 or not tmp_out.exists() or not zipfile.is_zipfile(tmp_out):
            return {"ok": False,
                    "reponse": "Le rendu du deck a échoué (validation du content.json) :\n"
                               + (r.stdout + r.stderr).strip()[-1500:],
                    "duree_s": round(time.monotonic() - t0, 1), "usage": usage,
                    "details": {"content": content_path.relative_to(projet).as_posix()}}
        # dépôt : racine du projet + dossier d'audience 3_Direction/
        shutil.copy2(tmp_out, projet / sortie)
        dest_dir = projet / "3_Direction"
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tmp_out, dest_dir / sortie)
    pptx = projet / "3_Direction" / sortie
    log(f"[support-copil] deck déposé : 3_Direction/{sortie}")

    reponse = (f"Support de COPIL généré : `3_Direction/{sortie}` "
               f"({len(content['slides'])} diapositives, rendu à la charte depuis le template). "
               f"Contenu maître : `2_Projet/Livrables/{content_path.name}`.\n\n"
               f"**Messages clés :**\n" + "\n".join(f"- {m}" for m in redac.get("messages_cles", []))
               + f"\n\n**Synthèse :** {redac.get('synthese', '')}")
    return {"ok": True, "reponse": reponse, "duree_s": round(time.monotonic() - t0, 1),
            "usage": usage,
            "details": {"pptx": f"3_Direction/{sortie}",
                        "content": content_path.relative_to(projet).as_posix(),
                        "slides": len(content["slides"])}}
