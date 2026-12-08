#!/usr/bin/env python3
"""Génère la maquette statique maquettes/documents.html (étape 2 du prompt 19).

Données réelles lues dans le projet démo ; CSS = thème app.css + CSS proposé pour la
nouvelle vue Documents. Script temporaire : le HTML généré est l'artefact livrable."""
import datetime
import json
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

APP = Path("C:/Users/vissartel/Agent Project Manager/Project Manager Assistant/assistant-cdp")
PROJET = APP / "projets" / "migration-messagerie-s-ge"
OUT = APP / "maquettes"
DOSSIERS = ["0_Entrants", "1_Perso", "2_Projet", "3_Direction", "4_Public"]


def technique(nom: str) -> bool:
    return nom.endswith(".bak") or nom.endswith("_content.json") or nom.startswith("~$")


data = {}
for d in DOSSIERS:
    fichiers = []
    base = PROJET / d
    if base.is_dir():
        for f in sorted(base.rglob("*")):
            if f.is_file():
                rel = f.relative_to(PROJET).as_posix()
                st = f.stat()
                sous = f.parent.relative_to(base).as_posix()
                fichiers.append({
                    "chemin": rel,
                    "nom": f.name,
                    "sous_dossier": "" if sous == "." else sous,
                    "ext": f.suffix.lstrip(".").lower(),
                    "taille": st.st_size,
                    "modifie": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                    "technique": technique(f.name),
                })
    data[d] = fichiers

OUT.mkdir(exist_ok=True)

# --- rendu fidèle d'une diapo du vrai pptx de démo (pour l'aperçu du panneau) ---
slide_png = OUT / "apercu_slide1.png"
pptx = PROJET / "3_Direction" / "Support_COPIL_2026-12-08.pptx"
if pptx.exists() and not slide_png.exists():
    try:
        r = subprocess.run([str(APP / "bin" / "officecli.exe"), "view", str(pptx),
                            "screenshot", "--render", "native", "--page", "1", "-o", str(slide_png)],
                           capture_output=True, text=True, timeout=90)
        if r.returncode != 0 or not slide_png.exists():
            slide_png.unlink(missing_ok=True)
    except Exception:
        slide_png.unlink(missing_ok=True)
HAVE_SLIDE = slide_png.exists()

def generer():
    html = TEMPLATE.replace("/*__DATA__*/", json.dumps(data, ensure_ascii=False))
    html = html.replace("/*__HAVE_SLIDE__*/", "true" if HAVE_SLIDE else "false")
    # contenus réels embarqués (lisibles en texte) pour que la maquette montre de vrais aperçus
    contenus_md, contenus_csv, contenus_json = {}, {}, {}
    for d, fichiers in data.items():
        for f in fichiers:
            p = PROJET / f["chemin"]
            if f["ext"] in ("md", "txt") and f["taille"] < 60000:
                contenus_md[f["chemin"]] = p.read_text(encoding="utf-8")
            elif f["ext"] == "csv" and f["taille"] < 20000:
                contenus_csv[f["chemin"]] = p.read_text(encoding="utf-8")
            elif f["ext"] == "json" and f["taille"] < 20000:
                contenus_json[f["chemin"]] = p.read_text(encoding="utf-8")
    inj = ("window.CONTENUS_MD = " + json.dumps(contenus_md, ensure_ascii=False) + ";\n"
           + "window.CONTENUS_CSV = " + json.dumps(contenus_csv, ensure_ascii=False) + ";\n"
           + "window.CONTENUS_JSON = " + json.dumps(contenus_json, ensure_ascii=False) + ";")
    html = html.replace("/*__CONTENUS__*/", inj)
    (OUT / "documents.html").write_text(html, encoding="utf-8")
    print(f"maquette écrite : {OUT / 'documents.html'}  (slide PNG: {HAVE_SLIDE})")


