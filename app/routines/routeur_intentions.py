"""Routeur d'intentions hybride (amélioration du plan 18, étape 2).

Niveau 1 : détecteur par mots-clés + Levenshtein flou (gratuit, instantané) — déplacé ici
depuis app/main.py, conservé tel quel (detecter_routine).
Niveau 2 : classifieur LLM (JSON schema strict via api_mistral.appel_json), appelé UNIQUEMENT
si le niveau 1 ne conclut pas, et seulement si CDP_ROUTE_LLM != "0".

decider() retourne une décision :
  {"action": "routine",   "routine": <nom>, "plan": {...}|None, "confiance": float, "moteur": "niveau1"|"llm"|"clarif_oui"}
  {"action": "clarifier", "question": <str>, "intent": <nom>, "confiance": float, "moteur": "llm"}
  {"action": "chat_libre", "moteur": <str>, "confiance": float}

Boucle de clarification « reformuler -> oui/non » : déclenchée seulement si la confiance du LLM
est entre SEUIL_BAS et SEUIL_HAUT. « oui » lance la routine proposée ; « non » seul -> chat libre ;
« non, <nouvel input> » -> on repart en détection sans boucler. Max CDP_ROUTE_MAX_RELANCES relances
puis chat libre : jamais de boucle infinie.

Fallback gracieux : pas de clé API / appel en échec -> chat_libre (jamais de blocage de l'UI).

Logs de routage : _runs/routage.jsonl (ts, message, moteur, intent, confiance, latence).
Cache du niveau 2 en mémoire (hash du message normalisé + 3 derniers échanges) — CDP_ROUTE_CACHE=0.
État de clarification persistant : _runs/clarification.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from . import api_mistral


# ---------- niveau 1 : détection par mots-clés + flou (déplacé depuis app/main.py) ----------

def _normalise(s: str) -> str:
    """minuscules, sans accents, ponctuation -> espaces (pour la détection d'intention)."""

    import unicodedata
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))

    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _levenshtein(a: str, b: str, plafond: int = 3) -> int:
    """Distance d'édition, avec arrêt anticipé si > plafond."""

    if abs(len(a) - len(b)) > plafond:

        return plafond + 1

    prec = list(range(len(b) + 1))

    for i, ca in enumerate(a, 1):

        cur = [i]

        mini = i

        for j, cb in enumerate(b, 1):

            v = min(prec[j] + 1, cur[j - 1] + 1, prec[j - 1] + (ca != cb))

            cur.append(v)

            mini = min(mini, v)

        if mini > plafond:

            return plafond + 1

        prec = cur

    return prec[-1]


def _contient_flou(texte_norm: str, cibles: list[str], tol: int = 2) -> bool:
    """True si un mot du texte est à distance de Levenshtein <= tol d'une cible
    (mots de 4+ caractères) — tolère fautes de frappe et transpositions (« trzite », « ehtrants »)."""

    for m in texte_norm.split():

        if len(m) < 4:

            continue

        for t in cibles:

            if abs(len(m) - len(t)) <= tol and _levenshtein(m, t, tol) <= tol:

                return True

    return False


VERBES_TRAITEMENT = ["traite", "traiter", "traites", "traitement", "traitex"]

CIBLES_ENTRANTS = ["entrant", "entrants", "enbrant", "enbrants"]

CIBLES_DEPOSE = ["depose", "deposes", "deposer", "deposez", "depot", "deposerai"]

CIBLES_COPIL = ["copil", "copils", "pilotage", "comite", "comiter"]

CIBLES_LIVRABLE = ["support", "pptx", "powerpoint", "deck", "diapo", "diaporama", "presentation",
                   "slides"]

VERBES_PRODUCTION = ["prepare", "preparer", "genere", "generer", "produis", "produire",
                     "redige", "rediger", "fait", "faire", "cree", "creer", "elabore", "elaborer"]


