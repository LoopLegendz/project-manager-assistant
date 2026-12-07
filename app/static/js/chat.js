// chat.js — vue Chat de la SPA + parcours de création (questions) si le projet n'est pas actif.
// Enregistre VUES['chat'].
//
// Le POST /chat répond 202 et lance le run en arrière-plan : on poll GET /chat toutes les 3 s
// jusqu'à l'arrivée du nouveau message (pas de timeout front à 5 min). Hard max = timeout_s + 60.

(function () {
  function ajouterMsg(chat, m) {
    const div = document.createElement('div');
    div.className = 'msg ' + m.role;
    div.innerHTML = mdLeger(m.texte);
    chat.appendChild(div);
    if (m.role === 'assistant' && (m.cost_usd != null || m.duree_s != null)) {
      const meta = document.createElement('div');
      meta.className = 'msg meta';
      meta.textContent = `${m.duree_s ?? '?'}s — ${m.cost_usd != null ? m.cost_usd.toFixed(4) + ' USD' : ''}`;
      chat.appendChild(meta);
    }
    chat.scrollTop = chat.scrollHeight;
  }

  // Popup d'alerte contexte (une fois par session de navigation) — plan perf W6.
  function peutEtrePopupContexte(d, envoyer) {
    const c = d && d.contexte;
    if (!c || !c.alerte) return;
    const cle = 'cdp_alerte_contexte_vu';
    if (sessionStorage.getItem(cle)) return;
    sessionStorage.setItem(cle, '1');
    const overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.innerHTML = `
      <div class="card modal">
        <h3>Cette discussion approche de sa limite</h3>
        <p>Environ <b>${c.input_k} k tokens</b> de contexte utilisés sur <b>${c.fenetre_k} k</b> : les réponses risquent de ralentir.</p>
        <ul>
          <li><b>Résumer et continuer</b> (recommandé) — je résume cette discussion en un texte compact et je repars d'un contexte allégé. Rien n'est perdu : l'état du projet reste sauvegardé dans <code>etat/</code>.</li>
          <li><b>Nouvelle discussion</b> — on repart de zéro ; cette discussion reste consultable dans l'historique.</li>
        </ul>
        <input type="text" id="popup-msg" placeholder="Votre prochain message (optionnel)" style="width:100%;margin-top:6px;font:inherit;font-size:14px;padding:8px 12px;border-radius:9px;border:1px solid var(--axis);background:var(--raised);color:var(--ink)">
        <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
          <button class="btn pri" id="popup-resumer">Résumer et continuer</button>
          <button class="btn" id="popup-nouvelle">Nouvelle discussion</button>
          <button class="btn" id="popup-fermer" style="margin-left:auto">Plus tard</button>
        </div>
      </div>`;
    document.body.appendChild(overlay);
    const fermer = () => overlay.remove();
    const msg = () => (overlay.querySelector('#popup-msg').value.trim() || 'Continue sur cette base.');
    overlay.querySelector('#popup-fermer').addEventListener('click', fermer);
    overlay.querySelector('#popup-resumer').addEventListener('click', () => { fermer(); envoyer(msg(), { compacter: true }); });
    overlay.querySelector('#popup-nouvelle').addEventListener('click', () => { fermer(); envoyer(msg(), { nouvelle_session: true }); });
  }

  async function rendreChat(view) {
    const data = await API.chatGet();
    view.innerHTML = `
      <div class="card">
        <div class="hd"><h3>Conversation avec l'assistant</h3>
          <button class="btn" id="btn-rafraichir-chat" style="margin-left:auto">Rafraîchir</button></div>
        <div class="msg meta" id="metriques-run" style="text-align:left;padding:0 0 6px 0"></div>
        <div class="chat" id="chat"></div>
        <form class="chat-form" id="form-chat">
          <input type="text" id="input-chat" placeholder="Écrivez à l'assistant..." autocomplete="off">
          <button type="submit" class="btn pri" id="btn-chat">Envoyer</button>
        </form>
        <div id="statut-chat"></div>
      </div>`;
    const chat = view.querySelector('#chat');
    const statut = view.querySelector('#statut-chat');
    const input = view.querySelector('#input-chat');
    const btn = view.querySelector('#btn-chat');
    const metriques = view.querySelector('#metriques-run');

    let nbRendus = 0;
    for (const m of data.messages) ajouterMsg(chat, m);
    nbRendus = data.messages.length;

    // métriques du dernier run (audit perf W1)
    try {
      const r = await API.runs();
      const last = r.runs && r.runs[0];
      if (last) {
        metriques.textContent = `Dernier run : ${last.duree_s ?? '?'}s · ${last.steps ?? '?'} étapes · ${last.input_k ?? '?'}k tokens en entrée · ${last.cost_usd != null ? last.cost_usd.toFixed(4) + ' $' : '—'} · code ${last.code}`;
      }
    } catch (e) { /* silencieux */ }

    let pollTimer = null;
    let hardTimer = null;
    const fileAttente = []; // messages à renvoyer après la fin d'un run en cours (409)

    function arreterPoll() {
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      if (hardTimer) { clearTimeout(hardTimer); hardTimer = null; }
    }

    function rerendreDepuisServeur(d) {
      if (d.messages.length !== nbRendus) {
        chat.innerHTML = '';
        for (const m of d.messages) ajouterMsg(chat, m);
        nbRendus = d.messages.length;
      }
    }

    async function pollOnce() {
      if (!view.isConnected) { arreterPoll(); return; }
      let d;
      try { d = await API.chatGet(); } catch (e) { return; }
      rerendreDepuisServeur(d);
      peutEtrePopupContexte(d, envoyer);
      if (d.run_en_cours) {
        statut.innerHTML = `<div class="spinner">Un run est en cours côté serveur depuis ${d.run_en_cours.age_s}s (pid ${d.run_en_cours.pid || '?'}). Réponse à l'arrivée — contrôle toutes les 3 s.</div>`;
        input.disabled = true; btn.disabled = true;
      } else {
        arreterPoll();
        statut.innerHTML = '';
        input.disabled = false; btn.disabled = false;
        if (window.rafraichirEtat) window.rafraichirEtat();
        if (fileAttente.length) {
          const f = fileAttente.shift();
          envoyer(f.message, f.options);
        }
      }
    }

    function demarrerPoll(timeoutS) {
      arreterPoll();
      pollTimer = setInterval(pollOnce, 3000);
      pollOnce();
      hardTimer = setTimeout(() => {
        arreterPoll();
        statut.innerHTML = `<div class="erreur">Le run dépasse ${Math.round(timeoutS) + 60}s côté serveur — il continue peut-être encore. Cliquez sur Rafraîchir dans quelques instants.</div>`;
        input.disabled = false; btn.disabled = false;
      }, (timeoutS + 60) * 1000);
    }

    async function envoyer(message, options) {
      if (!message || !message.trim()) return;
      input.value = '';
      btn.disabled = true;
      ajouterMsg(chat, { role: 'user', texte: message });
      nbRendus++;
      statut.innerHTML = '<div class="spinner">Envoi…</div>';
      try {
        const data = await API.chatPost(Object.assign({ message }, options || {}));
        if (data.en_cours) {
          demarrerPoll(data.timeout_s || 900); // pollOnce affiche le statut détaillé
        } else {
          // compat : réponse synchrone
          ajouterMsg(chat, { role: 'assistant', texte: data.reponse, cost_usd: data.cost_usd, duree_s: data.duree_s });
          nbRendus++;
          statut.innerHTML = '';
          btn.disabled = false;
          if (window.rafraichirEtat) window.rafraichirEtat();
        }
      } catch (err) {
        if (err.status === 409) {
          statut.innerHTML = `<div class="spinner">${ech(err.message)} — j'attends la fin du run pour renvoyer votre message.</div>`;
          fileAttente.push({ message, options: options || {} });
          demarrerPoll(900);
        } else {
          statut.innerHTML = `<div class="erreur">${ech(err.message)}</div>`;
          btn.disabled = false;
        }
      }
    }

    view.querySelector('#form-chat').addEventListener('submit', (e) => {
      e.preventDefault();
      envoyer(input.value.trim(), {});
    });

    view.querySelector('#btn-rafraichir-chat').addEventListener('click', async () => {
      const d = await API.chatGet();
      rerendreDepuisServeur(d);
      peutEtrePopupContexte(d, envoyer);
      if (d.run_en_cours) demarrerPoll(900);
      if (window.rafraichirEtat) window.rafraichirEtat();
    });

    // si un run est déjà en cours côté serveur (verrou), le surveiller jusqu'à sa fin
    if (data.run_en_cours) demarrerPoll(900);
    else peutEtrePopupContexte(data, envoyer);
  }

  // parcours de création si le projet n'est pas encore actif
  async function rendreParcours(view, info) {
    if (info.etape === 'questions' && info.pre_analyse && info.pre_analyse.questions) {
      const qs = info.pre_analyse.questions;
      view.innerHTML = `
        <div class="card">
          <h3>Quelques questions avant de créer l'espace projet</h3>
          <p class="lead">Tour ${info.tour || 1} — ${qs.length} question(s).</p>
          <form id="form-questions"></form>
          <div id="statut-q"></div>
        </div>`;
      const form = view.querySelector('#form-questions');
      for (const q of qs) {
        const div = document.createElement('div');
        div.style.marginBottom = '14px';
        div.innerHTML = `<div style="font-size:14px"><a class="ref" href="#/voir/${ech(q.id)}">${ech(q.id)}</a> — ${liens(q.question)}</div>
          <div style="font-size:12px;color:var(--muted)">${ech(q.pourquoi || '')}</div>`;
        const input = document.createElement('input');
        input.type = 'text';
        input.name = q.id;
        input.placeholder = q.proposition_par_defaut ? 'Par défaut : ' + q.proposition_par_defaut : '';
        input.style.cssText = 'width:100%;margin-top:4px;font:inherit;font-size:14px;padding:8px 12px;border-radius:9px;border:1px solid var(--axis);background:var(--raised);color:var(--ink)';
        div.appendChild(input);
        form.appendChild(div);
      }
      const btn = document.createElement('button');
      btn.type = 'submit';
      btn.className = 'btn pri';
      btn.textContent = 'Envoyer les réponses';
      form.appendChild(btn);
      form.addEventListener('submit', async (e) => {
        e.preventDefault();
        btn.disabled = true;
        const statut = view.querySelector('#statut-q');
        statut.innerHTML = '<div class="spinner">Intégration des réponses, puis création de l\'espace (30 min max)...</div>';
        const reponses = {};
        for (const input of form.querySelectorAll('input[type=text]')) reponses[input.name] = input.value;
        try {
          const ctrl = new AbortController();
          const timer = setTimeout(() => ctrl.abort(), 1800000); // 30 min max
          const data = await API.reponsesPost(reponses, ctrl.signal);
          clearTimeout(timer);
          location.reload();
        } catch (err) {
          statut.innerHTML = `<div class="erreur">${ech(err.message)}</div>`;
          btn.disabled = false;
        }
      });
    } else {
      const textes = { pre_analyse: 'Pré-analyse en cours...', creation: 'Création de l\'espace projet en cours (plusieurs minutes)...', description: 'Projet non initialisé via l\'interface.' };
      view.innerHTML = `<div class="card"><div class="spinner">${ech(textes[info.etape] || 'Chargement...')}</div></div>`;
      if (info.etape === 'pre_analyse' || info.etape === 'creation') {
        setTimeout(() => location.reload(), 15000);
      }
    }
  }

  VUES['chat'] = async function (view) {
    try {
      const info = await API.infos();
      if (info.etape === 'actif') await rendreChat(view);
      else await rendreParcours(view, info);
    } catch (e) {
      view.innerHTML = `<div class="erreur">${ech(e.message)}</div>`;
    }
  };
})();