TEMPLATE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>Maquette — page Documents proposée</title>
<style>
/* ===== thème sombre repris de app/static/css/app.css ===== */
:root { color-scheme: dark;
  --page:#0c0d0f; --side:#101114; --surface:#141518; --raised:#1b1c20; --raised2:#23242a;
  --ink:#f0efec; --ink2:#b9b8b0; --muted:#85847d;
  --hair:#23242a; --axis:#33343b; --border:rgba(255,255,255,0.08); --wash:rgba(255,255,255,0.045);
  --good:#0ca30c; --warning:#fab219; --serious:#ec835a; --critical:#d03b3b; --info:#3987e5; --neutral:#85847d;
  --brand:linear-gradient(90deg,#5b54f5 0%,#2f8fd8 50%,#12d3a4 100%); --sidew:236px; }
* { box-sizing:border-box; }
body { margin:0; background:var(--page); color:var(--ink); font:14px/1.5 "Segoe UI",system-ui,sans-serif; -webkit-font-smoothing:antialiased; }
button { font:inherit; color:inherit; }
.bandeau-maquette { padding:8px 30px; background:var(--warning); color:#0c0d0f; font-size:12.5px; font-weight:600; }
aside { position:fixed; inset:0 auto 0 0; width:var(--sidew); background:var(--side); border-right:1px solid var(--hair); z-index:20; padding:18px 10px; }
.brand { display:flex; gap:11px; align-items:center; padding:0 8px 14px; }
.brand .logo { width:34px; height:34px; border-radius:8px; background:var(--brand); display:grid; place-items:center; font-weight:700; color:#fff; }
.brand .t { font-size:15.5px; font-weight:650; } .brand .s { font-size:11.5px; color:var(--ink2); }
.rule { height:2px; background:var(--brand); opacity:.85; margin-bottom:10px; }
aside .grp { font-size:10.5px; text-transform:uppercase; letter-spacing:.1em; color:var(--muted); padding:14px 10px 5px; }
aside nav a { display:flex; padding:7px 10px; border-radius:8px; text-decoration:none; color:var(--ink2); font-size:13.5px; }
aside nav a.on { background:var(--raised); color:var(--ink); box-shadow:inset 2px 0 0 #2f8fd8; }
.wrap { margin-left:var(--sidew); min-height:100vh; }
.top { position:sticky; top:0; z-index:15; background:rgba(12,13,15,.9); border-bottom:1px solid var(--hair); padding:12px 30px; display:flex; gap:18px; align-items:center; }
.top h1 { margin:0; font-size:18px; font-weight:650; }
.top .hint { color:var(--muted); font-size:12.5px; }
main { padding:22px 30px 80px; max-width:1560px; }
.card { background:var(--surface); border:1px solid var(--border); border-radius:14px; padding:18px 20px; }
.card.flush { padding:0; overflow:hidden; }
.hd { display:flex; align-items:baseline; gap:10px; margin-bottom:10px; }
.hd h3 { margin:0; font-size:14.5px; font-weight:650; }
.hd .more { margin-left:auto; font-size:12.5px; color:var(--ink2); }
.btn { all:unset; cursor:pointer; padding:7px 14px; border-radius:8px; border:1px solid var(--axis); background:var(--raised); font-size:13px; color:var(--ink); white-space:nowrap; }
.btn:hover { background:var(--raised2); }
.seg { display:inline-flex; background:var(--raised); border:1px solid var(--axis); border-radius:8px; padding:2px; }
.seg button { all:unset; cursor:pointer; padding:4px 11px; border-radius:6px; font-size:12.5px; color:var(--ink2); }
.seg button.on { background:var(--raised2); color:var(--ink); }
.spinner { color:var(--muted); font-style:italic; padding:20px 0; text-align:center; }
.erreur { color:#fff; background:var(--critical); border-radius:6px; padding:10px; margin:10px 0; font-size:14px; }
.empty { color:var(--muted); font-style:italic; margin:6px 0; }
.md h1 { font-size:22px; margin:0 0 12px; } .md h2 { font-size:16.5px; margin:28px 0 8px; padding-top:14px; border-top:1px solid var(--hair); }
.md h3 { font-size:14.5px; margin:20px 0 6px; } .md p { margin:8px 0; max-width:92ch; }
.md ul { margin:8px 0; padding-left:22px; max-width:92ch; } .md li { margin:3px 0; }
.md table { width:100%; border-collapse:collapse; font-size:13px; margin:12px 0; }
.md th { text-align:left; color:var(--muted); font-size:10.5px; text-transform:uppercase; padding:8px 10px; border-bottom:1px solid var(--axis); }
.md td { padding:9px 10px; border-bottom:1px solid var(--hair); }
.md code { background:var(--raised); padding:1px 5px; border-radius:4px; font:12px Consolas,monospace; }
table.csv { width:100%; border-collapse:collapse; font-size:13px; }
table.csv th { text-align:left; color:var(--muted); font-size:10.5px; text-transform:uppercase; padding:8px 10px; border-bottom:1px solid var(--axis); }
table.csv td { padding:9px 10px; border-bottom:1px solid var(--hair); }
pre.json { margin:0; padding:16px 20px; font:12.5px Consolas,monospace; overflow:auto; }

/* ===== CSS PROPOSÉ pour la nouvelle vue Documents (à valider) ===== */
.docs { display:grid; grid-template-columns:320px 1fr; min-height:70vh; }
.docs-liste { border-right:1px solid var(--hair); max-height:74vh; overflow-y:auto; padding:10px; }
.tech-toggle { display:flex; gap:8px; align-items:center; font-size:12px; color:var(--muted); padding:2px 8px 10px; cursor:pointer; }
.doc-sec { margin-top:12px; }
.doc-sec-h { all:unset; display:flex; width:100%; cursor:pointer; position:sticky; top:0; z-index:2;
  background:var(--raised); color:var(--ink); font-weight:650; font-size:13px;
  padding:8px 10px; border-radius:8px 8px 0 0; border-bottom:1px solid var(--axis); }
.doc-sec-h .chev { margin-left:auto; color:var(--muted); }
.doc-sec.replie .doc-sec-b { display:none; }
.doc-sec-b { padding:6px 0 6px 8px; }
.doc-sub { font-size:10.5px; text-transform:uppercase; letter-spacing:.08em; color:var(--muted); padding:8px 8px 3px; }
.doc { all:unset; display:block; width:100%; cursor:pointer; padding:6px 8px; border-radius:7px; color:var(--ink2); font-size:12.5px; }
.doc:hover { background:var(--wash); color:var(--ink); }
.doc.actif { background:var(--raised2); color:var(--ink); box-shadow:inset 2px 0 0 var(--info); }
.doc-l1 { display:flex; align-items:center; gap:8px; }
.doc-nom { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.doc-meta { display:block; color:var(--muted); font-size:11px; margin-top:2px; }
.badge { font-size:9.5px; font-weight:700; letter-spacing:.06em; border-radius:5px; padding:1px 6px; border:1px solid; margin-left:auto; flex:none; }
.b-pptx { color:#f2a65a; border-color:color-mix(in srgb,#f2a65a 45%,transparent); background:color-mix(in srgb,#f2a65a 12%,transparent); }
.b-docx { color:#6ea8e8; border-color:color-mix(in srgb,#6ea8e8 45%,transparent); background:color-mix(in srgb,#6ea8e8 12%,transparent); }
.b-xlsx { color:#5fbf7a; border-color:color-mix(in srgb,#5fbf7a 45%,transparent); background:color-mix(in srgb,#5fbf7a 12%,transparent); }
.b-md,.b-txt { color:var(--ink2); border-color:var(--axis); background:var(--raised); }
.b-csv,.b-json { color:#c9a2e8; border-color:color-mix(in srgb,#c9a2e8 45%,transparent); background:color-mix(in srgb,#c9a2e8 12%,transparent); }
.b-pdf { color:var(--serious); border-color:color-mix(in srgb,var(--serious) 45%,transparent); background:color-mix(in srgb,var(--serious) 12%,transparent); }
.b-img { color:var(--info); border-color:color-mix(in srgb,var(--info) 45%,transparent); background:color-mix(in srgb,var(--info) 12%,transparent); }
.docs-lecteur { display:flex; flex-direction:column; max-height:74vh; }
.doc-head { display:flex; align-items:center; gap:10px; flex-wrap:wrap; padding:10px 16px; border-bottom:1px solid var(--hair); }
.doc-titre { font-weight:650; font-size:14px; }
.doc-actions { margin-left:auto; display:flex; gap:8px; align-items:center; }
.doc-body { flex:1; overflow:auto; }
.doc-body iframe.apercu { width:100%; height:100%; border:0; display:block; min-height:60vh; }
.doc-body img.diapo { display:block; margin:14px auto; max-width:92%; border:1px solid var(--axis); border-radius:8px; }
.doc-cap { text-align:center; color:var(--muted); font-size:12px; margin:0 0 14px; }
body.docfs .docs { position:fixed; inset:0; z-index:80; background:var(--page); min-height:100vh; }
body.docfs main { padding:0; max-width:none; } body.docfs .top, body.docfs aside, body.docfs .bandeau-maquette, body.docfs .hd { display:none; }
</style>
</head>
<body>
<div class="bandeau-maquette">MAQUETTE — page « Documents » proposée (données réelles du projet démo, thème de l'app). Double-clic sur ce fichier suffit pour l'ouvrir.</div>
<aside>
  <div class="brand"><span class="logo">CDP</span><span><span class="t">Assistant CDP</span><br><span class="s">Pilotage du projet</span></span></div>
  <div class="rule"></div>
  <nav>
    <div class="grp">Projet</div><a href="#">Chat</a><a href="#">Synthèse</a><a href="#">Cockpit</a>
    <div class="grp">Divers</div><a href="#" class="on">Documents</a><a href="#">Par interlocuteur</a>
  </nav>
</aside>
<div class="wrap">
  <div class="top"><h1>Migration messagerie S-GE</h1><span class="hint">actif</span></div>
  <main id="view"></main>
</div>
<script>
const DATA = /*__DATA__*/;
const HAVE_SLIDE = /*__HAVE_SLIDE__*/;
const idProjet = "migration-messagerie-s-ge";
function ech(s){ return String(s==null?"":s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
/* --- fonctions proposées (à valider) --- */
function libelleSection(nom) {
  let s = String(nom||'').replace(/^\d+_/, '').replace(/\s*\(\d+\)\s*$/, '').replace(/_/g, ' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
}
function libelleFichier(nom) { return String(nom).replace(/\.[^.]+$/, '').replace(/_/g, ' '); }
function fmtTaille(o) {
  if (o >= 1048576) return (o/1048576).toFixed(1).replace('.', ',') + ' Mo';
  if (o >= 1024) return Math.round(o/1024) + ' Ko';
  return o + ' o';
}
function fmtDate(iso) { const d = String(iso||'').slice(0,10).split('-'); return d.length===3 ? `${d[2]}/${d[1]}/${d[0]}` : iso; }
function mdHtml(t) {
  let s = ech(t); const lines = s.split('\n'); let html='', inList=false;
  for (const line of lines) {
    let l = line, m;
    if (inList && !/^\s*[-*] /.test(l)) { html += '</ul>'; inList=false; }
    if ((m = l.match(/^###\s+(.*)/))) html += `<h3>${m[1]}</h3>`;
    else if ((m = l.match(/^##\s+(.*)/))) html += `<h2>${m[1]}</h2>`;
    else if ((m = l.match(/^#\s+(.*)/))) html += `<h1>${m[1]}</h1>`;
    else if (/^---+\s*$/.test(l)) html += '<hr>';
    else if ((m = l.match(/^\s*[-*]\s+(.*)/))) { if(!inList){html+='<ul>';inList=true;} html += `<li>${m[1].replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>').replace(/`([^`]+)`/g,'<code>$1</code>')}</li>`; }
    else if (l.trim()) html += `<p>${l.replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>').replace(/`([^`]+)`/g,'<code>$1</code>')}</p>`;
  }
  if (inList) html += '</ul>';
  return html;
}
const view = document.getElementById('view');
let total = 0, montreTech = false;

function rendreListe() {
  let html = `<div class="hd"><h3>Documents</h3><span class="more">${total} document(s)</span></div>
  <div class="card flush"><div class="docs">
    <div class="docs-liste" id="doc-liste">
      <label class="tech-toggle"><input type="checkbox" id="doc-tech" ${montreTech?'checked':''}> Afficher les fichiers techniques</label>`;
  for (const [sec, fichiers] of Object.entries(DATA)) {
    const visibles = fichiers.filter(f => montreTech || !f.technique);
    if (!visibles.length) continue;
    html += `<section class="doc-sec" data-sec="${ech(sec)}">
      <button class="doc-sec-h" type="button">${ech(libelleSection(sec))} <span class="chev">▾</span></button>
      <div class="doc-sec-b">`;
    let dernierSub = null;
    for (const f of visibles) {
      if (f.sous_dossier !== dernierSub) { dernierSub = f.sous_dossier; if (dernierSub) html += `<div class="doc-sub">${ech(libelleSection(dernierSub))}</div>`; }
      html += `<button class="doc" data-path="${ech(f.chemin)}" title="${ech(f.chemin)}">
        <span class="doc-l1"><span class="doc-nom">${ech(libelleFichier(f.nom))}</span><span class="badge b-${ech(f.ext)}">${ech(f.ext.toUpperCase())}</span></span>
        <span class="doc-meta">${fmtDate(f.modifie)} · ${fmtTaille(f.taille)}</span>
      </button>`;
    }
    html += `</div></section>`;
  }
  html += `</div>
    <div class="docs-lecteur"><div class="doc-body" id="doc-body" style="display:flex;align-items:center;justify-content:center"><p class="empty">Sélectionnez un document à gauche.</p></div></div>
  </div></div>`;
  view.innerHTML = html;
  total = Object.values(DATA).flat().filter(f => montreTech || !f.technique).length;
  view.querySelector('#doc-count') && (view.querySelector('.hd .more').textContent = `${total} document(s)`);
  document.getElementById('doc-tech').addEventListener('change', e => { montreTech = e.target.checked; rendreListe(); });
  view.querySelectorAll('.doc-sec-h').forEach(b => b.addEventListener('click', () => b.parentElement.classList.toggle('replie')));
  view.querySelectorAll('.doc').forEach(b => b.addEventListener('click', () => {
    view.querySelectorAll('.doc').forEach(x => x.classList.remove('actif'));
    b.classList.add('actif');
    ouvrir(b.dataset.path);
  }));
}

function ouvrir(path) {
  const f = Object.values(DATA).flat().find(x => x.chemin === path);
  const ext = f.ext;
  const body = document.getElementById('doc-body');
  const head = `
    <div class="docs-lecteur" style="max-height:none">
    <div class="doc-head">
      <span class="doc-titre">${ech(libelleFichier(f.nom))}</span><span class="badge b-${ech(ext)}">${ech(ext.toUpperCase())}</span>
      <span class="doc-meta">modifié le ${fmtDate(f.modifie)} · ${fmtTaille(f.taille)}</span>
      <span class="doc-actions">
        ${['pptx','docx'].includes(ext) ? `<span class="seg"><button data-m="html" class="${ext==='docx'?'on':''}">Rendu rapide</button><button data-m="images" class="${ext==='pptx'?'on':''}">Rendu fidèle</button></span>` : ''}
        <a class="btn" href="#" onclick="return false">Télécharger</a>
        <button class="btn" id="doc-fs">Plein écran</button>
      </span>
    </div>
    <div class="doc-body" id="doc-body2"></div></div>`;
  // remplace le panneau entier
  const lecteur = body.closest('.docs-lecteur');
  lecteur.outerHTML = head;
  const b2 = document.getElementById('doc-body2');
  document.getElementById('doc-fs').addEventListener('click', () => document.body.classList.toggle('docfs'));
  if (['pptx','docx'].includes(ext)) {
    lecteur.querySelectorAll('.seg button').forEach(btn => btn.addEventListener('click', () => {
      lecteur.querySelectorAll('.seg button').forEach(x => x.classList.remove('on'));
      btn.classList.add('on');
      if (btn.dataset.m === 'images' && HAVE_SLIDE) {
        b2.innerHTML = `<img class="diapo" src="apercu_slide1.png" alt="diapositive 1"><p class="doc-cap">1 / 14 — diapositive 1 (rendu fidèle, PowerPoint natif)</p>`;
      } else {
        b2.innerHTML = `<iframe class="apercu" sandbox="allow-scripts" srcdoc="<div style='font:14px Segoe UI;padding:30px;background:#fff;color:#111'><h1 style='color:#F01E1E'>${ech(libelleFichier(f.nom))}</h1><p>Aperçu HTML officecli (rendu rapide, 0,3 s) — simulé ici par cet encart.</p></div>"></iframe>`;
      }
    }));
    lecteur.querySelector('.seg button.on').click();
    if (ext === 'pptx' && !HAVE_SLIDE) b2.innerHTML = '<p class="empty">Rendu fidèle : 14 PNG (2–3 s) — non généré dans cette maquette.</p>';
    if (ext === 'pptx') { /* défaut images pour pptx */ }
  } else if (ext === 'md' || ext === 'txt') {
    b2.className = 'doc-body md'; b2.style.padding = '22px 30px';
    b2.innerHTML = '<div class="spinner">Chargement...</div>';
    fetch('').catch(()=>{});
    // contenu réel embarqué pour la maquette :
    const contenu = (window.CONTENUS_MD && window.CONTENUS_MD[path]) || "(contenu du fichier)";
    b2.innerHTML = mdHtml(contenu);
  } else if (ext === 'csv') {
    b2.innerHTML = '<div class="spinner">Chargement...</div>';
    const c = window.CONTENUS_CSV[path] || '';
    const rows = c.trim().split('\n').map(l => l.split(';'));
    b2.innerHTML = '<table class="csv">' + rows.map((r,i) => '<tr>' + r.map(c2 => `<t${i===0?'h':'d'}>${ech(c2)}</t${i===0?'h':'d'}>`).join('') + '</tr>').join('') + '</table>';
  } else if (ext === 'json') {
    b2.innerHTML = '<pre class="json">' + ech((window.CONTENUS_JSON[path]||'{}').slice(0, 1200)) + '</pre>';
  } else if (ext === 'xlsx') {
    b2.innerHTML = `<iframe class="apercu" sandbox="allow-scripts" srcdoc="<div style='font:14px Segoe UI;padding:20px;background:#fff;color:#111'><table border=1 cellpadding=6><tr><th>Option</th><th>Budget</th></tr><tr><td>Alpha (retenue)</td><td>395 k€ TTC</td></tr><tr><td>Beta</td><td>350 k€ TTC</td></tr></table><p style='color:#666'>Aperçu HTML officecli du classeur (simulé) — 0,3 s.</p></div>"></iframe>`;
  } else if (ext === 'pdf') {
    b2.innerHTML = `<iframe class="apercu" src="#" title="pdf"></iframe>`;
  } else {
    b2.innerHTML = `<img class="diapo" src="#" alt="">`;
  }
}

/* contenus réels embarqués pour la maquette (md/csv/json du projet démo) */
window.CONTENUS_MD = {}; window.CONTENUS_CSV = {}; window.CONTENUS_JSON = {};
/*__CONTENUS__*/

rendreListe();
</script>
</body>
</html>
"""


generer()
