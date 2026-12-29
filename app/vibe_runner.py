#!/usr/bin/env python3
"""Seul module qui appelle Vibe CLI. Un verrou par projet garantit qu'un seul run tourne à la fois.

Usage :
    from vibe_runner import run_vibe
    resultat = run_vibe(projet=Path("projets/mon-projet"), prompt_text="...", session_id=None)

Journalisation (audit perf, plan 15_Plan_perf_chat.md) : chaque run écrit
`_runs/<id>/run.log` en JSON-lines — une ligne par tentative, plus une ligne de synthèse
(tokens, coût, steps, thinking demandé/appliqué, profil, timeout).
"""

import contextlib
import datetime
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
VIBE_HOME = APP / "vibe_home"

# Niveaux acceptés par `vibe --thinking` (session neuve uniquement ; ignoré avec --resume).
THINKING_NIVEAUX = ("off", "low", "medium", "high", "xhigh", "max")
THINKING_DEFAUT = os.environ.get("CDP_THINKING", "medium")
if THINKING_DEFAUT not in THINKING_NIVEAUX:
    THINKING_DEFAUT = "medium"

# Profils de requête : timeout process associé (le front ajoute 60 s pour son hard max).
PROFILS = {
    "simple": {"timeout_s": 300.0},
    "long": {"timeout_s": 900.0},
}

LOCK_PEREMPTION_S = 1200.0      # péremption du verrou (> timeout long de 900 s)
CODE_RETRY = 2                  # code retour Vibe = erreur d'infrastructure (ex. proxy coupé)
TENTATIVES_MAX = 2              # 1 tentative + 1 retry sur code 2 (audit 18 : un échec déterministe
                                #   type "stopped producing output" ne vaut pas la peine d'être rejoué)
BACKOFF_RETRY_S = (5.0, 15.0)   # backoff entre les tentatives
STOP_SANS_RETRY = "stopped producing output"  # stderr Vibe : échec déterministe, ne pas relancer

PROMPT_COMPACTION = """Tu es l'assistant chef de projet. Résume cette session de travail en un texte
compact de MAXIMUM 200 lignes, en français, destiné à amorcer une nouvelle session.

Garde impérativement :
- les décisions prises et leur contexte (avec leurs ids D-xxx) ;
- les éléments d'état modifiés et leurs ids (Q-xxx, A-xxx, R-xx, DEP-xx, J-xx, F-xxx, REU-xx, S-xx) ;
- les tâches en cours, les questions en suspens et à qui elles sont adressées ;
- les prochaines étapes prévues et leurs échéances ;
- les fichiers produits récemment (chemins) et les conventions adoptées (charte, modèles de livrables).

Ne garde ni débats, ni redites, ni explorations abandonnées. Ne perds aucun identifiant.
Termine par une ligne : "Prochaine étape : ..."
"""


class RunOccupeError(Exception):
    """Levée quand un autre run est déjà en cours sur ce projet."""

    pass


def _lock_path(projet: Path) -> Path:
    return projet / "_runs" / ".lock"


def _pid_vivant(pid: str | int | None) -> bool:
    """True si le processus pid existe encore. Sur Windows via OpenProcess.
    En cas de doute (pid absent, erreur) -> True (la péremption d'âge s'applique alors)."""
    if pid is None:
        return True
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return True
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, p)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        return False
    except Exception:
        return True


def _lock_est_perime(lock: Path, pid: str | None, debut: float | None) -> bool:
    """Un verrou est périmé si son âge dépasse LOCK_PEREMPTION_S ou si son PID est mort
    (serveur arrêté en cours de run : le fichier .lock traîne sinon jusqu'à 20 min)."""
    if debut is None:
        try:
            debut = lock.stat().st_mtime
        except OSError:
            return True
    if time.time() - debut > LOCK_PEREMPTION_S:
        return True
    if pid and not _pid_vivant(pid):
        return True
    return False


def _lire_lock(lock: Path) -> tuple[str | None, float | None]:
    """(pid, debut) lus dans le fichier .lock."""
    try:
        contenu = lock.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    pid = None
    debut = None
    for token in contenu.split():
        if token.startswith("pid="):
            pid = token[4:]
        elif token.startswith("debut="):
            try:
                debut = float(token[6:])
            except ValueError:
                debut = None
    if debut is None:
        try:
            debut = lock.stat().st_mtime
        except OSError:
            debut = None
    return pid, debut


