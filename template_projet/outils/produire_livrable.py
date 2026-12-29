#!/usr/bin/env python3
"""Produit un livrable Office (.docx / .xlsx / .pptx) à partir d'un contenu Markdown ou CSV,
via le binaire officecli (approche hybride : le LLM fournit le contenu, ce script fait le rendu OOXML).

Usage (depuis la racine du projet, ex. projets/migration-messagerie-s-ge) :
    python outils/produire_livrable.py <source.md|csv|json> <sortie.docx|xlsx|pptx> [audience] [--template modeles/<modele>]

Avec --template, le modèle (déposé dans `modeles/`) est copié comme base au lieu d'un document
vierge : le contenu ajouté hérite de ses styles (espacements, polices, marges, slide de garde...).

Conversion :
  - source .md  + .docx -> add --type markdown --prop src=<md> (hérite des styles du template ;
    template par défaut = modeles/template_word.docx s'il existe, charte Groupe)
  - source .csv + .xlsx -> import /Sheet1 <csv> (ou /Suivi si le template a cette feuille)
  - source .md  + .xlsx -> 1re table GFM du md extraite en CSV temporaire, puis import
  - source .md  + .pptx -> découpe sur les lignes '---' (1 slide par section ; avec un template,
    les slides du modèle restent en tête)
  - source .json + .pptx -> délégation à generer_deck.py (python-pptx, SANS officecli) : le JSON est
    un content.json conforme à modeles/template_deck.contract.json (types de slides de la charte),
    rendu depuis les layouts du template passé par --template ou modeles/template_deck.pptx

Le livrable est produit directement à l'emplacement demandé (l'éventuel fichier existant est
renommé en .bak ; idiome officecli close -> rm -> create pour éviter les verrous). Puis il est
copié dans le dossier de l'audience : perso -> 1_Perso, projet -> 2_Projet/Livrables,
direction -> 3_Direction, public -> 4_Public. La source (.md/.csv) est conservée (fichier maître).

Binaire officecli : variable d'env OFFICECLI, ou <assistant-cdp>/bin/officecli.exe
(retrouvé en remontant les parents), ou 'officecli' dans le PATH.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

DOSSIERS_AUDIENCE = {
    "perso": "1_Perso",
    "projet": "2_Projet/Livrables",
    "direction": "3_Direction",
    "public": "4_Public",
}


def trouver_officecli() -> str:
    env = os.environ.get("OFFICECLI")
    if env and Path(env).exists():
        return env
    for parent in Path(__file__).resolve().parents:
        candidat = parent / "bin" / "officecli.exe"
        if candidat.exists():
            return str(candidat)
        candidat = parent / "bin" / "officecli"
        if candidat.exists():
            return str(candidat)
    return "officecli"  # fallback PATH


OFFICECLI = trouver_officecli()


def run_officecli(*args, check=True) -> dict:
    proc = subprocess.run([OFFICECLI, *args], capture_output=True, text=True, encoding="utf-8")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = {"success": proc.returncode == 0, "raw": proc.stdout, "stderr": proc.stderr}
    # exit code 2 = succès avec warnings ; on ne garde que success=false comme erreur
    if check and not data.get("success"):
        raise RuntimeError(f"officecli {' '.join(args)} -> {data}")
    return data


def md_vers_csv_table(md: str) -> str:
    """Extrait la première table GFM d'un Markdown et la convertit en CSV (séparateur ;)."""
    lignes = md.splitlines()
    table = []
    i = 0
    while i < len(lignes):
        if lignes[i].strip().startswith("|") and i + 1 < len(lignes) and re.match(r"^\s*\|[\s:|-]+\|\s*$", lignes[i + 1]):
            table.append(lignes[i])
            i += 2
            while i < len(lignes) and lignes[i].strip().startswith("|"):
                table.append(lignes[i])
                i += 1
            break
        i += 1
    if not table:
        raise ValueError("Aucune table GFM trouvée dans le Markdown source")
    def cellules(l):
        return [c.strip() for c in l.strip().strip("|").split("|")]
    rows = [cellules(l) for l in table]
    return "\n".join(";".join(r) for r in rows) + "\n"


