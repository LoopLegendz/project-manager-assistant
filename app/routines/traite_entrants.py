"""Routine « traite les entrants » en appel direct à l'API Mistral (plan 18, étape 2).

Un seul appel LLM (json_schema strict) produit : classification des fichiers, opérations
etat (appliquées via outils/appliquer_ops.py, jamais de réécriture complète), le compte rendu
éventuel, les points « à signaler » et un éventuel message de suivi. Les fichiers traités sont
rangés dans 2_Projet/Sources/ par outils/ranger_entrant.py.

Sémantique identique au skill `traite-entrants`, mais sans steps Vibe : 1-2 appels API
au lieu d'une vingtaine d'allers-retours.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from . import api_mistral

# mistral-small-latest + reasoning_effort=none : mesuré ~11 s par appel avec JSON valide
# (mistral-large-4-0, même en low, produit > 4 k tokens de raisonnement -> > 60 s).
# Surcharger via CDP_MODELE_ROUTINE / CDP_REASONING si besoin.
MODELE = os.environ.get("CDP_MODELE_ROUTINE", "mistral-small-latest")
RAISONNEMENT = "none" if MODELE.startswith("mistral-small") else None
MAX_CAR_PAR_FICHIER = 6000
MAX_TOKENS_REPONSE = 4096

ITEM_OP = {
    "type": "object", "additionalProperties": False,
    "required": ["op"],
    "properties": {
        "op": {"enum": ["creer", "modifier", "clore"]},
        "type": {"enum": ["question", "decision", "action", "risque", "dependance",
                          "fait", "jalon", "reunion", "hypothese", "sujet"]},
        "id": {"type": ["string", "null"], "description": "ex. Q-003, A-005, REU-01"},
        "statut": {"type": ["string", "null"], "description": "pour clore : repondue, faite, prise, tenue, confirmee... (voir énumérations)"},
        "champs": {"type": "object", "description": "champs à fusionner (intitule, reponse, date_reponse, porteur, echeance, parade, liens...)"},
        "audience": {"enum": ["perso", "projet", "direction", "public"]},
        "origine": {"type": "string", "description": "« <nom du fichier>, <date>, p. <n> si connue »"},
        "liens": {"type": "array", "items": {"type": "string"}},
    },
}

SCHEMA_REPONSE = {
    "type": "json_schema",
    "json_schema": {
        "name": "traitement_entrants",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["fichiers", "operations", "compte_rendu", "a_signaler", "message_suivi", "resume"],
            "properties": {
                "fichiers": {
                    "type": "array",
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["fichier", "nature", "audience"],
                        "properties": {
                            "fichier": {"type": "string", "description": "nom du fichier dans 0_Entrants/"},
                            "nature": {"type": "string", "description": "compte rendu de réunion, transcript, mail, document reçu..."},
                            "audience": {"enum": ["perso", "projet", "direction", "public"]},
                            "rattachement": {"type": ["string", "null"],
                                             "description": "fournisseur ou partie prenante auquel le document reste rattaché, le cas échéant"},
                        },
                    },
                },
                "operations": {
                    "type": "array",
                    "description": "Ops pour outils/appliquer_ops.py. creer : 'type' + 'champs' (l'id est attribué automatiquement). modifier/clore : 'id' requis ; clore pose 'statut'.",
                    "items": ITEM_OP,
                },
                "compte_rendu": {
                    "type": "object", "additionalProperties": False,
                    "required": ["est_reunion"],
                    "properties": {
                        "est_reunion": {"type": "boolean"},
                        "date_reunion": {"type": ["string", "null"], "description": "AAAA-MM-JJ si connue"},
                        "objet": {"type": ["string", "null"], "description": "objet de la réunion, pour le nom du fichier CR"},
                        "contenu_md": {"type": ["string", "null"],
                                       "description": "Markdown du CR : sections Décisions, Réponses obtenues (avec id Q-xxx), Actions (porteur, échéance), Points sans réponse, Engagements d'un fournisseur cités mot pour mot entre guillemets"},
                    },
                },
                "a_signaler": {
                    "type": "array", "items": {"type": "string"},
                    "description": "(a) contradictions avec des faits acquis (citer les deux ids/origines), (b) hypothèses ou scénarios qui changent, (c) relances nécessaires",
                },
                "message_suivi": {
                    "type": ["object", "null"],
                    "additionalProperties": False,
                    "required": ["texte_md", "destinataire", "dossier"],
                    "properties": {
                        "texte_md": {"type": "string"},
                        "destinataire": {"type": "string"},
                        "dossier": {"enum": ["4_Public", "2_Projet"],
                                    "description": "4_Public si destiné à un tiers, 2_Projet si destiné à l'équipe"},
                    },
                },
                "resume": {"type": "string", "description": "résumé final pour le chat (2-6 phrases, markdown)"},
            },
        },
    },
}


def _lire_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _court(v, n=60):
    s = str(v or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def etat_condense(projet: Path) -> dict:
    """Vue compacte de etat/ : éléments ouverts du registre (les clos sont comptés), id +
    intitule tronqué + statut (+ pose_a/porteur/envers)."""
    etat = projet / "etat"
    cond: dict = {}
    reg = _lire_json(etat / "registre.json")
    ouverts = {
        "questions": lambda e: e.get("statut") == "ouverte",
        "decisions": lambda e: True,
        "actions": lambda e: e.get("statut") not in ("faite", "abandonnee"),
        "risques": lambda e: e.get("statut") == "ouvert",
        "dependances": lambda e: e.get("statut") == "ouverte",
    }
    for serie, garder in ouverts.items():
        tous = reg.get(serie, [])
        cond[serie] = [
            {k: (_court(v) if k == "intitule" else v) for k, v in el.items()
             if k in ("id", "intitule", "statut", "posee_a", "porteur", "envers")}
            for el in tous if garder(el)
        ]
        cond[f"_{serie}_clos"] = len(tous) - len(cond[serie])
    cond["faits"] = [{"id": e.get("id"), "intitule": _court(e.get("intitule")), "statut": e.get("statut")}
                     for e in _lire_json(etat / "faits.json").get("faits", []) if e.get("statut") == "actif"]
    cond["jalons"] = [{"id": j.get("id"), "intitule": _court(j.get("intitule")), "date": j.get("date"),
                       "statut": j.get("statut")} for j in _lire_json(etat / "planning.json").get("jalons", [])]
    cond["reunions"] = [{"id": r.get("id"), "intitule": _court(r.get("intitule")), "date": r.get("date"),
                         "statut": r.get("statut")} for r in _lire_json(etat / "reunions.json").get("reunions", [])]
    prj = _lire_json(etat / "projet.json")
    cond["projet"] = {k: prj.get(k) for k in ("nom", "code", "objet", "commanditaire", "chef_de_projet")}
    cond["hypotheses"] = [{"id": h.get("id"), "intitule": _court(h.get("intitule")), "statut": h.get("statut")}
                          for h in prj.get("hypotheses", [])]
    cond["sujets"] = [{"id": s.get("id"), "intitule": _court(s.get("intitule")), "statut": s.get("statut")}
                      for s in _lire_json(etat / "sujets.json").get("sujets", [])]
    return cond


def _extraire_texte(projet: Path, fichier: Path) -> str:
    if fichier.suffix.lower() in (".docx", ".pptx", ".pdf"):
        r = subprocess.run([sys.executable, "outils/extraire_texte.py", f"0_Entrants/{fichier.name}"],
                           cwd=projet, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            return f"[extraction échouée : {r.stderr.strip()[-300:]}]"
        return r.stdout
    try:
        return fichier.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return fichier.read_text(encoding="utf-8", errors="replace")


def _slug(texte: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", texte, flags=re.UNICODE).strip("_")
    return re.sub(r"_+", "_", s)[:60] or "compte_rendu"


def _structure_compacte(schema: dict) -> dict:
    """serie -> liste des champs (obligatoires) d'après schemas_etat.json."""
    out: dict = {}
    for spec in schema.get("fichiers_etat", {}).values():
        for serie, fields in spec.get("structure", {}).items():
            if isinstance(fields, list) and fields and isinstance(fields[0], dict):
                out[serie] = [k for k in fields[0].keys() if k != "id"]
    return out


