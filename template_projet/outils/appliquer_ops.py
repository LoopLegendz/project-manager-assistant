#!/usr/bin/env python3
"""Applique des opérations ciblées sur etat/ depuis un fichier ops.json (évite les réécritures
complètes de fichiers JSON par le modèle : plus rapide et insensible aux coupures de stream).

Usage (depuis la racine du projet) : ./py.bat outils/appliquer_ops.py <ops.json>

Format de ops.json :
{
  "operations": [
    {"op": "creer",    "type": "risque", "champs": {"intitule": "...", "probabilite": "forte"},
     "audience": "direction", "origine": "CR COPIL 2026-12-08, p. 2"},
    {"op": "modifier", "id": "Q-003", "champs": {"reponse": "..."}},
    {"op": "clore",    "id": "A-005", "statut": "faite", "champs": {"date_cloture": "2026-12-08"}}
  ]
}

- creer    : attribue le prochain id libre de la série (préfixe lu dans schemas_etat.json).
- modifier : fusionne `champs` dans l'élément existant (id requis).
- clore    : pose `statut` (faite / repondue / prise / clos / tenue / ...) + fusionne `champs`.

Les fichiers touchés sont sauvegardés en mémoire, écrits, puis `valider_etat.py` est lancé ;
en cas d'erreur, tout est restauré. Affiche un résumé JSON : {ok, crees, modifies, clos}.
"""

import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parents[1]

TYPE_PREFIX = {
    "question": "Q", "decision": "D", "action": "A", "risque": "R", "dependance": "DEP",
    "fait": "F", "jalon": "J", "reunion": "REU", "hypothese": "H", "sujet": "S",
}


def charger_schema() -> dict:
    return json.loads((ROOT / "outils" / "schemas_etat.json").read_text(encoding="utf-8"))


def infos_serie(schema: dict, prefix: str) -> tuple[str, str, int]:
    """(serie, fichier, largeur) pour un préfixe d'id, d'après schemas_etat.json."""
    p = schema["id_patterns"][prefix]
    m = re.search(r"\\d\{(\d+)\}", p["regex"])
    return p["serie"], p["fichier"], int(m.group(1)) if m else 3


def prochain_id(schema: dict, prefix: str, elements: list[dict]) -> str:
    _, _, largeur = infos_serie(schema, prefix)
    nums = []
    for el in elements:
        m = re.match(rf"^{prefix}-(\d+)$", str(el.get("id", "")))
        if m:
            nums.append(int(m.group(1)))
    n = (max(nums) + 1) if nums else 1
    return f"{prefix}-{n:0{largeur}d}"


def appliquer(ops_path: Path) -> dict:
    schema = charger_schema()
    ops = json.loads(ops_path.read_text(encoding="utf-8"))
    operations = ops.get("operations", [])

    # fichiers touchés -> contenu original (pour rollback) + copie de travail en mémoire
    # (une seule parse : les opérations successives sur le même fichier se cumulent)
    sauvegardes: dict[Path, str] = {}
    travail: dict[Path, dict] = {}
    crees, modifies, clos = [], [], []

    def charger(fichier_rel: str) -> tuple[Path, dict]:
        p = ROOT / fichier_rel
        if p not in sauvegardes:
            sauvegardes[p] = p.read_text(encoding="utf-8")
            travail[p] = json.loads(sauvegardes[p])
        return p, travail[p]

    for op in operations:
        kind = op.get("op")
        type_el = op.get("type")
        prefix = TYPE_PREFIX.get(type_el) if type_el else None
        if prefix is None and op.get("id"):
            # déduit le préfixe de l'id (ex. "A-003" -> "A")
            m = re.match(r"^([A-Z]+)-", str(op["id"]))
            prefix = m.group(1) if m else None
        if not prefix:
            raise ValueError(f"type inconnu : {type_el!r} (id={op.get('id')!r})")
        serie, fichier_rel, _ = infos_serie(schema, prefix)
        p, data = charger(fichier_rel)
        if isinstance(data, dict) and serie in data:
            elements = data[serie]
        else:
            elements = data if isinstance(data, list) else []
        champs = dict(op.get("champs") or {})

        if kind == "creer":
            el = {"id": prochain_id(schema, prefix, elements)}
            el.update(champs)
            el.setdefault("audience", op.get("audience") or "projet")
            el.setdefault("origine", op.get("origine") or f"chef de projet, conversation du {date.today().isoformat()}")
            if "liens" not in el:
                el["liens"] = op.get("liens") or []
            elements.append(el)
            crees.append(el["id"])
        elif kind == "modifier":
            el = next((e for e in elements if e.get("id") == op.get("id")), None)
            if el is None:
                raise ValueError(f"id introuvable : {op.get('id')}")
            el.update(champs)
            modifies.append(el["id"])
        elif kind == "clore":
            el = next((e for e in elements if e.get("id") == op.get("id")), None)
            if el is None:
                raise ValueError(f"id introuvable : {op.get('id')}")
            el["statut"] = op.get("statut") or el.get("statut")
            el.update(champs)
            clos.append(el["id"])
        else:
            raise ValueError(f"op inconnue : {kind!r}")

        if isinstance(data, dict) and serie in data:
            data[serie] = elements
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # validation, avec rollback si KO
    r = subprocess.run([sys.executable, "outils/valider_etat.py"], cwd=ROOT,
                       capture_output=True, text=True)
    if r.returncode != 0:
        for p, contenu in sauvegardes.items():
            p.write_text(contenu, encoding="utf-8")
        return {"ok": False, "erreur": (r.stdout + r.stderr).strip()[-2000:],
                "crees": crees, "modifies": modifies, "clos": clos, "rollback": True}
    return {"ok": True, "crees": crees, "modifies": modifies, "clos": clos,
            "validation": (r.stdout or "").strip().splitlines()[-1] if r.stdout.strip() else "OK"}


def main_test():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    try:
        res = appliquer(Path(sys.argv[1]))
    except Exception as e:
        print(json.dumps({"ok": False, "erreur": str(e)}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main_test()
