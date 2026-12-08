// documents.js — vue Documents : liste par section d'audience (repliable, sticky) + panneau de lecture
// avec prévisualisation Office via /apercu (prompt 19). Tout le style est dans app.css.

(function () {
  // mini-markdown pour le lecteur (échappé d'abord)
  function mdHtml(t) {
    let s = ech(t);
    const lines = s.split('\n');
    let html = '', inList = false, inQuote = false;
    for (const line of lines) {
      let l = line;
      if (inList && !/^\s*[-*] /.test(l)) { html += '</ul>'; inList = false; }
      if (inQuote && !/^>\s?/.test(l)) { html += '</blockquote>'; inQuote = false; }
      let m;
      if ((m = l.match(/^###\s+(.*)/))) html += `<h3>${inline(m[1])}</h3>`;
      else if ((m = l.match(/^##\s+(.*)/))) html += `<h2>${inline(m[1])}</h2>`;
      else if ((m = l.match(/^#\s+(.*)/))) html += `<h1>${inline(m[1])}</h1>`;
      else if (/^---+\s*$/.test(l)) html += '<hr>';
      else if ((m = l.match(/^>\s?(.*)/))) { if (!inQuote) { html += '<blockquote>'; inQuote = true; } html += inline(m[1]) + '<br>'; }
      else if ((m = l.match(/^\s*[-*]\s+(.*)/))) { if (!inList) { html += '<ul>'; inList = true; } html += `<li>${inline(m[1])}</li>`; }
      else if (l.trim()) html += `<p>${inline(l)}</p>`;
      else html += '<br>';
    }
    if (inList) html += '</ul>';
    if (inQuote) html += '</blockquote>';
    return html;
  }
  function inline(s) {
    return s
      .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/\b(Q|D|A|R|DEP|J|REU|F|H|S)-(\d+)\b/g, (m, p, n) => `<a class="ref" href="#/voir/${p}-${n}">${p}-${n}</a>`);
  }

  // --- libellés (contrat testé dans tests/test_documents.py) ---
  function libelleSection(nom) {
    let s = String(nom || '').replace(/^\d+_/, '').replace(/\s*\(\d+\)\s*$/, '').replace(/_/g, ' ');
    return s.charAt(0).toUpperCase() + s.slice(1);
  }
  function libelleFichier(nom) {
    return String(nom).replace(/\.[^.]+$/, '').replace(/_/g, ' ');
  }
  function fmtTaille(o) {
    if (o >= 1048576) return (o / 1048576).toFixed(1).replace('.', ',') + ' Mo';
    if (o >= 1024) return Math.round(o / 1024) + ' Ko';
    return o + ' o';
  }
  function fmtDate(iso) {
    const d = String(iso || '').slice(0, 10).split('-');
    return d.length === 3 ? `${d[2]}/${d[1]}/${d[0]}` : String(iso || '');
  }
  const EXT_IMAGE = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp'];
  const EXT_OFFICE = ['pptx', 'docx', 'xlsx'];

  VUES['documents'] = async function (view) {
    let docs;
    try { docs = await API.documents(); }
    catch (e) { view.innerHTML = `<div class="erreur">${ech(e.message)}</div>`; return; }

    let montreTech = false;
    const tousFichiers = Object.values(docs).flat();
    const compte = () => tousFichiers.filter(f => montreTech || !f.technique).length;

    view.innerHTML = `
      <div class="hd"><h3>Documents</h3><span class="more">${compte()} document(s)</span></div>
      <div class="card flush"><div class="docs">
        <div class="docs-liste" id="doc-liste"></div>
        <div class="docs-lecteur" id="doc-lecteur"><div class="doc-body" id="doc-body"><p class="empty">Sélectionnez un document à gauche.</p></div></div>
      </div></div>`;

    const liste = view.querySelector('#doc-liste');

    function rendreListe() {
      let html = `<label class="tech-toggle"><input type="checkbox" id="doc-tech"${montreTech ? ' checked' : ''}> Afficher les fichiers techniques</label>`;
      for (const [sec, fichiers] of Object.entries(docs)) {
        const visibles = fichiers.filter(f => montreTech || !f.technique);
        if (!visibles.length) continue;
        html += `<section class="doc-sec"><button class="doc-sec-h" type="button">${ech(libelleSection(sec))} <span class="chev">▾</span></button><div class="doc-sec-b">`;
        let dernierSub = null;
        for (const f of visibles) {
          if (f.sous_dossier !== dernierSub) {
            dernierSub = f.sous_dossier;
            if (dernierSub) html += `<div class="doc-sub">${ech(libelleSection(dernierSub))}</div>`;
          }
          html += `<button class="doc" data-path="${ech(f.chemin)}" title="${ech(f.chemin)}">
            <span class="doc-l1"><span class="doc-nom">${ech(libelleFichier(f.nom))}</span><span class="badge b-${ech(f.ext)}">${ech(f.ext.toUpperCase())}</span></span>
            <span class="doc-meta">${fmtDate(f.modifie)} · ${fmtTaille(f.taille)}</span></button>`;
        }
        html += `</div></section>`;
      }
      liste.innerHTML = html || '<p class="empty">Aucun document.</p>';
      view.querySelector('.hd .more').textContent = `${compte()} document(s)`;
      liste.querySelector('#doc-tech').addEventListener('change', e => { montreTech = e.target.checked; rendreListe(); });
      liste.querySelectorAll('.doc-sec-h').forEach(b => b.addEventListener('click', () => b.parentElement.classList.toggle('replie')));
      liste.querySelectorAll('.doc').forEach(b => b.addEventListener('click', () => {
        liste.querySelectorAll('.doc').forEach(x => x.classList.remove('actif'));
        b.classList.add('actif');
        ouvrir(b.dataset.path);
      }));
    }
    rendreListe();

    function ouvrir(path) {
      const f = tousFichiers.find(x => x.chemin === path) ||
        { chemin: path, nom: path.split('/').pop(), ext: '', taille: 0, modifie: '' };
      const ext = String(f.ext || '').toLowerCase();
      const urlFichier = `/api/projets/${idProjet}/fichier?path=${encodeURIComponent(path)}`;
      const urlApercu = `/api/projets/${idProjet}/apercu?path=${encodeURIComponent(path)}`;
      const avecSeg = ext === 'pptx' || ext === 'docx';
      const defaut = ext === 'pptx' ? 'images' : 'html'; // pptx vu fidèlement par défaut

      const lecteur = view.querySelector('#doc-lecteur');
      lecteur.innerHTML = `
        <div class="doc-head">
          <span class="doc-titre">${ech(libelleFichier(f.nom))}</span>
          <span class="badge b-${ech(ext)}">${ech(ext.toUpperCase())}</span>
          <span class="doc-meta">modifié le ${fmtDate(f.modifie)} · ${fmtTaille(f.taille)}</span>
          <span class="doc-actions">
            ${avecSeg ? `<span class="seg" id="doc-seg"><button type="button" data-m="html">Rendu rapide</button><button type="button" data-m="images">Rendu fidèle</button></span>` : ''}
            <a class="btn" href="${urlFichier}">Télécharger</a>
            <button class="btn" id="doc-fs" type="button">Plein écran</button>
          </span>
        </div>
        <div class="doc-body" id="doc-body"><div class="spinner">Chargement...</div></div>`;
      view.querySelector('#doc-fs').addEventListener('click', () => document.body.classList.toggle('docfs'));

      const body = () => view.querySelector('#doc-body');
      let modeActif = defaut, manuel = false, resImages = null;

      async function afficher(modeOverride) {
        const b = body();
        if (!b) return;
        const mode = modeOverride || modeActif;
        if (mode === 'images' && (ext === 'pptx' || ext === 'docx')) {
          if (resImages) { rendreImages(resImages); return; }
          b.innerHTML = '<div class="spinner">Rendu fidèle (Office natif)... quelques secondes</div>';
          try {
            resImages = await API.apercu(path, 'images');
            if (body()) rendreImages(resImages);
          } catch (e) {
            if (e.status === 501 && !manuel) { modeActif = 'html'; majSeg(); afficher('html'); return; }
            b.innerHTML = `<div class="erreur">${ech(e.message)} — <a href="${urlFichier}">télécharger le fichier</a> ou repassez en « Rendu rapide ».</div>`;
          }
          return;
        }
        if (mode === 'html' && EXT_OFFICE.includes(ext)) {
          b.innerHTML = `<iframe class="apercu" sandbox="allow-scripts" src="${urlApercu}&mode=html"></iframe>`;
          return;
        }
        if (ext === 'md' || ext === 'txt') {
          try {
            const d = await API.document(path);
            if (!body()) return;
            b.className = 'doc-body md';
            b.style.padding = '22px 30px';
            b.innerHTML = mdHtml(d.contenu);
          } catch (e) { b.innerHTML = `<div class="erreur">${ech(e.message)}</div>`; }
          return;
        }
        if (ext === 'csv') {
          try {
            const d = await API.document(path);
            if (!body()) return;
            const sep = d.contenu.includes(';') ? ';' : ',';
            const rows = d.contenu.trim().split('\n').map(l => l.split(sep));
            b.innerHTML = '<table class="csv">' + rows.map((r, i) =>
              '<tr>' + r.map(c => `<t${i === 0 ? 'h' : 'd'}>${ech(c)}</t${i === 0 ? 'h' : 'd'}>`).join('') + '</tr>').join('') + '</table>';
          } catch (e) { b.innerHTML = `<div class="erreur">${ech(e.message)}</div>`; }
          return;
        }
        if (ext === 'json') {
          try {
            const d = await API.document(path);
            if (!body()) return;
            b.innerHTML = `<pre class="json">${ech(d.contenu)}</pre>`;
          } catch (e) { b.innerHTML = `<div class="erreur">${ech(e.message)}</div>`; }
          return;
        }
        if (ext === 'pdf') {
          b.innerHTML = `<iframe class="apercu" src="${urlFichier}"></iframe>`;
          return;
        }
        if (EXT_IMAGE.includes(ext)) {
          b.innerHTML = `<img class="diapo" src="${urlFichier}" alt="${ech(f.nom)}">`;
          return;
        }
        b.innerHTML = `<div class="erreur">Aperçu non supporté pour .${ech(ext)} — <a href="${urlFichier}">télécharger le fichier</a>.</div>`;
      }

      function rendreImages(res) {
        const b = body();
        if (!b) return;
        b.innerHTML = res.images.map((u, i) =>
          `<img class="diapo" src="${u}" alt="page ${i + 1}" loading="lazy"><p class="doc-cap">${i + 1} / ${res.pages}</p>`).join('');
      }

      const seg = view.querySelector('#doc-seg');
      function majSeg() {
        if (!view.querySelector('#doc-seg')) return;
        seg.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.m === modeActif));
      }
      if (seg) {
        seg.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
          manuel = true;
          modeActif = b.dataset.m;
          majSeg();
          afficher();
        }));
        majSeg();
        if (ext === 'pptx') {
          // défaut « Rendu fidèle » : on montre le HTML tout de suite, puis on bascule
          // automatiquement sur les images quand elles sont prêtes (sauf choix manuel)
          API.apercu(path, 'images')
            .then(res => { resImages = res; if (!manuel && body()) afficher(); })
            .catch(e => { if (e.status === 501 && !manuel) { modeActif = 'html'; majSeg(); } });
          afficher('html');
        } else {
          afficher(defaut);
        }
      } else {
        // xlsx (pas de bascule images) -> aperçu HTML officecli ; autres formats -> leur branche
        afficher(EXT_OFFICE.includes(ext) ? 'html' : ext);
      }
    }
  };
})();