PREFIX_TYPE = {"Q": "question", "D": "decision", "A": "action", "R": "risque", "DEP": "dependance",
               "F": "fait", "J": "jalon", "REU": "reunion", "H": "hypothese", "S": "sujet"}
TYPE_PREFIX = {v: k for k, v in PREFIX_TYPE.items()}


def _serie_fields(schema: dict) -> dict:
    """serie -> {champ: déclaration} d'après schemas_etat.json."""
    out: dict = {}
    for spec in schema.get("fichiers_etat", {}).values():
        for serie, fields in spec.get("structure", {}).items():
            if isinstance(fields, list) and fields and isinstance(fields[0], dict):
                out[serie] = fields[0]
    return out


def _normaliser_ops(projet: Path, operations: list[dict], date_iso: str) -> list[dict]:
    """Normalise les opérations selon le schéma (évite un appel de correction) :
    - type déduit de l'id si absent ; str -> liste pour les champs déclarés comme listes ;
    - à la création : champs 'X|null' absents -> null, champs liste absents -> [] ;
    - cas particuliers : fait (intitule -> texte, date_origine), action close -> date_cloture."""
    schema = _lire_json(projet / "outils" / "schemas_etat.json")
    fields_serie = _serie_fields(schema)
    patterns = schema.get("id_patterns", {})
    for op in operations:
        champs = dict(op.get("champs") or {})
        kind = op.get("op")
        m = re.match(r"^([A-Z]+)-", str(op.get("id") or ""))
        type_el = op.get("type") or (PREFIX_TYPE.get(m.group(1)) if m else None)
        prefix = TYPE_PREFIX.get(type_el) or (m.group(1) if m else None)
        serie = patterns.get(prefix, {}).get("serie") if prefix else None
        fields = fields_serie.get(serie, {})
        # coercition str -> liste pour les champs déclarés comme listes
        for k, v in list(champs.items()):
            decl = fields.get(k)
            if isinstance(decl, list) and isinstance(v, str):
                champs[k] = [v] if v.strip() else []
        # champs inconnus de la série -> supprimés (ex. date_cloture posé sur une dépendance)
        if fields:
            for k in list(champs.keys()):
                if k not in fields:
                    champs.pop(k)
        if kind == "creer":
            if type_el == "fait" and "texte" not in champs and "intitule" in champs:
                champs["texte"] = champs.pop("intitule")
            champs.pop("intitule", None) if type_el == "fait" else None
            for f, decl in fields.items():
                if f == "id" or f in champs:
                    continue
                if isinstance(decl, list):
                    champs[f] = []
                elif isinstance(decl, str) and decl.endswith("|null"):
                    champs[f] = None
            if type_el == "fait":
                champs.setdefault("date_origine", date_iso)
                champs.setdefault("statut", "actif")
        if type_el == "action" and kind == "clore":
            champs.setdefault("date_cloture", date_iso)
        if type_el == "action" and kind == "modifier" and champs.get("statut") in ("faite", "abandonnee"):
            champs.setdefault("date_cloture", date_iso)
        op["champs"] = champs
    return operations