def detecter_routine(message: str) -> str | None:
    """Détecte la routine standard demandée, tolérante aux fautes de frappe (Levenshtein <= 2
    sur chaque mot-clé) et aux formulations :
    « trzite les ehtrants », « Traite les enbrants », « je voudrais que tu traites les entrants »,
    « traite les entrants stp », « j'ai déposé un fichier » -> traite_entrants ;
    « preapre le suport de copli », « génère un pptx pour le copil », « fait le deck du comité
    de pilotage » -> support_copil. None sinon (chat libre -> Vibe)."""

    n = _normalise(message)

    if not n:

        return None

    # --- traite les entrants : verbe de traitement + mot « entrant », ou « j'ai déposé » ---

    if (_contient_flou(n, CIBLES_DEPOSE)

            or (_contient_flou(n, CIBLES_ENTRANTS) and _contient_flou(n, VERBES_TRAITEMENT))):

        return "traite_entrants"

    # --- support de COPIL : mot « copil/pilotage/comité » + livrable ou verbe de production ---

    cible_copil = _contient_flou(n, CIBLES_COPIL) or "comite de pilotage" in n

    cible_livrable = (_contient_flou(n, CIBLES_LIVRABLE)

                      or _contient_flou(n, VERBES_PRODUCTION))

    if cible_copil and cible_livrable:

        return "support_copil"

    # --- note / document Word (.docx) : « docx » ou mot « word », hors COPIL et hors entrants ---

    cible_docx = _contient_flou(n, ["docx", "docxx"]) or f" {n} ".find(" word ") >= 0

    if cible_docx and not cible_copil and not _contient_flou(n, CIBLES_ENTRANTS):

        return "note_docx"

    return None


# ---------- registre d'intentions (déclaratif : ajouter une routine = ajouter une entrée) ----------

CHAT_LIBRE = "chat_libre"

REGISTRE_INTENTIONS: dict[str, dict] = {
    "traite_entrants": {
        "description": "Traiter les documents déposés dans 0_Entrants (comptes rendus, CR de COPIL, "
                       "mails) : les lire, extraire faits / décisions / actions, mettre à jour l'état du projet.",
        "exemples": [
            "traite les entrants",
            "j'ai déposé un CR de COPIL, peux-tu le traiter ?",
            "analyse les nouveaux documents dans les entrants",
            "intègre le compte rendu reçu ce matin dans l'état du projet",
        ],
        "parametres": ["dossier_entrants", "filtres_éventuels"],
    },
    "support_copil": {
        "description": "Produire le support de présentation (PPTX) du comité de pilotage / COPIL "
                       "à partir de l'état courant du projet.",
        "exemples": [
            "prépare le support de COPIL",
            "génère le pptx pour le copil de jeudi",
            "fait le deck du comité de pilotage",
        ],
        "parametres": ["date_ou_titre_du_copil", "sections_souhaitées"],
    },
    "note_docx": {
        "description": "Rédiger une note / un document Word (.docx) à la charte Groupe (note de synthèse, "
                       "note de décision, rapport d'avancement), déposé dans 3_Direction.",
        "exemples": [
            "rédige la note de synthèse pour la direction en docx",
            "produis un rapport word sur l'avancement du projet",
            "écris la note de décision pour le comité de direction",
        ],
        "parametres": ["titre_souhaité", "audience", "sujet"],
    },
}


def _env_float(cle: str, defaut: float) -> float:
    try:
        return float(os.environ.get(cle, str(defaut)))
    except ValueError:
        return defaut


def _route_llm_actif() -> bool:
    return os.environ.get("CDP_ROUTE_LLM", "1") != "0"


def _seuil_haut() -> float:
    return _env_float("CDP_ROUTE_SEUIL_HAUT", 0.8)


def _seuil_bas() -> float:
    return _env_float("CDP_ROUTE_SEUIL_BAS", 0.5)


def _max_relances() -> int:
    return max(1, int(_env_float("CDP_ROUTE_MAX_RELANCES", 2)))


def _cache_actif() -> bool:
    return os.environ.get("CDP_ROUTE_CACHE", "1") != "0"


def _modele() -> str:
    return os.environ.get("CDP_MODELE_ROUTE", "mistral-small-latest")


# ---------- niveau 2 : classifieur LLM ----------

_CACHE: dict[str, dict] = {}
_CACHE_LOCK = threading.Lock()


def _schema_intentions() -> dict:
    noms = list(REGISTRE_INTENTIONS) + [CHAT_LIBRE]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "classification_intention",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["intent", "confiance", "plan"],
                "properties": {
                    "intent": {"type": "string", "enum": noms,
                               "description": "routine standard détectée, ou chat_libre si aucune"},
                    "confiance": {"type": "number", "minimum": 0, "maximum": 1,
                                   "description": "0 = aucune idée, 1 = certitude absolue"},
                    "plan": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["resume", "parametres"],
                        "properties": {
                            "resume": {"type": "string",
                                        "description": "reformulation en UNE phrase de ce que l'utilisateur demande"},
                            "parametres": {"type": "object",
                                           "additionalProperties": {"type": "string"},
                                           "description": "clé = nom du paramètre, valeur = texte extrait "
                                                          "(objet vide {} si rien)"},
                        },
                    },
                },
            },
        },
    }


