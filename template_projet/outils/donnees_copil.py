#!/usr/bin/env python3
"""Calcule en Python les données du support de COPIL à partir de etat/ (le modèle ne rédige
plus que les messages clés : quelques centaines de tokens au lieu d'une grosse génération).

Usage (depuis la racine du projet) : ./py.bat outils/donnees_copil.py <sortie.json> [AAAA-MM-JJ]

Produit un JSON : projet, date, jalons (avec retards), risques principaux (ouverts, impact fort),
décisions à prendre (proposées) et réunions à venir, actions ouvertes triées par échéance.
"""

import json
import sys
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]


def lire(f: str):
    return json.loads((ROOT / f).read_text(encoding="utf-8"))


def calculer(date_ref: str) -> dict:
    projet = lire("etat/projet.json")
    reg = lire("etat/registre.json")
    planning = lire("etat/planning.json")
    reunions = lire("etat/reunions.json")
    faits = lire("etat/faits.json")

    jalons = []
    for j in planning.get("jalons", []):
        jalons.append({
            "id": j.get("id"), "intitule": j.get("intitule"), "date": j.get("date"),
            "statut": j.get("statut"),
            "en_retard": bool(j.get("date")) and j.get("date") < date_ref and j.get("statut") not in ("atteint",),
        })
    jalons.sort(key=lambda j: j.get("date") or "")

    risques = [r for r in reg.get("risques", []) if r.get("statut") == "ouvert"]
    risques.sort(key=lambda r: (r.get("impact") != "fort", r.get("probabilite") != "forte"), reverse=False)
    risques_principaux = [
        {"id": r.get("id"), "intitule": r.get("intitule"), "probabilite": r.get("probabilite"),
         "impact": r.get("impact"), "parade": r.get("parade")}
        for r in risques
        if r.get("impact") == "fort" or r.get("probabilite") == "forte"
    ][:6]

    decisions_a_prendre = [
        {"id": d.get("id"), "intitule": d.get("intitule"), "decideur": d.get("decideur")}
        for d in reg.get("decisions", []) if d.get("statut") == "proposee"
    ]

    actions_ouvertes = sorted(
        [{"id": a.get("id"), "intitule": a.get("intitule"), "porteur": a.get("porteur"),
          "echeance": a.get("echeance"), "statut": a.get("statut")}
         for a in reg.get("actions", []) if a.get("statut") not in ("faite", "abandonnee")],
        key=lambda a: a.get("echeance") or "9999",
    )

    reunions_a_venir = sorted(
        [{"id": r.get("id"), "intitule": r.get("intitule"), "date": r.get("date"),
          "objectif": r.get("objectif")}
         for r in reunions.get("reunions", []) if r.get("statut") in ("planifiee", "a_planifier")],
        key=lambda r: r.get("date") or "9999",
    )

    return {
        "projet": {"nom": projet.get("nom"), "code": projet.get("code"), "objet": projet.get("objet"),
                   "echeance_principale": projet.get("echeance_principale")},
        "date_copil": date_ref,
        "jalons": jalons,
        "risques_principaux": risques_principaux,
        "nb_risques_ouverts": len(risques),
        "decisions_a_prendre": decisions_a_prendre,
        "actions_ouvertes": actions_ouvertes,
        "reunions_a_venir": reunions_a_venir,
        "faits_actifs": len([f for f in faits.get("faits", []) if f.get("statut") == "actif"]),
    }


def main_test():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    sortie = Path(sys.argv[1])
    date_ref = sys.argv[2] if len(sys.argv) > 2 else date.today().isoformat()
    data = calculer(date_ref)
    sortie.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "sortie": str(sortie), "jalons": len(data["jalons"]),
                      "risques_principaux": len(data["risques_principaux"]),
                      "decisions_a_prendre": len(data["decisions_a_prendre"]),
                      "actions_ouvertes": len(data["actions_ouvertes"])}, ensure_ascii=False))


if __name__ == "__main__":
    main_test()
