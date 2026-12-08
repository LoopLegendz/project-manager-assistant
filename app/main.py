#!/usr/bin/env python3
"""Application web locale : assistant chef de projet.

Lancement : uvicorn app.main:app --host 127.0.0.1 --port 8000   (depuis assistant-cdp/)

Routes sync (bloquantes) pour les runs Vibe : FastAPI les exécute dans un threadpool.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vibe_runner import (  # noqa: E402
    LOCK_PEREMPTION_S,
    THINKING_NIVEAUX,
    compacter_session,
    dernier_export,
    lire_runs,
    run_vibe,
    verrou_info,
    verrou_projet,
    RunOccupeError,
)

APP = Path(__file__).resolve().parents[1]
TEMPLATE = APP / "template_projet"
PROJETS = APP / "projets"
PROMPTS = APP / "prompts"
STATIC = Path(__file__).resolve().parent / "static"

# Perf chat (15_Plan_perf_chat.md) : profils de requête, seuils de contexte, raisonnement.
CONTEXTE_MAX_TOKENS = int(os.environ.get("CDP_CONTEXTE_MAX_TOKENS", "1000000"))  # fenêtre mistral-large-4-0
SEUIL_ALERTE_CONTEXTE = 0.70
SEUIL_COMPACTION_CONTEXTE = 0.90
PROFILS_CHAT = {
    "simple": {"max_turns": 10, "max_price": 0.5, "timeout_s": 300, "thinking": "medium"},
    # audit latence 18 : raisonnement "low" pour les routines longues (51 % des tokens générés
    # sont du raisonnement ; "low" suffit pour une procédure connue)
    "long": {"max_turns": 40, "max_price": 2.0, "timeout_s": 900, "thinking": "low"},
}
ROUTINE_LONGUE_RE = re.compile(
    r"traite les entrants|powerpoint|pptx|livrable|note de décision|rédige|prépare|support|docx|xlsx|scénario|complet",
    re.IGNORECASE,
)
# Routeur d'intention (plan 18, étape 2) : routines standard exécutées en appel direct à l'API
# Mistral (pipeline Python + 1-2 appels) quand CDP_MOTEUR=direct (défaut) ; CDP_MOTEUR=vibe pour
# tout repasser par Vibe.
MOTEUR = os.environ.get("CDP_MOTEUR", "direct")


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

app = FastAPI(title="Assistant chef de projet")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def revalider_static(request, call_next):
    """Cache-Control: no-cache sur /static/* : le navigateur revalide toujours (If-Modified-Since
    -> 304 si inchangé). Sans cela, StaticFiles ne pose aucun en-tête et le navigateur applique un
    cache heuristique (10 % de l'âge du fichier) : une vieille version de documents.js/app.css
    peut être servie sans requête au serveur, même après redémarrage."""
    response = await call_next(request)
    p = request.url.path
    if p.startswith("/static/") or p == "/" or p.startswith("/projet/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")


# ---------- helpers ----------

def slugify(nom: str) -> str:
    s = nom.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:60] or "projet"


def projet_path(id_projet: str) -> Path:
    if not SLUG_RE.match(id_projet):
        raise HTTPException(400, f"identifiant de projet invalide : {id_projet!r}")
    p = PROJETS / id_projet
    if not p.is_dir():
        raise HTTPException(404, f"projet introuvable : {id_projet}")
    return p


def lire_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def ecrire_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def etat_parcours(projet: Path) -> dict:
    return lire_json(projet / "_amorcage" / "etat_parcours.json",
                     {"etape": "description", "tour": 0})


def maj_parcours(projet: Path, **kwargs) -> dict:
    p = etat_parcours(projet)
    p.update(kwargs)
    ecrire_json(projet / "_amorcage" / "etat_parcours.json", p)
    return p


def get_session_id(projet: Path) -> str | None:
    f = projet / "_runs" / "session_id.txt"
    return f.read_text(encoding="utf-8").strip() if f.exists() else None


def save_session_id(projet: Path, sid: str) -> None:
    f = projet / "_runs" / "session_id.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(sid, encoding="utf-8")


def append_chat(projet: Path, entree: dict) -> None:
    f = projet / "_runs" / "chat.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    # Audit latence : horodatage de chaque entrée (réception du message, arrivée de la réponse).
    entree = {"ts": datetime.now().isoformat(timespec="milliseconds"), **entree}
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entree, ensure_ascii=False) + "\n")


def lire_chat(projet: Path) -> list[dict]:
    f = projet / "_runs" / "chat.jsonl"
    if not f.exists():
        return []
    return [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]


def remplacer_variables(texte: str, variables: dict[str, str]) -> str:
    for cle, val in variables.items():
        texte = texte.replace("{{" + cle + "}}", val)
    return texte


def lancer_prompt(projet: Path, nom_prompt: str, variables: dict, max_turns: int,
                  max_price: float = 1.0, session_id: str | None = None,
                  timeout_process: float = 900.0) -> dict:
    """Lance un prompt fichier du dossier prompts/ via vibe_runner. Lève HTTPException si occupé.

    Raisonnement par défaut : medium (THINKING_DEFAUT, surchargeable par env CDP_THINKING).
    """
    texte = (PROMPTS / nom_prompt).read_text(encoding="utf-8")
    texte = remplacer_variables(texte, variables)
    try:
        return run_vibe(projet, texte, session_id=session_id, max_turns=max_turns,
                        max_price=max_price, timeout_process=timeout_process, profil="long")
    except RunOccupeError as e:
        raise HTTPException(409, str(e))


def profil_message(message: str) -> str:
    """Profil de requête : 'long' pour les routines lourdes, 'simple' sinon."""
    return "long" if ROUTINE_LONGUE_RE.search(message or "") else "simple"


def contexte_actuel(projet: Path) -> dict:
    """Taille du contexte courant vs fenêtre du modèle + seuils.

    `usage.input_tokens` d'un export.json est un CUMUL sur toutes les requêtes du run
    (constaté : 2,5M cumulé pour 20 steps sur un run réussi, fenêtre modèle = 1M). Le contexte
    d'une requête ≈ cumul / steps du dernier run : c'est ce proxy qui est comparé à la fenêtre.
    """
    _, export = dernier_export(projet)
    usage = (export or {}).get("usage") or {}
    brut = int(usage.get("input_tokens") or 0)
    steps = int(export.get("steps") or 0)
    input_tokens = brut // steps if steps > 1 else brut
    return {
        "input_tokens": input_tokens,
        "input_brut_tokens": brut,
        "steps_dernier_run": steps or None,
        "input_k": round(input_tokens / 1000),
        "fenetre_k": round(CONTEXTE_MAX_TOKENS / 1000),
        "seuil_alerte_k": round(CONTEXTE_MAX_TOKENS * SEUIL_ALERTE_CONTEXTE / 1000),
        "seuil_compaction_k": round(CONTEXTE_MAX_TOKENS * SEUIL_COMPACTION_CONTEXTE / 1000),
        "alerte": input_tokens >= CONTEXTE_MAX_TOKENS * SEUIL_ALERTE_CONTEXTE,
        "compaction_necessaire": input_tokens >= CONTEXTE_MAX_TOKENS * SEUIL_COMPACTION_CONTEXTE,
    }


def extraire_reponse(run: dict) -> str:
    """Extrait le texte final de l'agent depuis le résultat du run.

    En --output json, le stdout est la liste des entries de la session :
    on prend le texte du dernier message 'assistant'.
    """
    out = (run.get("reponse") or "").strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return out
    if isinstance(data, list):
        dernier = None
        for entry in data:
            if entry.get("type") == "message" and entry.get("role") == "assistant":
                dernier = entry
        if dernier:
            textes = [c["text"] for c in dernier.get("content", [])
                      if isinstance(c, dict) and c.get("type") == "text" and c.get("text")]
            if textes:
                return "\n".join(textes)
    if isinstance(data, dict):
        for cle in ("result", "final_output", "output", "text", "message"):
            if isinstance(data.get(cle), str) and data[cle].strip():
                return data[cle]
    return out


# ---------- modèles ----------

class ReponsesIn(BaseModel):
    reponses: dict[str, str]


class ChatIn(BaseModel):
    message: str
    thinking: str | None = None      # whitelist THINKING_NIVEAUX ; appliqué seulement si session neuve
    nouvelle_session: bool = False   # pas de --resume
    compacter: bool = False          # compaction LLM du contexte avant le run


# ---------- pages ----------

@app.get("/", include_in_schema=False)
def accueil():
    return FileResponse(STATIC / "index.html")


@app.get("/projet/{id_projet}", include_in_schema=False)
def page_projet(id_projet: str):
    projet_path(id_projet)  # 404 si inconnu
    return FileResponse(STATIC / "projet.html")


@app.get("/projet/{id_projet}/dashboard", include_in_schema=False)
def page_dashboard(id_projet: str):
    projet_path(id_projet)
    return FileResponse(STATIC / "dashboard.html")


# ---------- API ----------

@app.get("/api/projets")
def liste_projets():
    PROJETS.mkdir(exist_ok=True)
    out = []
    for p in sorted(PROJETS.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        etat = lire_json(p / "etat" / "projet.json", {})
        parcours = etat_parcours(p)
        out.append({
            "id": p.name,
            "nom": etat.get("nom") or p.name,
            "etape": parcours.get("etape", "description"),
        })
    return {"projets": out}


@app.post("/api/projets")
async def creer_projet(
    nom: str = Form(...),
    description: str = Form(...),
    fichiers: list[UploadFile] | None = File(None),
):
    slug = slugify(nom)
    projet = PROJETS / slug
    if projet.exists():
        raise HTTPException(409, f"un projet '{slug}' existe déjà")
    PROJETS.mkdir(exist_ok=True)
    shutil.copytree(TEMPLATE, projet)

    (projet / "_amorcage" / "description_initiale.md").write_text(description, encoding="utf-8")
    if fichiers:
        for f in fichiers:
            if f.filename:
                contenu = await f.read()
                (projet / "0_Entrants" / Path(f.filename).name).write_bytes(contenu)

    maj_parcours(projet, etape="pre_analyse", tour=0)

    liste_fichiers = "\n".join(
        f"- 0_Entrants/{f.name}" for f in sorted((projet / "0_Entrants").iterdir())
    ) or "(aucun fichier déposé)"
    variables = {
        "date_du_jour": date.today().isoformat(),
        "description_utilisateur": description,
        "liste_fichiers_0_Entrants": liste_fichiers,
    }
    run = lancer_prompt(projet, "01_pre_analyse.md", variables, max_turns=30, max_price=1.0)
    if run["code"] != 0:
        maj_parcours(projet, etape="description")
        raise HTTPException(502, f"la pré-analyse a échoué (code {run['code']}, "
                                 f"outcome {run['export'].get('outcome')}, "
                                 f"erreur {run['export'].get('error')})")

    pre = lire_json(projet / "_amorcage" / "pre_analyse.json", {})
    if pre.get("pret_pour_creation"):
        maj_parcours(projet, etape="actif")
    else:
        maj_parcours(projet, etape="questions")

    save_session_id(projet, run["export"].get("session_id", ""))
    return {
        "id": slug,
        "etape": etat_parcours(projet)["etape"],
        "pre_analyse": pre,
        "run": {"code": run["code"], "duree_s": run["duree_s"],
                "cost_usd": run["export"].get("cost_usd")},
    }


@app.get("/api/projets/{id_projet}")
def info_projet(id_projet: str):
    projet = projet_path(id_projet)
    etat = lire_json(projet / "etat" / "projet.json", {})
    parcours = etat_parcours(projet)
    pre = lire_json(projet / "_amorcage" / "pre_analyse.json", {})
    return {"id": id_projet, "nom": etat.get("nom") or id_projet,
            "etape": parcours.get("etape"), "tour": parcours.get("tour", 0),
            "pre_analyse": pre}


@app.post("/api/projets/{id_projet}/reponses")
def envoyer_reponses(id_projet: str, body: ReponsesIn):
    projet = projet_path(id_projet)
    parcours = etat_parcours(projet)
    if parcours.get("etape") != "questions":
        raise HTTPException(409, f"le projet n'est pas à l'étape questions (étape : {parcours.get('etape')})")

    tour = int(parcours.get("tour", 0)) + 1
    lignes = [f"## Tour {tour}", ""]
    for qid, val in body.reponses.items():
        lignes.append(f"- {qid} : {val}")
    reponses_md = projet / "_amorcage" / "reponses.md"
    with open(reponses_md, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lignes) + "\n\n")

    variables = {
        "date_du_jour": date.today().isoformat(),
        "numero_tour": str(tour),
        "reponses_du_tour": "\n".join(lignes),
    }
    run = lancer_prompt(projet, "02_integration_reponses.md", variables, max_turns=30, max_price=1.0)
    save_session_id(projet, run["export"].get("session_id", "") or get_session_id(projet) or "")

    pre = lire_json(projet / "_amorcage" / "pre_analyse.json", {})
    if pre.get("pret_pour_creation") or tour >= 2:
        # lancer P3 : création de l'espace
        maj_parcours(projet, etape="creation")
        variables3 = {"date_du_jour": date.today().isoformat()}
        run3 = lancer_prompt(projet, "03_creation_espace.md", variables3, max_turns=60, max_price=2.0)
        save_session_id(projet, run3["export"].get("session_id", "") or get_session_id(projet) or "")
        if run3["code"] != 0:
            maj_parcours(projet, etape="questions", tour=tour)
            raise HTTPException(502, f"la création de l'espace a échoué (code {run3['code']}, "
                                     f"outcome {run3['export'].get('outcome')}, "
                                     f"erreur {run3['export'].get('error')}) — réessayez")
        maj_parcours(projet, etape="actif")
        return {"etape": "actif", "tour": tour,
                "run": {"code": run3["code"], "duree_s": run3["duree_s"],
                        "cost_usd": run3["export"].get("cost_usd")}}

    maj_parcours(projet, etape="questions", tour=tour)
    return {"etape": "questions", "tour": tour, "questions": pre.get("questions", []),
            "run": {"code": run["code"], "duree_s": run["duree_s"],
                    "cost_usd": run["export"].get("cost_usd")}}


def _routine_direct(projet: Path, body: ChatIn, quelle: str) -> None:
    """Exécute une routine standard en appel direct à l'API Mistral (plan 18, étape 2).

    Progression et résultat écrits dans chat.jsonl (le front les affiche via son poll 3 s).
    """
    from routines import note_docx, support_copil, traite_entrants
    log = lambda t: append_chat(projet, {"role": "system", "texte": t})
    try:
        with verrou_projet(projet, 10.0):
            if quelle == "traite_entrants":
                res = traite_entrants.traiter(projet, body.message, log=log)
            elif quelle == "support_copil":
                res = support_copil.support(projet, body.message, log=log)
            else:
                res = note_docx.produire_note(projet, body.message, log=log)
    except RunOccupeError as e:
        append_chat(projet, {"role": "assistant", "texte": f"[Run non lancé : {e}]", "code": 409})
        return
    except Exception as e:
        append_chat(projet, {"role": "assistant", "texte": f"[Routine {quelle} en erreur : {e}]", "code": -1})
        return
    # journal mémoire : le prochain run Vibe en tient compte (continuité avec le chat)
    try:
        j = projet / "memoire" / "journal_actions.md"
        j.parent.mkdir(parents=True, exist_ok=True)
        with open(j, "a", encoding="utf-8") as fh:
            fh.write(f"\n- {date.today().isoformat()} — routine {quelle} ({res.get('duree_s')}s) : "
                     f"{str(res.get('reponse', ''))[:300]}\n")
    except OSError:
        pass
    append_chat(projet, {"role": "assistant", "texte": res.get("reponse", ""),
                         "duree_s": res.get("duree_s"), "code": 0 if res.get("ok") else 2,
                         "profil": "routine-direct", "moteur": "direct"})


def _traiter_chat(projet: Path, body: ChatIn, profil: str, t_reception: float | None = None) -> None:
    """Thread de fond : compaction éventuelle du contexte, run Vibe, puis append_chat + save_session_id."""
    p = PROFILS_CHAT[profil]
    sid = None if body.nouvelle_session else get_session_id(projet)
    forcer_nouvelle = body.nouvelle_session
    contexte_repris = None
    compacter = body.compacter or (bool(sid) and contexte_actuel(projet)["compaction_necessaire"])
    if compacter and sid:
        try:
            comp = compacter_session(projet, sid)
            append_chat(projet, {"role": "system",
                                "texte": f"Contexte compacté le {date.today().isoformat()} — résumé sauvegardé dans `{comp['fichier']}` ({comp['duree_s']}s)."})
            if comp["code"] == 0:
                contexte_repris = comp["resume"]
                forcer_nouvelle = True
                sid = None
        except Exception as e:  # la compaction ne doit jamais bloquer le chat
            append_chat(projet, {"role": "system",
                                "texte": f"Compaction du contexte échouée ({e}) — la session courante est conservée."})
    # Routeur d'intention : routines standard en direct (plan 18) si CDP_MOTEUR=direct
    if MOTEUR == "direct":
        routine = detecter_routine(body.message)
        if routine:
            _routine_direct(projet, body, routine)
            return
    try:
        run = run_vibe(projet, body.message, session_id=sid, max_turns=p["max_turns"],
                       max_price=p["max_price"], thinking=body.thinking or p.get("thinking"),
                       timeout_verrou=10.0,
                       timeout_process=p["timeout_s"], profil=profil,
                       forcer_nouvelle_session=forcer_nouvelle, contexte_repris=contexte_repris,
                       t_reception=t_reception)
    except RunOccupeError as e:
        append_chat(projet, {"role": "assistant", "texte": f"[Run non lancé : {e}]", "code": 409})
        return
    except Exception as e:
        append_chat(projet, {"role": "assistant", "texte": f"[Erreur interne du run : {e}]", "code": -1})
        return

    reponse = extraire_reponse(run)
    if run["code"] != 0:
        reponse = (f"[Run échoué : code {run['code']}, outcome {run['export'].get('outcome')}, "
                   f"erreur {run['export'].get('error')}]\n\n" + reponse)
    new_sid = run["export"].get("session_id")
    if new_sid:
        save_session_id(projet, new_sid)
    append_chat(projet, {"role": "assistant", "texte": reponse,
                         "cost_usd": run["export"].get("cost_usd"),
                         "duree_s": run["duree_s"], "run_dir": run["run_dir"],
                         "code": run["code"], "profil": profil,
                         "tentatives": run.get("tentatives")})


@app.post("/api/projets/{id_projet}/chat")
def chat(id_projet: str, body: ChatIn):
    """Lance le run en arrière-plan (thread) et répond 202 immédiatement.

    Le front poll ensuite GET /chat toutes les 3 s jusqu'à l'arrivée du nouveau message.
    409 si un run est déjà en cours (verrou) — le front attend et renvoie le message.
    """
    t_reception = time.time()
    projet = projet_path(id_projet)
    parcours = etat_parcours(projet)
    if parcours.get("etape") != "actif":
        raise HTTPException(409, f"le projet n'est pas encore actif (étape : {parcours.get('etape')})")
    if not body.message.strip():
        raise HTTPException(400, "message vide")
    if body.thinking is not None and body.thinking not in THINKING_NIVEAUX:
        raise HTTPException(400, f"thinking invalide : {body.thinking!r} (attendu : {'|'.join(THINKING_NIVEAUX)})")
    verrou = verrou_info(projet)
    if verrou and verrou["age_s"] < LOCK_PEREMPTION_S:
        raise HTTPException(409, f"Un run est déjà en cours sur ce projet (depuis {verrou['age_s']}s, pid {verrou['pid']}).")

    profil = profil_message(body.message)
    p = PROFILS_CHAT[profil]
    contexte = contexte_actuel(projet)
    append_chat(projet, {"role": "user", "texte": body.message})
    threading.Thread(target=_traiter_chat, args=(projet, body, profil, t_reception), daemon=True).start()
    return JSONResponse(status_code=202, content={
        "en_cours": True,
        "profil": profil,
        "timeout_s": p["timeout_s"],
        "alerte_contexte": contexte["alerte"],
        "compaction_prevue": bool(body.compacter or (not body.nouvelle_session and contexte["compaction_necessaire"])),
    })


@app.get("/api/projets/{id_projet}/chat")
def historique_chat(id_projet: str):
    projet = projet_path(id_projet)
    return {"messages": lire_chat(projet), "run_en_cours": verrou_info(projet),
            "contexte": contexte_actuel(projet)}


@app.get("/api/projets/{id_projet}/runs")
def runs_projet(id_projet: str):
    """Historique des runs Vibe du projet (audit perf), lu dans _runs/*/run.log + export.json."""
    projet = projet_path(id_projet)
    return {"runs": lire_runs(projet)}


@app.get("/api/projets/{id_projet}/etat")
def etat_projet(id_projet: str):
    projet = projet_path(id_projet)
    out = {}
    for f in ["projet", "registre", "faits", "planning", "reunions", "sujets"]:
        out[f] = lire_json(projet / "etat" / f"{f}.json", {})
    return out


DOSSIERS_AUDIENCE = ["0_Entrants", "1_Perso", "2_Projet", "3_Direction", "4_Public"]


# ---------- Aperçus Office de la page Documents (prompt 19) ----------

OFFICECLI = os.environ.get("OFFICECLI") or str(APP / "bin" / "officecli.exe")
FORMATS_APERCU = {"pptx", "docx", "xlsx"}
FORMATS_IMAGES = {"pptx", "docx"}  # rendu natif page par page
# Bloque tout chargement réseau externe dans le HTML d'officecli (three.js, KaTeX, Google Fonts...)
CSP_APERCU = ("default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; "
              "font-src data:; script-src 'unsafe-inline'")
_APERCU_LOCKS: dict[str, threading.Lock] = {}
_APERCU_LOCKS_GUARD = threading.Lock()


def _lock_apercu(cle: str) -> threading.Lock:
    """Un seul rendu à la fois par fichier (verrou en mémoire)."""
    with _APERCU_LOCKS_GUARD:
        return _APERCU_LOCKS.setdefault(cle, threading.Lock())


def _chemin_projet(projet: Path, path: str) -> Path:
    """Protection anti-traversal commune à /document, /fichier et /apercu*."""
    cible = (projet / path).resolve()
    if not str(cible).startswith(str(projet)) or not cible.is_file():
        raise HTTPException(404, "fichier introuvable dans le projet")
    return cible


def _dossier_cache_apercus(projet: Path) -> Path:
    cache = projet / "_runs" / "apercus"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def _cle_cache(path: str, cible: Path, prefix: str = "") -> str:
    """Clé de cache basée sur le chemin + la date de modification + la taille."""
    st = cible.stat()
    return prefix + hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:16]


def _run_officecli(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    if not Path(OFFICECLI).exists():
        raise HTTPException(501, "officecli introuvable (bin/officecli.exe) : téléchargement seul disponible")
    return subprocess.run([OFFICECLI, *args], capture_output=True, text=True, timeout=timeout)


def _rendre_html(projet: Path, cible: Path, path: str) -> str:
    """HTML officecli mis en cache dans _runs/apercus/ (un fichier non modifié n'est pas rendu deux fois)."""
    cache = _dossier_cache_apercus(projet)
    cle = _cle_cache(path, cible)
    f_html = cache / f"{cle}.html"
    if f_html.exists():
        return f_html.read_text(encoding="utf-8")
    with _lock_apercu("html:" + cle):
        if f_html.exists():
            return f_html.read_text(encoding="utf-8")
        tmp = cache / f"{cle}.tmp.html"
        r = _run_officecli(["view", str(cible), "html", "-o", str(tmp)], timeout=30)
        if r.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            raise HTTPException(502, f"officecli view html a échoué : {(r.stderr or r.stdout)[-300:]}")
        tmp.replace(f_html)
        return f_html.read_text(encoding="utf-8")


def _rendre_images(projet: Path, cible: Path, path: str) -> list[str]:
    """Une PNG par page/diapo (screenshot --render native --page N), cachées dans _runs/apercus/.
    Renvoie les noms de fichiers. Lève 501 si le rendu natif est indisponible (Office absent)."""
    cache = _dossier_cache_apercus(projet)
    cle = _cle_cache(path, cible, prefix="img-")
    existants = sorted(cache.glob(f"{cle}-p*.png"))
    if existants:
        return [p.name for p in existants]
    with _lock_apercu("img:" + cle):
        existants = sorted(cache.glob(f"{cle}-p*.png"))
        if existants:
            return [p.name for p in existants]
        # page 1 : sa sortie contient « [pages] total=N »
        out1 = cache / f"{cle}-p001.png"
        r = _run_officecli(["view", str(cible), "screenshot", "--render", "native",
                            "--page", "1", "-o", str(out1)], timeout=120)
        if r.returncode != 0 or not out1.exists():
            out1.unlink(missing_ok=True)
            raise HTTPException(501, "rendu natif indisponible (Office/PowerPoint/Word absent ?) : "
                                     + (r.stderr or r.stdout)[-200:])
        m = re.search(r"\[pages\] total=(\d+)", (r.stdout or "") + (r.stderr or ""))
        total = int(m.group(1)) if m else 1
        noms = [out1.name]
        for page in range(2, total + 1):
            out = cache / f"{cle}-p{page:03d}.png"
            try:
                r = _run_officecli(["view", str(cible), "screenshot", "--render", "native",
                                    "--page", str(page), "-o", str(out)], timeout=120)
            except subprocess.TimeoutExpired:
                break
            if r.returncode != 0 or not out.exists():
                out.unlink(missing_ok=True)
                break
            noms.append(out.name)
        return noms


@app.get("/api/projets/{id_projet}/document")
def lire_document(id_projet: str, path: str):
    """Renvoie le contenu texte d'un fichier du projet (pour le lecteur de documents).
    Le chemin doit rester dans le dossier du projet."""

    projet = projet_path(id_projet)
    cible = _chemin_projet(projet, path)
    try:
        return {"chemin": path, "contenu": cible.read_text(encoding="utf-8")}
    except UnicodeDecodeError:
        raise HTTPException(415, "fichier binaire, non lisible en texte")


@app.get("/api/projets/{id_projet}/fichier")
def telecharger_fichier(id_projet: str, path: str):
    """Téléchargement brut d'un fichier du projet (docx/xlsx/pptx/pdf...), même protection anti-traversal que /document."""

    projet = projet_path(id_projet)
    cible = _chemin_projet(projet, path)
    return FileResponse(cible, filename=cible.name)


@app.get("/api/projets/{id_projet}/documents")
def documents_projet(id_projet: str):
    """Liste les fichiers du projet, groupés par dossier d'audience (sous-dossiers inclus).

    Chaque fichier : chemin + taille (contrat existant) enrichis de nom, sous_dossier, ext,
    modifie (ISO) et technique (*.bak, *_content.json, ~$* masqués par défaut côté front)."""

    projet = projet_path(id_projet)
    out = {}
    for dossier in DOSSIERS_AUDIENCE:
        d = projet / dossier
        fichiers = []
        if d.is_dir():
            for f in sorted(d.rglob("*")):
                if f.is_file():
                    st = f.stat()
                    nom = f.name
                    fichiers.append({
                        "chemin": f.relative_to(projet).as_posix(),
                        "taille": st.st_size,
                        "nom": nom,
                        "sous_dossier": "" if f.parent == d else f.parent.relative_to(d).as_posix(),
                        "ext": f.suffix.lstrip(".").lower(),
                        "modifie": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                        "technique": nom.endswith(".bak") or nom.endswith("_content.json") or nom.startswith("~$"),
                    })
        out[dossier] = fichiers
    return out


@app.get("/api/projets/{id_projet}/apercu")
def apercu(id_projet: str, path: str, mode: str = "html"):
    """Prévisualisation Office d'un fichier du projet (page Documents, prompt 19).

    - mode=html   : HTML officecli (pptx/docx/xlsx), servi avec une CSP qui bloque tout réseau
      externe, mis en cache dans _runs/apercus/ (clé = chemin + mtime + taille). 415 hors Office.
    - mode=images : une PNG par page/diapo (pptx/docx, rendu natif Office), JSON
      {pages, images: [url...]}. 501 si Office est absent ou le rendu échoue. Délai 120 s.
    """
    projet = projet_path(id_projet)
    cible = _chemin_projet(projet, path)
    ext = cible.suffix.lstrip(".").lower()
    if ext not in FORMATS_APERCU:
        raise HTTPException(415, f"aperçu non supporté pour .{ext} (pptx, docx, xlsx uniquement)")
    if not Path(OFFICECLI).exists():
        raise HTTPException(501, "officecli introuvable (bin/officecli.exe) : téléchargement seul disponible")
    if mode == "html":
        html = _rendre_html(projet, cible, path)
        return Response(content=html, media_type="text/html",
                        headers={"Content-Security-Policy": CSP_APERCU})
    if mode == "images":
        if ext not in FORMATS_IMAGES:
            raise HTTPException(415, "mode images réservé à pptx et docx")
        noms = _rendre_images(projet, cible, path)
        return {"pages": len(noms),
                "images": [f"/api/projets/{id_projet}/apercu_image?nom={n}" for n in noms]}
    raise HTTPException(400, f"mode inconnu : {mode!r} (html ou images)")


@app.get("/api/projets/{id_projet}/apercu_image")
def apercu_image(id_projet: str, nom: str):
    """Sert une PNG du cache d'aperçus (_runs/apercus/) ; nom validé + anti-traversal."""
    projet = projet_path(id_projet)
    if not re.fullmatch(r"(?:img-)?[0-9a-f]{16}-p\d{3}\.png", nom):
        raise HTTPException(404, "image d'aperçu introuvable")
    cache = (projet / "_runs" / "apercus").resolve()
    cible = (cache / nom).resolve()
    if not str(cible).startswith(str(cache)) or not cible.is_file():
        raise HTTPException(404, "image d'aperçu introuvable")
    return FileResponse(cible, media_type="image/png")