def _system_prompt() -> str:
    bloc = []
    for nom, r in REGISTRE_INTENTIONS.items():
        ex = "\n".join(f"  - {e}" for e in r["exemples"])
        bloc.append(f"### {nom}\n{r['description']}\nExemples de formulations :\n{ex}")
    return f"""Tu es le routeur d'intentions de l'assistant chef de projet (application locale).
On te fournit l'historique récent de la conversation et le dernier message de l'utilisateur.
Ta tâche : décider si ce message déclenche une ROUTINE standard (procédure automatisée) ou s'il
relève du CHAT LIBRE (salutation, question d'information, discussion, demande non prévue).

Routines disponibles :
{chr(10).join(bloc)}

Règles :
- intent = "chat_libre" pour toute demande hors des 3 routines ci-dessus.
- confiance : 1.0 si la correspondance est certaine, 0.6-0.8 si probable mais ambiguë, < 0.5 si douteux.
- plan.resume : reformulation en UNE phrase de ce que l'utilisateur demande.
- plan.parametres : paramètres extraits de la demande (titre, date, audience, dossier...), vide si rien.
Réponds UNIQUEMENT en JSON (schéma imposé)."""


def _cle_cache(message: str, historique: list[dict]) -> str:
    h = "|".join(f"{m.get('role')}:{str(m.get('texte', ''))[:200]}" for m in historique[-3:])
    return hashlib.sha1((_normalise(message) + "||" + h).encode("utf-8")).hexdigest()


def classifier_intention(message: str, historique: list[dict] | None = None, log=print) -> dict:
    """Classifieur LLM (niveau 2). Retourne le JSON du modèle ({intent, confiance, plan, _usage}).

    Lève api_mistral.ApiMistralError si l'appel échoue (pas de clé, réseau...) : l'appelant
    retombe alors sur le chat libre.
    """

    historique = historique or []
    cle = _cle_cache(message, historique)
    if _cache_actif():
        with _CACHE_LOCK:
            if cle in _CACHE:
                log("[routeur] niveau 2 : réponse en cache")
                return _CACHE[cle]
    modele = _modele()
    raisonnement = "none" if modele.startswith("mistral-small") else "low"
    hist_txt = "\n".join(f"{m.get('role', '?')} : {str(m.get('texte', ''))[:300]}"
                         for m in historique[-6:]) or "(début de conversation)"
    messages = [
        {"role": "system", "content": _system_prompt()},
        {"role": "user", "content": f"Historique récent de la conversation :\n{hist_txt}\n\n"
                                    f"Dernier message de l'utilisateur :\n{message}"},
    ]
    res, usage = api_mistral.appel_json(modele, messages, _schema_intentions(),
                                        max_tokens=512, temperature=0.0,
                                        reasoning=raisonnement, log=log)
    res["_usage"] = usage
    if _cache_actif():
        with _CACHE_LOCK:
            _CACHE[cle] = res
    return res


# ---------- état de clarification (persistant par projet) ----------

MOTS_OUI = {"oui", "ok", "okay", "daccord", "vas y", "ca marche", "cest ca", "exact",
            "exactement", "confirme", "je confirme", "go", "c est bon", "c est ca"}
MOTS_NON = {"non", "nop", "annule", "annuler", "pas ca", "ca va pas", "pas ça", "raté"}


def est_oui(message: str) -> bool:
    n = _normalise(message)
    return bool(n) and (n in MOTS_OUI or n.startswith("oui ") or n == "oui")


def est_non(message: str) -> bool:
    n = _normalise(message)
    if not n:
        return False
    premier = n.split()[0]
    return n in MOTS_NON or (premier in MOTS_NON and n.startswith(premier))


def _reste_apres_non(message: str) -> str:
    """Le message privé de son « non » initial — pour détecter un nouvel input derrière."""
    n = _normalise(message)
    mots = n.split()
    if mots and mots[0] in MOTS_NON:
        mots = mots[1:]
    return " ".join(mots)


def _fichier_clarification(projet: Path) -> Path:
    return projet / "_runs" / "clarification.json"


def lire_clarification(projet: Path) -> dict | None:
    f = _fichier_clarification(projet)
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def ecrire_clarification(projet: Path, etat: dict) -> None:
    f = _fichier_clarification(projet)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(etat, ensure_ascii=False, indent=2), encoding="utf-8")


def raz_clarification(projet: Path) -> None:
    _fichier_clarification(projet).unlink(missing_ok=True)


