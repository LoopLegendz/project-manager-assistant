// api.js — wrappers fetch vers l'API FastAPI. La page projet connaît idProjet (défini dans router.js).
window.API = {
  async infos() {
    const r = await fetch('/api/projets/' + idProjet);
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    return r.json();
  },
  async etat() {
    const r = await fetch('/api/projets/' + idProjet + '/etat');
    if (!r.ok) throw new Error('etat: ' + r.statusText);
    return r.json();
  },
  async documents() {
    const r = await fetch('/api/projets/' + idProjet + '/documents');
    if (!r.ok) throw new Error('documents: ' + r.statusText);
    return r.json();
  },
  async chatGet() {
    const r = await fetch('/api/projets/' + idProjet + '/chat');
    return r.json();
  },
  // payload = { message, thinking?, nouvelle_session?, compacter? } — répond 202 {en_cours, profil, timeout_s, ...}
  async chatPost(payload) {
    const r = await fetch('/api/projets/' + idProjet + '/chat', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await r.json().catch(() => ({}));
    if (r.status === 409) { const e = new Error(data.detail || 'Un run est déjà en cours.'); e.status = 409; throw e; }
    if (!r.ok) throw new Error(data.detail || r.statusText);
    return data;
  },
  async runs() {
    const r = await fetch('/api/projets/' + idProjet + '/runs');
    if (!r.ok) throw new Error('runs: ' + r.statusText);
    return r.json();
  },
  async reponsesPost(reponses, signal) {
    const r = await fetch('/api/projets/' + idProjet + '/reponses', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reponses }), signal,
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || r.statusText);
    return data;
  },
  async document(path) {
    const r = await fetch('/api/projets/' + idProjet + '/document?path=' + encodeURIComponent(path));
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    return r.json();
  },
  // mode=html -> le HTML est servi directement par la route (CSP côté serveur) ;
  // mode=images -> renvoie {pages, images: [url...]}
  async apercu(path, mode) {
    const r = await fetch('/api/projets/' + idProjet + '/apercu?path=' + encodeURIComponent(path)
      + '&mode=' + encodeURIComponent(mode));
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(data.detail || r.statusText); e.status = r.status; throw e; }
    return data;
  },
};