def verrou_info(projet: Path) -> dict | None:
    """État du verrou du projet : None si libre (ou verrou périmé, supprimé au passage),
    sinon {pid, debut, age_s}."""
    lock = _lock_path(Path(projet))
    pid, debut = _lire_lock(lock)
    if debut is None and not lock.exists():
        return None
    if lock.exists() and _lock_est_perime(lock, pid, debut):
        try:
            lock.unlink()
        except OSError:
            pass
        return None
    if debut is None:
        return None
    return {"pid": pid, "debut": debut, "age_s": round(time.time() - debut, 1)}


def _acquerir_lock(projet: Path, timeout_secondes: float = 120.0) -> Path | None:
    """Acquiert le verrou du projet (fichier .lock avec PID et timestamp). Retourne le chemin du lock ou None si occupé."""
    lock = _lock_path(projet)
    lock.parent.mkdir(parents=True, exist_ok=True)
    debut = time.time()
    while time.time() - debut < timeout_secondes:
        try:
            # O_CREAT | O_EXCL : échoue si le fichier existe déjà
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"pid={os.getpid()} debut={time.time()}\n".encode())
            os.close(fd)
            return lock
        except FileExistsError:
            # vérifie si le lock est périmé (âge > LOCK_PEREMPTION_S ou PID mort = crash/arrêt serveur)
            pid, debut = _lire_lock(lock)
            if lock.exists() and _lock_est_perime(lock, pid, debut):
                try:
                    lock.unlink()
                    continue
                except FileNotFoundError:
                    continue
            time.sleep(0.5)
    return None


def _liberer_lock(lock: Path | None) -> None:
    if lock and lock.exists():
        try:
            lock.unlink()
        except OSError:
            pass


@contextlib.contextmanager
def verrou_projet(projet: Path, timeout_secondes: float = 10.0):
    """Contexte : acquiert le verrou du projet (pour les routines directes, hors run_vibe)."""
    lock = _acquerir_lock(Path(projet), timeout_secondes)
    if lock is None:
        raise RunOccupeError(f"Un autre run est déjà en cours sur {Path(projet).name} (verrou présent depuis plus de {timeout_secondes}s)")
    try:
        yield
    finally:
        _liberer_lock(lock)


def _log_run(run_dir: Path, entree: dict) -> None:
    """Ajoute une ligne JSON dans run.log (une par tentative + une synthèse finale)."""
    with open(run_dir / "run.log", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entree, ensure_ascii=False) + "\n")


def _extraire_texte(reponse: str) -> str:
    """Extrait le texte du dernier message assistant d'un stdout `--output json`."""
    out = (reponse or "").strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return out
    if isinstance(data, list):
        dernier = None
        for entry in data:
            if isinstance(entry, dict) and entry.get("type") == "message" and entry.get("role") == "assistant":
                dernier = entry
        if dernier:
            textes = [c.get("text", "") for c in dernier.get("content", [])
                      if isinstance(c, dict) and c.get("type") == "text" and c.get("text")]
            if textes:
                return "\n".join(textes)
    return out


def dernier_export(projet: Path) -> tuple[str, dict]:
    """Dernier export.json de _runs (par mtime) : (nom_run, export). ("", {}) si aucun."""
    runs = Path(projet) / "_runs"
    best_nom = ""
    best_export: dict = {}
    best_mtime = -1.0
    if runs.is_dir():
        for d in runs.iterdir():
            ep = d / "export.json"
            if d.is_dir() and ep.exists():
                m = ep.stat().st_mtime
                if m > best_mtime:
                    try:
                        best_export = json.loads(ep.read_text(encoding="utf-8"))
                        best_nom = d.name
                        best_mtime = m
                    except json.JSONDecodeError:
                        pass
    return best_nom, best_export