def md_vers_slides(md: str) -> list:
    """Découpe un Markdown en slides sur les lignes '---' seules. 1er titre = titre, reste = corps."""
    sections = re.split(r"^---\s*$", md, flags=re.MULTILINE)
    slides = []
    for sec in sections:
        sec = sec.strip()
        if not sec:
            continue
        titre = ""
        reste = []
        for l in sec.splitlines():
            m = re.match(r"^#{1,6}\s+(.*)", l)
            if m and not reste:
                titre = m.group(1).strip()
            else:
                reste.append(l)
        slides.append({"titre": titre or f"Slide {len(slides) + 1}", "corps": "\n".join(reste).strip()})
    return slides or [{"titre": "Slide 1", "corps": md.strip()}]


def produire(source: Path, sortie: Path, audience: str | None, racine: Path, template: Path | None = None) -> dict:
    ext = sortie.suffix.lower()
    src_ext = source.suffix.lower()
    if ext not in (".docx", ".xlsx", ".pptx"):
        raise ValueError(f"extension de sortie non supportée : {ext} (attendu .docx/.xlsx/.pptx)")
    if not source.exists():
        raise FileNotFoundError(str(source))
    if template is not None and not template.exists():
        raise FileNotFoundError(f"template introuvable : {template}")
    # .docx : template de la charte par défaut (modeles/template_word.docx, produit par
    # preparer_template_word.py depuis le .docx corporate) si aucun --template n'est passé
    if template is None and ext == ".docx":
        auto = racine / "modeles" / "template_word.docx"
        if auto.exists():
            template = auto

    sortie.parent.mkdir(parents=True, exist_ok=True)
    # sauvegarde de l'éventuel livrable existant (close -> rm -> create : évite les verrous résident)
    if sortie.exists():
        bak = sortie.with_suffix(sortie.suffix + ".bak")
        dernier_err = None
        for _ in range(10):
            if src_ext != ".json":  # la branche deck .json n'utilise pas officecli
                run_officecli("close", str(sortie), "--json", check=False)
            try:
                shutil.move(str(sortie), str(bak))
                dernier_err = None
                break
            except PermissionError as e:
                dernier_err = e
                time.sleep(0.5)
        if dernier_err is not None:
            raise RuntimeError(f"livrable existant verrouillé par un résident officecli : {dernier_err}")

    with tempfile.TemporaryDirectory() as tmp:
        def base():
            """Document de départ : copie du template si fourni, sinon create à l'emplacement final."""
            if template is not None:
                run_officecli("close", str(template), "--json", check=False)  # libère un éventuel résident
                shutil.copy2(template, sortie)
            else:
                run_officecli("create", str(sortie), "--json")

        if ext == ".docx":
            if src_ext != ".md":
                raise ValueError("un .docx se produit depuis une source .md")
            base()
            run_officecli("add", str(sortie), "/", "--type", "markdown", "--prop", f"src={source.resolve()}", "--json")

        elif ext == ".xlsx":
            csv_path = source if src_ext == ".csv" else None
            if csv_path is None:
                if src_ext != ".md":
                    raise ValueError("un .xlsx se produit depuis une source .csv ou .md (avec table)")
                csv_path = Path(tmp) / "table.csv"
                csv_path.write_text(md_vers_csv_table(source.read_text(encoding="utf-8")), encoding="utf-8")
            base()
            feuille = "/Suivi" if template is not None else "/Sheet1"
            try:
                run_officecli("import", str(sortie), feuille, str(csv_path.resolve()), "--json")
            except RuntimeError:
                if feuille == "/Suivi":  # le template n'a pas de feuille "Suivi"
                    run_officecli("import", str(sortie), "/Sheet1", str(csv_path.resolve()), "--json")
                else:
                    raise

        elif ext == ".pptx":
            if src_ext == ".json":
                # content.json + template de la charte : délégation à generer_deck.py (pas d'officecli)
                tpl = template if template is not None else racine / "modeles" / "template_deck.pptx"
                if not tpl.exists():
                    raise FileNotFoundError(f"template deck introuvable : {tpl} "
                                            "(déposer modeles/template_deck.pptx ou passer --template)")
                tmp_out = Path(tmp) / sortie.name
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve().parent / "generer_deck.py"),
                     str(source.resolve()), str(tmp_out), str(tpl.resolve())],
                    capture_output=True, text=True, encoding="utf-8")
                if proc.returncode != 0:
                    # message complet : liste des erreurs de validation, exploitable par l'agent
                    raise RuntimeError(f"generer_deck.py a échoué : {proc.stderr.strip()[-3000:]}")
                shutil.copy2(tmp_out, sortie)
            else:
                if src_ext != ".md":
                    raise ValueError("un .pptx se produit depuis une source .md (découpage '---') "
                                     "ou .json (content.json + modeles/template_deck.pptx)")
                slides = md_vers_slides(source.read_text(encoding="utf-8"))
                base()
                decalage = 0
                if template is not None:
                    # les slides du modèle (ex. garde) restent en tête : décaler les ajouts
                    q = run_officecli("query", str(sortie), "/slide", "--json", check=False)
                    decalage = (q.get("data") or {}).get("matches", 0)
                for i, s in enumerate(slides, start=1 + decalage):
                    run_officecli("add", str(sortie), "/", "--type", "slide", "--prop", f"title={s['titre']}", "--json")
                    if s["corps"]:
                        run_officecli("add", str(sortie), f"/slide[{i}]", "--type", "shape", "--prop", f"text={s['corps']}", "--json")

        if not (ext == ".pptx" and src_ext == ".json"):
            run_officecli("close", str(sortie), "--json", check=False)  # flush disque + libère le résident
        if not zipfile.is_zipfile(sortie):
            raise RuntimeError(f"le fichier produit n'est pas un OOXML valide (zip) : {sortie}")

    dossier_audience = None
    if audience:
        if audience not in DOSSIERS_AUDIENCE:
            raise ValueError(f"audience inconnue : {audience} (attendu : perso, projet, direction, public)")
        dest_dir = (racine / DOSSIERS_AUDIENCE[audience]).resolve()
        dest = dest_dir / sortie.name
        if dest != sortie.resolve():
            # copie vers le dossier d'audience (le résident libère la source avec un délai : retry)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dernier_err = None
            for _ in range(12):
                try:
                    shutil.copy2(sortie, dest)
                    dernier_err = None
                    break
                except PermissionError as e:
                    dernier_err = e
                    if src_ext != ".json":
                        run_officecli("close", str(sortie), "--json", check=False)
                    time.sleep(0.5)
            if dernier_err is not None:
                raise RuntimeError(f"copie vers {dest} verrouillée après close : {dernier_err}")
        dossier_audience = DOSSIERS_AUDIENCE[audience]

    return {"success": True, "fichier": str(sortie.relative_to(racine)),
            "audience": audience, "dossier_audience": dossier_audience,
            "template": str(template.relative_to(racine)) if template else None,
            "officecli": OFFICECLI}


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    racine = Path.cwd()
    args = sys.argv[1:]
    template = None
    if "--template" in args:
        i = args.index("--template")
        template = (racine / args[i + 1]).resolve()
        if not str(template).startswith(str(racine)):
            raise SystemExit("le template doit rester dans le dossier du projet")
        del args[i:i + 2]
    source = (racine / args[0]).resolve()
    sortie = (racine / args[1]).resolve()
    if not str(sortie).startswith(str(racine)):
        raise SystemExit("la sortie doit rester dans le dossier du projet")
    audience = args[2] if len(args) > 2 else None
    try:
        result = produire(source, sortie, audience, racine, template)
    except Exception as e:
        fichier = getattr(e, "filename", None) or getattr(e, "filename2", None)
        print(json.dumps({"success": False, "error": str(e),
                          "fichier_verrouille": fichier}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