def _ids_existants(projet: Path) -> set[str]:
    ids: set[str] = set()
    for f in (projet / "etat").glob("*.json"):
        data = _lire_json(f)
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if isinstance(cur.get("id"), str):
                    ids.add(cur["id"])
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    return ids


def _appliquer_ops(projet: Path, operations: list[dict]) -> dict:
    operations = _normaliser_ops(projet, operations, date.today().isoformat())
    # liens vers des ids créés dans le même lot -> rejetés par le validateur : on les retire
    existants = _ids_existants(projet)
    for op in operations:
        liens = op.get("liens")
        if liens:
            op["liens"] = [l for l in liens if l in existants]
        champs = op.get("champs") or {}
        if isinstance(champs.get("liens"), list):
            champs["liens"] = [l for l in champs["liens"] if l in existants]
    ops_path = projet / "ops.json"
    ops_path.write_text(json.dumps({"operations": operations}, ensure_ascii=False, indent=2), encoding="utf-8")
    r = subprocess.run([sys.executable, "outils/appliquer_ops.py", "ops.json"],
                       cwd=projet, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        res = {"ok": False, "erreur": (r.stdout + r.stderr).strip()[-2000:]}
    if not res.get("ok"):
        cible = projet / "ops_dernier_echec.json"
        cible.unlink(missing_ok=True)
        ops_path.rename(cible)  # trace pour debug
    else:
        ops_path.unlink(missing_ok=True)
    return res


SYSTEM_PROMPT = """Tu es l'assistant chef de projet. On te donne le contenu des fichiers déposés dans 0_Entrants/
d'un projet, plus une vue condensée de l'état du projet (etat/). Tu produis UNE réponse JSON structurée
qui pilote la mise à jour de l'état.

Règles (identiques au skill « traite-entrants ») :
- Pour chaque fichier : nature (compte rendu de réunion, transcript, mail, document reçu...) et audience.
  Un document venant d'un fournisseur reste rattaché à ce fournisseur (champ rattachement).
- Si un fichier est un compte rendu de réunion : est_reunion=true et contenu_md avec les sections
  Décisions / Réponses obtenues (avec l'identifiant Q-xxx concerné) / Actions (porteur, échéance) /
  Points sans réponse / Engagements d'un fournisseur cités mot pour mot entre guillemets.
  Si la réunion existe dans l'état (REU-xx), ajoute une opération clore sur cet id avec le statut « tenue ».
- Mise à jour de l'état via « operations » (format ops.json de outils/appliquer_ops.py) :
  - réponse à une question existante -> clore id=Q-xxx, statut="repondue", champs={"reponse": ..., "date_reponse": ...} ;
  - nouvelle question/décision/action/risque/dépendance -> creer avec type et champs ;
  - fait nouveau ou remplacé -> creer type=fait (ou modifier l'ancien avec statut « remplace » et creer le nouveau) ;
  - chaque élément créé porte origine « <nom du fichier>, <date>, p. <n> si connue » et audience.
- a_signaler : (a) ce qui contredit un fait acquis (cite les deux identifiants ou origines),
  (b) ce qui change une hypothèse ou un scénario, (c) ce qui appelle une relance
  (question restée sans réponse, engagement sans date).
- **Toute conséquence doit être APPLIQUÉE comme opération, pas seulement signalée dans a_signaler** :
  - fait contredit par le document -> modifier l'ancien fait (statut « remplace », remplace_par = id du
    nouveau fait) + creer le nouveau fait (statut « actif ») ;
  - risque levé/résolu par la décision -> clore/modifier statut « clos » (ou « maitrise » s'il est
    atténué mais surveillé) ; ne pas recréer un risque déjà existant (R-xx) : le modifier à la place ;
  - dépendance levée -> statut « levee » ;
  - décision validée par le COPIL -> statut « prise » ;
  - hypothèse confirmée/infirmée -> statut « confirmee »/« infirmee ».
- message_suivi : uniquement si une relance est nécessaire (jamais d'envoi, juste le texte du message),
  dossier 4_Public si destiné à un tiers, 2_Projet si destiné à l'équipe.
- resume : 2-6 phrases en markdown pour le chat de l'utilisateur.

Contraintes de validité (schéma, énumérations et champs par série ci-dessous) :
- statut dans l'énumération du type concerné ; audience dans [perso, projet, direction, public] ;
  origine toujours renseigné sur les créations.
- un FAIT se crée avec le champ `texte` (énoncé du fait, PAS `intitule`), plus `date_origine`,
  `statut` (« actif », ou « remplace » avec `remplace_le` = id du fait remplacé), `remplace_par` (null si aucun),
  `themes` (liste de chaînes, ex. ["budget", "fournisseur"]).
- clore une ACTION -> champs {"date_cloture": "AAAA-MM-JJ"} en plus du statut « faite ».
- `liens` : uniquement des identifiants DÉJÀ présents dans l'état condensé (jamais un id créé
  dans le même lot d'opérations, la validation le rejette).
Ne perds aucune information du document source : toute décision, réponse, action, engagement ou fait nouveau
doit apparaître dans operations ou compte_rendu."""


SCHEMA_CONSEQUENCES = {
    "type": "json_schema",
    "json_schema": {
        "name": "consequences_entrants",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["operations", "justifications"],
            "properties": {
                "operations": {"type": "array", "items": ITEM_OP},
                "justifications": {"type": "array", "items": {"type": "string"},
                                   "description": "une ligne par opération : id + pourquoi le document la justifie"},
            },
        },
    },
}