# ---------- logs de routage ----------

def _log_routage(projet: Path, message: str, decision: dict, t0: float) -> None:
    try:
        f = projet / "_runs" / "routage.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": datetime.now().isoformat(timespec="milliseconds"),
                 "message": message[:500],
                 "latence_s": round(time.monotonic() - t0, 2),
                 **{k: v for k, v in decision.items() if k != "question"}}
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------- décision ----------

def decider(projet: Path, message: str, historique: list[dict] | None = None, log=print) -> dict:
    """Décision de routage pour un nouveau message utilisateur (voir docstring du module).

    Ne fait jamais d'appel LLM si le niveau 1 conclut, ni si CDP_ROUTE_LLM=0.
    Ne boucle jamais : la clarification est plafonnée à CDP_ROUTE_MAX_RELANCES relances.
    """
    historique = historique or []
    t0 = time.monotonic()

    # --- réponse à une question de clarification en attente ---
    etat = lire_clarification(projet)
    if etat and etat.get("en_attente"):
        if est_oui(message):
            raz_clarification(projet)
            d = {"action": "routine", "routine": etat.get("intent"), "plan": etat.get("plan"),
                 "confiance": float(etat.get("confiance") or 1.0), "moteur": "clarif_oui"}
            _log_routage(projet, message, d, t0)
            return d
        if est_non(message):
            raz_clarification(projet)
            reste = _reste_apres_non(message)
            if any(len(w) >= 4 for w in reste.split()):
                # « non, <nouvel input> » : on repart en détection sans boucler sur la clarification
                # (l'état vient d'être remis à zéro, la récursion ne peut pas reboucler)
                return decider(projet, message, historique, log=log)
            d = {"action": "chat_libre", "moteur": "clarif_non", "confiance": 0.0}
            _log_routage(projet, message, d, t0)
            return d
        # réponse ambiguë à la question -> on compte une relance, puis on re-classifie ci-dessous
        relances = int(etat.get("relances", 1)) + 1
        if relances > _max_relances():
            raz_clarification(projet)
            d = {"action": "chat_libre", "moteur": "clarif_max_relances", "confiance": 0.0}
            _log_routage(projet, message, d, t0)
            return d
        etat["relances"] = relances
        ecrire_clarification(projet, etat)

    # --- niveau 1 : mots-clés + flou (gratuit, instantané) ---
    r = detecter_routine(message)
    if r:
        d = {"action": "routine", "routine": r, "plan": None, "confiance": 1.0, "moteur": "niveau1"}
        _log_routage(projet, message, d, t0)
        return d

    # --- niveau 2 : classifieur LLM ---
    if not _route_llm_actif():
        d = {"action": "chat_libre", "moteur": "niveau1_seul", "confiance": 0.0}
        _log_routage(projet, message, d, t0)
        return d
    try:
        res = classifier_intention(message, historique, log=log)
    except api_mistral.ApiMistralError as e:
        log(f"[routeur] appel LLM en échec ({e}) -> chat libre")
        d = {"action": "chat_libre", "moteur": "llm_erreur", "confiance": 0.0, "erreur": str(e)[:200]}
        _log_routage(projet, message, d, t0)
        return d
    intent = res.get("intent") or CHAT_LIBRE
    try:
        conf = float(res.get("confiance") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    plan = res.get("plan") if isinstance(res.get("plan"), dict) else {}
    if intent not in REGISTRE_INTENTIONS or conf < _seuil_bas():
        d = {"action": "chat_libre", "moteur": "llm", "intent": intent,
             "confiance": conf, "plan": plan}
        _log_routage(projet, message, d, t0)
        return d
    if conf >= _seuil_haut():
        d = {"action": "routine", "routine": intent, "plan": plan, "confiance": conf, "moteur": "llm"}
        _log_routage(projet, message, d, t0)
        return d
    # confiance moyenne -> reformuler puis oui/non (une seule question, relances plafonnées)
    resume = (plan.get("resume") or "").strip() or intent
    question = (f"J'ai compris que tu voulais : « {resume} » → routine `{intent}`. "
                f"C'est bien ça ? (oui / non — si non, dis-moi directement ce que tu veux faire)")
    ecrire_clarification(projet, {"en_attente": True, "intent": intent, "plan": plan,
                                   "confiance": conf, "relances": 1, "question": question})
    d = {"action": "clarifier", "question": question, "intent": intent,
         "confiance": conf, "moteur": "llm"}
    _log_routage(projet, message, d, t0)
    return d