def lire_runs(projet: Path, limite: int = 100) -> list[dict]:
    """Liste les runs (plus récent d'abord) à partir des run.log + export.json de _runs."""
    runs = Path(projet) / "_runs"
    out: list[dict] = []
    if not runs.is_dir():
        return out
    for d in runs.iterdir():
        if not d.is_dir():
            continue
        synthese: dict = {}
        log = d / "run.log"
        if log.exists():
            for line in log.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        synthese = json.loads(line)  # la dernière ligne est la synthèse
                    except json.JSONDecodeError:
                        pass
        export: dict = {}
        ep = d / "export.json"
        if ep.exists():
            try:
                export = json.loads(ep.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        usage = export.get("usage") or {}
        # repli pour les anciens runs (avant run.log) : durée/code depuis export.json + chat.jsonl
        duree = synthese.get("duree_s")
        if duree is None and export.get("started_at") and export.get("ended_at"):
            try:
                from datetime import datetime as _dt
                duree = round((_dt.fromisoformat(export["ended_at"]) - _dt.fromisoformat(export["started_at"])).total_seconds(), 1)
            except (ValueError, TypeError):
                pass
        code = synthese.get("code")
        if code is None:
            code = export.get("exit_code")
        if code is None:
            cj = runs / "chat.jsonl"
            if cj.exists():
                for line in cj.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        try:
                            e = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if e.get("run_dir", "").replace("\\", "/").split("/")[-1] == d.name:
                            code = e.get("code")
                            if duree is None:
                                duree = e.get("duree_s")
        out.append({
            "run": d.name,
            "t0": synthese.get("t0") or export.get("started_at"),
            "duree_s": duree,
            "code": code,
            "steps": export.get("steps", synthese.get("steps")),
            "cost_usd": export.get("cost_usd", synthese.get("cost_usd")),
            "input_k": round((usage.get("input_tokens") or 0) / 1000),
            "cached_k": round((usage.get("cached_input_tokens") or 0) / 1000),
            "output_tokens": usage.get("output_tokens"),
            "profil": synthese.get("profil"),
            "tentatives": synthese.get("tentatives"),
            "prompt": synthese.get("prompt", ""),
        })
    out.sort(key=lambda r: r.get("t0") or "", reverse=True)
    return out[:limite]


def run_vibe(
    projet: Path,
    prompt_text: str,
    session_id: str | None = None,
    max_turns: int = 40,
    max_price: float = 1.0,
    thinking: str | None = None,
    timeout_verrou: float = 120.0,
    timeout_process: float | None = None,
    profil: str = "long",
    forcer_nouvelle_session: bool = False,
    contexte_repris: str | None = None,
    t_reception: float | None = None,
) -> dict:
    """Lance un run Vibe headless sur le projet, avec verrou anti-concurrence.

    - timeout_process : tue le process au-delà, code 99 (défaut = profil : 300 s simple / 900 s long).
    - code 2 (erreur d'infrastructure, ex. proxy coupé) : jusqu'à TENTATIVES_MAX tentatives,
      backoff 5 s puis 15 s ; chaque tentative est loguée dans run.log.
    - forcer_nouvelle_session : ignore session_id (pas de --resume) ; --thinking s'applique alors.
    - contexte_repris : préfixe ajouté au prompt-file (résumé d'une session compactée).

    Retourne {code, reponse, stderr, export, run_dir, duree_s, profil, timeout_s, tentatives}.
    Lève RunOccupeError si le verrou n'a pas pu être acquis.
    """
    projet = Path(projet).resolve()
    if thinking not in THINKING_NIVEAUX:
        thinking = THINKING_DEFAUT
    if timeout_process is None:
        timeout_process = PROFILS.get(profil, PROFILS["long"])["timeout_s"]
    resume = bool(session_id) and not forcer_nouvelle_session
    thinking_applique = thinking if not resume else "conserve (session reprise)"

    t_verrou0 = time.time()
    lock = _acquerir_lock(projet, timeout_verrou)
    attente_verrou_s = time.time() - t_verrou0
    if lock is None:
        raise RunOccupeError(f"Un autre run est déjà en cours sur {projet.name} (verrou présent depuis plus de {timeout_verrou}s)")
    try:
        run_dir = projet / "_runs" / uuid.uuid4().hex[:8]
        run_dir.mkdir(parents=True, exist_ok=True)

        if contexte_repris:
            prompt_text = ("Contexte repris (résumé de la discussion précédente) :\n\n"
                           + contexte_repris + "\n\n---\n\n" + prompt_text)
        prompt_file = run_dir / "prompt.md"
        prompt_file.write_text(prompt_text, encoding="utf-8")

        cmd = [
            "vibe", "--prompt-file", str(prompt_file),
            "--agent", "chef-de-projet", "--workdir", str(projet), "--trust",
            "--output", "json", "--output-dir", str(run_dir),
            "--max-turns", str(max_turns), "--max-price", str(max_price),
        ]
        if resume:
            cmd += ["--resume", session_id]  # --thinking est interdit sur une session reprise
        else:
            cmd += ["--thinking", thinking]

        env = {**os.environ, "VIBE_HOME": str(VIBE_HOME), "PYTHONUTF8": "1"}
        t0 = time.time()
        code = 0
        stdout = ""
        stderr = ""
        tentatives = 0
        for tentative in range(1, TENTATIVES_MAX + 1):
            tentatives = tentative
            t_t0 = time.time()
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                      env=env, timeout=timeout_process)
                code = proc.returncode
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
            except subprocess.TimeoutExpired as e:
                code = 99
                brut_out = e.stdout if isinstance(e.stdout, str) else ((e.stdout or b"").decode("utf-8", "replace") if e.stdout else "")
                brut_err = e.stderr if isinstance(e.stderr, str) else ((e.stderr or b"").decode("utf-8", "replace") if e.stderr else "")
                stdout = brut_out
                stderr = f"[timeout process après {timeout_process:.0f}s (profil {profil})] {brut_err}".strip()
                _log_run(run_dir, {
                    "tentative": tentative,
                    "t0": datetime.datetime.fromtimestamp(t_t0).isoformat(timespec="seconds"),
                    "duree_s": round(time.time() - t_t0, 1),
                    "code": code,
                })
                break  # pas de retry sur un timeout process
            _log_run(run_dir, {
                "tentative": tentative,
                "t0": datetime.datetime.fromtimestamp(t_t0).isoformat(timespec="seconds"),
                "duree_s": round(time.time() - t_t0, 1),
                "code": code,
                "stderr": stderr.strip()[:300],
            })
            if (code == CODE_RETRY and tentative < TENTATIVES_MAX
                    and STOP_SANS_RETRY not in stderr):
                time.sleep(BACKOFF_RETRY_S[min(tentative - 1, len(BACKOFF_RETRY_S) - 1)])
                continue
            break
        duree = time.time() - t0

        export_path = run_dir / "export.json"
        export: dict = {}
        if export_path.exists():
            try:
                export = json.loads(export_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        usage = export.get("usage") or {}

        _log_run(run_dir, {
            "run": run_dir.name,
            "t0": datetime.datetime.fromtimestamp(t0).isoformat(timespec="seconds"),
            # Audit latence (audit_latence/) : horodatage précis et surcoût côté application.
            "t0_epoch": round(t0, 3),
            "t_reception_epoch": round(t_reception, 3) if t_reception else None,
            "delai_avant_process_s": round(t0 - t_reception, 2) if t_reception else None,
            "attente_verrou_s": round(attente_verrou_s, 2),
            "duree_s": round(duree, 1),
            "code": code,
            "steps": export.get("steps"),
            "input_tokens": usage.get("input_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "input_tokens_par_step": round((usage.get("input_tokens") or 0) / max(export.get("steps") or 1, 1)),
            "cost_usd": export.get("cost_usd"),
            "thinking_demande": thinking,
            "thinking_applique": thinking_applique,
            "resume": resume,
            "session_id": session_id if resume else None,
            "max_turns": max_turns,
            "max_price": max_price,
            "profil": profil,
            "timeout_process_s": timeout_process,
            "tentatives": tentatives,
            "prompt": prompt_text[:200],
        })

        return {
            "code": code,
            "reponse": stdout,
            "stderr": stderr,
            "export": export,
            "run_dir": str(run_dir.relative_to(projet)),
            "duree_s": round(duree, 1),
            "profil": profil,
            "timeout_s": timeout_process,
            "tentatives": tentatives,
        }
    finally:
        _liberer_lock(lock)


def compacter_session(projet: Path, session_id: str, max_price: float = 0.3) -> dict:
    """Résume la session courante par un appel LLM (run --resume), sauvegarde le résumé dans
    `_runs/compactions/<timestamp>.md` et le retourne pour amorcer une session neuve.

    Retourne {"resume": str, "fichier": str (relatif au projet), "run_dir", "code", "duree_s"}.
    """
    projet = Path(projet).resolve()
    run = run_vibe(projet, PROMPT_COMPACTION, session_id=session_id, max_turns=5,
                   max_price=max_price, timeout_process=PROFILS["simple"]["timeout_s"],
                   profil="simple")
    resume = _extraire_texte(run["reponse"])
    if run["code"] != 0:
        resume = f"[compaction échouée : code {run['code']}]\n{resume}".strip()
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dossier = projet / "_runs" / "compactions"
    dossier.mkdir(parents=True, exist_ok=True)
    fichier = dossier / f"{ts}.md"
    fichier.write_text(resume, encoding="utf-8")
    return {
        "resume": resume,
        "fichier": str(fichier.relative_to(projet)),
        "run_dir": run["run_dir"],
        "code": run["code"],
        "duree_s": run["duree_s"],
    }