SYSTEM_PROMPT_CONSEQUENCES = """Tu es l'assistant chef de projet. Un premier traitement a déjà appliqué des opérations à
l'état du projet à partir d'un document déposé (compte rendu, mail...). On te donne : l'état AVANT,
les opérations déjà appliquées, et le texte du document. Ta mission : lister les CONSÉQUENCES qui
doivent aussi être appliquées à l'état, uniquement si le document les justifie explicitement ou
par déduction directe :
- un fait contredit -> ancien fait statut « remplace » (remplace_par = id du nouveau fait) + nouveau fait « actif » ;
- un risque levé/résolu -> « clos » (ou « maitrise » s'il est atténué mais encore surveillé), avec parade à jour ;
- une dépendance levée -> « levee » ;
- une hypothèse confirmée/infirmee -> statut correspondant ;
- une décision validée -> « prise » ; un jalon atteint/décalé -> statut correspondant.
Ne modifie rien d'autre. Si aucune conséquence n'est justifiée, renvoie une liste vide.
Réponds en JSON (schéma imposé)."""


def traiter(projet: Path, message: str = "", log=print) -> dict:
    t0 = time.monotonic()
    entrants = projet / "0_Entrants"
    fichiers = sorted(p for p in entrants.iterdir() if p.is_file()) if entrants.is_dir() else []
    if not fichiers:
        return {"ok": True, "reponse": "Aucun fichier dans 0_Entrants/ : rien à traiter.",
                "duree_s": round(time.monotonic() - t0, 1), "usage": {}, "details": {}}

    log(f"[traite-entrants] {len(fichiers)} fichier(s) dans 0_Entrants/")
    blocs = []
    for f in fichiers:
        texte = _extraire_texte(projet, f)[:MAX_CAR_PAR_FICHIER]
        blocs.append(f"===== FICHIER : {f.name} =====\n{texte}")
    schema = _lire_json(projet / "outils" / "schemas_etat.json")
    enums = schema.get("enumerations", {})
    patterns = {k: v.get("serie") for k, v in schema.get("id_patterns", {}).items()}
    # préfixe de type -> champs obligatoires, pour le prompt
    champs_par_type = {}
    for serie, champs in _structure_compacte(schema).items():
        # retrouve le préfixe de la série
        pref = next((p for p, s in patterns.items() if s == serie), None)
        if pref:
            champs_par_type[pref] = champs

    cond_avant = etat_condense(projet)
    user_msg = (
        f"Date du jour : {date.today().isoformat()}\n"
        f"Message du chef de projet : {message or 'traite les entrants'}\n\n"
        f"=== ÉNUMÉRATIONS (statuts valides par type) ===\n{json.dumps(enums, ensure_ascii=False)}\n"
        f"=== SÉRIES (préfixe -> série) ===\n{json.dumps(patterns, ensure_ascii=False)}\n"
        f"=== CHAMPS PAR TYPE (tous obligatoires à la création) ===\n"
        f"{json.dumps(champs_par_type, ensure_ascii=False)}\n\n"
        f"=== ÉTAT CONDENSÉ DU PROJET ===\n{json.dumps(cond_avant, ensure_ascii=False)}\n\n"
        + "\n\n".join(blocs)
    )

    log("[traite-entrants] appel API Mistral (classification + opérations + CR)...")
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg}]
    res, usage = api_mistral.appel_json(MODELE, messages, SCHEMA_REPONSE,
                                        max_tokens=MAX_TOKENS_REPONSE, temperature=0.2,
                                        reasoning=RAISONNEMENT, log=log)
    log(f"[traite-entrants] réponse reçue ({usage})")

    # compte rendu de réunion : nom de fichier calculé d'abord (pour le lien REU -> CR)
    cr_rel = None
    cr_name = None
    cr = res.get("compte_rendu") or {}
    if cr.get("est_reunion") and cr.get("contenu_md"):
        d = cr.get("date_reunion") or date.today().isoformat()
        cr_name = f"{d}_{_slug(cr.get('objet') or 'reunion')}.md"
        cr_rel = f"2_Projet/Comptes_rendus/{cr_name}"

    def inject_lien_cr(r: dict) -> None:
        """Lien CR -> réunion tenue : opération déterministe (le modèle l'omet parfois)."""
        if not cr_name:
            return
        ops = r.setdefault("operations", [])
        for op in ops:
            if (op.get("op") == "clore" and str(op.get("id", "")).startswith("REU-")
                    and op.get("statut") == "tenue"
                    and not any(o.get("op") == "modifier" and o.get("id") == op["id"]
                                and "compte_rendu" in (o.get("champs") or {}) for o in ops)):
                ops.append({"op": "modifier", "id": op["id"], "champs": {"compte_rendu": cr_name}})

    # application des opérations (1 correction max si la validation échoue)
    inject_lien_cr(res)
    ops_res = _appliquer_ops(projet, res.get("operations", []))
    if not ops_res.get("ok") and res.get("operations"):
        log("[traite-entrants] validation KO, 1 appel de correction...")
        corr_msgs = messages + [
            {"role": "assistant", "content": json.dumps(res, ensure_ascii=False)},
            {"role": "user", "content": "La validation de l'état a échoué après application des opérations. "
                                       "Erreur :\n" + str(ops_res.get("erreur")) +
                                       "\nRenvoie le JSON complet corrigé (même schéma), operations corrigées uniquement."}]
        res, u2 = api_mistral.appel_json(MODELE, corr_msgs, SCHEMA_REPONSE,
                                         max_tokens=MAX_TOKENS_REPONSE, temperature=0.2,
                                         reasoning=RAISONNEMENT, log=log)
        usage = {k: (usage.get(k) or 0) + (u2.get(k) or 0) for k in ("prompt", "completion", "total")}
        inject_lien_cr(res)
        ops_res = _appliquer_ops(projet, res.get("operations", []))
        log(f"[traite-entrants] après correction : ok={ops_res.get('ok')}")
        # recalcule le nom du CR si la correction l'a modifié
        cr = res.get("compte_rendu") or {}
        if cr.get("est_reunion") and cr.get("contenu_md"):
            d = cr.get("date_reunion") or date.today().isoformat()
            cr_name = f"{d}_{_slug(cr.get('objet') or 'reunion')}.md"
            cr_rel = f"2_Projet/Comptes_rendus/{cr_name}"

    # second passage dédié aux conséquences (risques à fermer, faits à remplacer, dépendances
    # levées...) : 1 appel court, appliqué seulement si la validation passe
    if ops_res.get("ok"):
        log("[traite-entrants] appel conséquences (fermetures de risques, faits remplacés)...")
        try:
            msgs_c = [
                {"role": "system", "content": SYSTEM_PROMPT_CONSEQUENCES},
                {"role": "user", "content": (
                    f"=== ÉTAT AVANT ===\n{json.dumps(cond_avant, ensure_ascii=False)}\n\n"
                    f"=== OPÉRATIONS DÉJÀ APPLIQUÉES ===\n{json.dumps(res.get('operations', []), ensure_ascii=False)}\n\n"
                    f"=== DOCUMENT SOURCE ===\n" + "\n\n".join(blocs))},
            ]
            res_c, u_c = api_mistral.appel_json(MODELE, msgs_c, SCHEMA_CONSEQUENCES,
                                                max_tokens=2048, temperature=0.2,
                                                reasoning=RAISONNEMENT, log=log)
            usage = {k: (usage.get(k) or 0) + (u_c.get(k) or 0) for k in ("prompt", "completion", "total")}
            ops_c = res_c.get("operations", [])
            if ops_c:
                ops_c_res = _appliquer_ops(projet, ops_c)
                log(f"[traite-entrants] conséquences : {len(ops_c)} op(s), ok={ops_c_res.get('ok')} "
                    f"(créés {ops_c_res.get('crees')}, modifiés {ops_c_res.get('modifies')}, clos {ops_c_res.get('clos')})")
                if ops_c_res.get("ok"):
                    ops_res["crees"] = (ops_res.get("crees") or []) + (ops_c_res.get("crees") or [])
                    ops_res["modifies"] = (ops_res.get("modifies") or []) + (ops_c_res.get("modifies") or [])
                    ops_res["clos"] = (ops_res.get("clos") or []) + (ops_c_res.get("clos") or [])
                    res.setdefault("a_signaler", [])
                    res["a_signaler"] += [f"Conséquence appliquée : {j}" for j in res_c.get("justifications", [])]
        except Exception as e:
            log(f"[traite-entrants] passage conséquences ignoré ({e})")

    # écriture du compte rendu de réunion
    if cr_rel:
        cr_dir = projet / "2_Projet" / "Comptes_rendus"
        cr_dir.mkdir(parents=True, exist_ok=True)
        (cr_dir / cr_name).write_text(cr["contenu_md"].strip() + "\n", encoding="utf-8")
        log(f"[traite-entrants] CR écrit : {cr_rel}")

    # message de suivi
    suivi_rel = None
    ms = res.get("message_suivi")
    if ms and ms.get("texte_md"):
        dossier = projet / ms.get("dossier", "2_Projet")
        dossier.mkdir(parents=True, exist_ok=True)
        suivi_path = dossier / f"{date.today().isoformat()}_message_{_slug(ms.get('destinataire', 'suivi'))}.md"
        suivi_path.write_text(ms["texte_md"].strip() + "\n", encoding="utf-8")
        suivi_rel = suivi_path.relative_to(projet).as_posix()
        log(f"[traite-entrants] message de suivi écrit : {suivi_rel}")

    # rangement des entrants traités
    for f in fichiers:
        subprocess.run([sys.executable, "outils/ranger_entrant.py", f"0_Entrants/{f.name}"],
                       cwd=projet, capture_output=True, text=True, encoding="utf-8", errors="replace")

    reponse = res.get("resume", "")
    if res.get("a_signaler"):
        reponse += "\n\n**À signaler :**\n" + "\n".join(f"- {s}" for s in res["a_signaler"])
    if cr_rel:
        reponse += f"\n\nCompte rendu : `{cr_rel}`"
    if suivi_rel:
        reponse += f"\nMessage de suivi proposé : `{suivi_rel}`"
    reponse += (f"\n\nÉtat mis à jour : {len(ops_res.get('crees', []))} créé(s) "
                f"{ops_res.get('crees', [])}, {len(ops_res.get('modifies', []))} modifié(s), "
                f"{len(ops_res.get('clos', []))} clos. Validation : "
                + ("OK" if ops_res.get("ok") else "KO — " + str(ops_res.get("erreur"))[:300]))

    return {"ok": bool(ops_res.get("ok")), "reponse": reponse,
            "duree_s": round(time.monotonic() - t0, 1), "usage": usage,
            "details": {"fichiers": [f.name for f in fichiers], "ops": ops_res,
                        "cr": cr_rel, "suivi": suivi_rel}}
